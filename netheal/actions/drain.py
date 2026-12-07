"""Drain: steer traffic off a flapping link with BGP policy; undrain puts it back.

drain
  pre-check  link -> BGP neighbour from running config; link not drained at either end;
             blast radius: BOTH ends keep >= 1 other established, undrained BGP session
             (state datastore); baseline out-octets rate on the interface
  act        netheal-drain (prepend own AS x3) chained before the neighbour's export
             policies, netheal-drain-import (local-preference 50) before its import
             policies; JSON-RPC validate, then set (one transaction). The neighbour's own
             policy leaves before the change go in the audit line.
  verify     every 2 s for up to 60 s: the peer router's best path to this router's
             loopback no longer uses the link, and the interface out-octets rate dropped
undrain
  pre-check  which ends of the link are drained
  act        restore each drained neighbour's saved policy leaves (from the drain's audit
             line, else computed: netheal entries removed), drop unused netheal policies
  verify     no netheal policy left on the link; with the session up, the peer's best
             path to this router's loopback uses the link again
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict

from netheal.actions.base import Action, ActionContext, ActionResult, Plan, Target, utcnow
from netheal.drivers.srl import Command, JSONValue, SRLError
from netheal.links import (
    DRAIN_EXPORT,
    DRAIN_IMPORT,
    DRAIN_POLICIES,
    NETWORK_INSTANCE,
    Config,
    LinkEnd,
    LinkError,
    NeighborPolicies,
    all_neighbor_policies,
    asn,
    link_key,
    links,
    loopback,
    neighbor_policies,
    owner,
    policy_names,
)

# Out-octets rate that still counts as "drained": BGP keepalives, LLDP and similar.
RESIDUAL_BPS = 16_000
# ... or this fraction of the baseline, whichever is higher.
RESIDUAL_FRACTION = 0.2
LOCAL_PREF = 50
PREPEND_N = 3

_BGP = f"/network-instance[name={NETWORK_INSTANCE}]/protocols/bgp"
_RIB = (
    f"/network-instance[name={NETWORK_INSTANCE}]/bgp-rib"
    "/afi-safi[afi-safi-name=ipv4-unicast]/ipv4-unicast/local-rib"
)


class Refused(Exception):
    """Pre-check says no: the device is not touched."""


class Noop(Exception):
    """Pre-check found nothing to do."""


class Link(BaseModel):
    """Both ends of the link under action. `remote` is None if the peer is not in inventory."""

    model_config = ConfigDict(frozen=True)

    local: LinkEnd
    remote: LinkEnd | None


class _Run:
    """Shared plumbing for one drain/undrain run: configs, sessions, timings, facts."""

    def __init__(self, ctx: ActionContext, plan: Plan) -> None:
        self.ctx = ctx
        self.plan = plan
        self.started_at = utcnow()
        self.t_start = ctx.clock()
        self.timings: dict[str, int] = {}
        self.facts: dict[str, Any] = {}
        self.configs: dict[str, Config] = {}

    def ms_since(self, t: float) -> int:
        return round((self.ctx.clock() - t) * 1000)

    def finish(
        self, outcome: str, reason: str, verify: str | None = None, verified: bool = False
    ) -> ActionResult:
        self.timings["total_ms"] = self.ms_since(self.t_start)
        now = utcnow()
        return ActionResult.model_validate(
            {
                "plan": self.plan,
                "dry_run": False,
                "outcome": outcome,
                "reason": reason,
                "verify": verify,
                "started_at": self.started_at,
                "done_at": now,
                "verified_at": now if verified else None,
                "timings_ms": self.timings,
                "facts": self.facts,
            }
        )

    def load_configs(self) -> None:
        for device in sorted(self.ctx.inventory.devices):
            with self.ctx.connect(device) as client:
                self.configs[device] = client.running_config()

    def link(self, device: str, interface: str) -> Link:
        local = links(device, self.configs[device]).get(interface)
        if local is None:
            raise LinkError(f"{device} {interface}: no BGP neighbour on this interface")
        found = owner(local.peer_address, self.configs)
        remote = None
        if found is not None:
            remote = links(found[0], self.configs[found[0]]).get(found[1])
        return Link(local=local, remote=remote)

    def sessions(self, device: str) -> dict[str, str]:
        with self.ctx.connect(device) as client:
            tree = client.get(f"{_BGP}/neighbor", "state")
        rows = _rows(tree, "neighbor")
        return {str(r.get("peer-address")): str(r.get("session-state")) for r in rows}

    def far_end_drained(self, end: LinkEnd) -> bool:
        """Is the link of `end` drained at the far side?"""
        found = owner(end.peer_address, self.configs)
        if found is None:
            return False
        try:
            return neighbor_policies(self.configs[found[0]], end.local_address).drained
        except LinkError:
            return False

    def end_drained(self, end: LinkEnd) -> bool:
        return neighbor_policies(self.configs[end.device], end.peer_address).drained

    def best_neighbors(self, device: str, prefix: str) -> list[str]:
        """BGP next-hop neighbours of `device`'s best route(s) to `prefix`."""
        with self.ctx.connect(device) as client:
            tree = client.get(f"{_RIB}/route[prefix={prefix}]", "state")
        rows = _rows(tree, "route")
        return [str(r.get("neighbor")) for r in rows if r.get("best-route")]

    def out_octets(self, end: LinkEnd) -> tuple[int, float]:
        with self.ctx.connect(end.device) as client:
            value = client.get(f"/interface[name={end.interface}]/statistics/out-octets", "state")
        return int(str(value)), self.ctx.clock()


def _rows(tree: JSONValue, name: str) -> list[dict[str, Any]]:
    """List entries from a JSON-RPC get of a list path: {name: [...]}, [...] or one entry."""
    if isinstance(tree, dict) and isinstance(tree.get(name), list):
        tree = tree[name]
    if isinstance(tree, dict):
        return [tree] if tree else []
    return [r for r in tree if isinstance(r, dict)] if isinstance(tree, list) else []


def _bps(a: tuple[int, float], b: tuple[int, float]) -> float:
    dt = b[1] - a[1]
    return max(0.0, (b[0] - a[0]) * 8 / dt) if dt > 0 else 0.0


def _policy(statement_action: dict[str, JSONValue]) -> dict[str, JSONValue]:
    return {
        "default-action": {"policy-result": "next-policy"},
        "statement": [
            {"name": "10", "action": {"policy-result": "next-policy", **statement_action}}
        ],
    }


def drain_commands(own_as: int, pol: NeighborPolicies) -> list[Command]:
    nb = f"{_BGP}/neighbor[peer-address={pol.peer_address}]"
    prepend = {"bgp": {"as-path": {"prepend": {"as-number": own_as, "repeat-n": PREPEND_N}}}}
    lp = {"bgp": {"local-preference": {"value": LOCAL_PREF, "operation": "set"}}}
    return [
        Command(
            action="replace",
            path=f"/routing-policy/policy[name={DRAIN_EXPORT}]",
            value=_policy(prepend),
        ),
        Command(
            action="replace", path=f"/routing-policy/policy[name={DRAIN_IMPORT}]", value=_policy(lp)
        ),
        Command(
            action="replace",
            path=f"{nb}/export-policy",
            value=[DRAIN_EXPORT, *pol.effective_export],
        ),
        Command(
            action="replace",
            path=f"{nb}/import-policy",
            value=[DRAIN_IMPORT, *pol.effective_import],
        ),
    ]


class Drain(Action):
    name = "drain"
    live = True

    def plan(self, target: Target) -> Plan:
        d, i = target.device, target.interface
        return Plan(
            action=self.name,
            target=target,
            pre_check=[
                f"{d} {i} has a BGP neighbour (running config) and the link is not drained",
                "blast radius: both link ends keep >= 1 other established, undrained session",
                f"baseline out-octets rate on {d} {i}",
            ],
            act=[
                f"{DRAIN_EXPORT}: prepend own AS x{PREPEND_N}, chained before the neighbour's"
                " export policies",
                f"{DRAIN_IMPORT}: local-preference {LOCAL_PREF}, chained before its import"
                " policies",
            ],
            verify=[
                f"peer's best path to {d}'s loopback avoids the link, polled every 2 s up to 60 s",
                f"{d} {i} out-octets rate drops",
            ],
            undo=[f"netheal undrain {d} {i}"],
        )

    def execute(self, target: Target, ctx: ActionContext) -> ActionResult:
        run = _Run(ctx, self.plan(target))
        stage, t = "pre-check", ctx.clock()
        try:
            link, pol, baseline = self._pre_check(run, target)
            run.timings["pre_check_ms"] = run.ms_since(t)

            stage, t = "act", ctx.clock()
            cmds = drain_commands(asn(run.configs[target.device]), pol)
            with ctx.connect(target.device) as client:
                client.validate(cmds)
                client.set(cmds)
            run.timings["act_ms"] = run.ms_since(t)

            stage, t = "verify", ctx.clock()
            ok, why = self._verify(run, link, baseline, ctx.drain_verify_timeout_s)
            run.timings["verify_ms"] = run.ms_since(t)
        except Noop as exc:
            run.timings["pre_check_ms"] = run.ms_since(t)
            return run.finish("noop", f"pre-check: {exc}")
        except Refused as exc:
            run.timings["pre_check_ms"] = run.ms_since(t)
            return run.finish("refused", f"pre-check: {exc}")
        except (SRLError, LinkError) as exc:
            run.timings[stage.replace("-", "_") + "_ms"] = run.ms_since(t)
            return run.finish("failed", f"{stage}: {exc}")

        peer = link.local.peer_address
        if ok:
            return run.finish(
                "success",
                f"drained {target.device} {target.interface} (neighbour {peer}); verified: {why}",
                verify="ok",
                verified=True,
            )
        return run.finish("failed", f"verify: {why}", verify="failed")

    def _pre_check(self, run: _Run, target: Target) -> tuple[Link, NeighborPolicies, float]:
        if not target.interface:
            raise Refused("no interface label")
        run.load_configs()
        link = run.link(target.device, target.interface)
        local = link.local
        run.facts.update(
            peer=local.peer_address,
            local_address=local.local_address,
            peer_device=link.remote.device if link.remote else None,
            peer_interface=link.remote.interface if link.remote else None,
        )
        if target.peer and target.peer != local.peer_address:
            raise Refused(f"alert peer {target.peer} != config neighbour {local.peer_address}")

        pol = neighbor_policies(run.configs[local.device], local.peer_address)
        run.facts["saved_policies"] = {
            "export_policy": pol.export_policy,
            "import_policy": pol.import_policy,
            "group_export_policy": pol.group_export_policy,
            "group_import_policy": pol.group_import_policy,
        }
        if pol.drained:
            raise Noop(f"link already drained at {local.device}")
        if link.remote is not None and run.end_drained(link.remote):
            raise Noop(f"link already drained at {link.remote.device}")

        ends = [e for e in (link.local, link.remote) if e is not None]
        others: dict[str, list[str]] = {}
        for end in ends:
            states = run.sessions(end.device)
            usable = [
                o.peer_address
                for o in links(end.device, run.configs[end.device]).values()
                if o.peer_address != end.peer_address
                and states.get(o.peer_address) == "established"
                and not run.end_drained(o)
                and not run.far_end_drained(o)
            ]
            others[end.device] = usable
            if not usable:
                raise Refused(
                    f"blast radius: {end.device} would have no other established, undrained"
                    f" BGP session (other links: {self._describe_others(run, end, states)})"
                )
        run.facts["other_sessions"] = others

        # Baseline: the higher of the Prometheus 5 min peak (traffic from before the flaps)
        # and a 2 s sample now. The sample alone is low once the flaps moved traffic away.
        first = run.out_octets(local)
        run.ctx.sleep(2.0)
        sampled = _bps(first, run.out_octets(local))
        peak = run.ctx.baseline_bps(local.device, local.interface)
        baseline = max(sampled, peak or 0.0)
        run.facts.update(
            out_bps_at_alert=round(sampled),
            out_bps_5m_peak=None if peak is None else round(peak),
            out_bps_before=round(baseline),
        )
        return link, pol, baseline

    @staticmethod
    def _describe_others(run: _Run, end: LinkEnd, states: Mapping[str, str]) -> str:
        parts = []
        for o in links(end.device, run.configs[end.device]).values():
            if o.peer_address == end.peer_address:
                continue
            drained = run.end_drained(o) or run.far_end_drained(o)
            state = states.get(o.peer_address, "unknown")
            parts.append(f"{o.interface}->{o.peer_address} {state}{', drained' if drained else ''}")
        return "; ".join(parts) or "none"

    @staticmethod
    def _verify(run: _Run, link: Link, baseline: float, timeout_s: float) -> tuple[bool, str]:
        ctx, local = run.ctx, link.local
        prefix = f"{loopback(run.configs[local.device])}/32"
        limit = max(baseline * RESIDUAL_FRACTION, RESIDUAL_BPS)
        deadline = ctx.clock() + timeout_s
        polls = 0
        # Last successful poll: traffic off the link, but the link's session down. Judged
        # on the latest poll only: if the link comes back and traffic returns to it (e.g.
        # the alternative path failed meanwhile), an earlier "off while down" counts for
        # nothing.
        off_while_down = False
        last = run.out_octets(local)
        why = "not checked"
        while True:
            ctx.sleep(ctx.verify_interval_s)
            polls += 1
            try:
                now = run.out_octets(local)
                bps = _bps(last, now)
                last = now
                best = run.best_neighbors(link.remote.device, prefix) if link.remote else []
                session = run.sessions(local.device).get(local.peer_address, "unknown")
            except SRLError as exc:  # a read can fail while the link flaps; keep polling
                why = f"read failed: {exc}"
            else:
                route_ok = (not link.remote) or (bool(best) and local.local_address not in best)
                rate_ok = bps <= limit
                run.facts.update(
                    verify_polls=polls,
                    out_bps_after=round(bps),
                    peer_best_via=best,
                    session_state=session,
                )
                why = (
                    f"peer best path to {prefix} via {best or 'none'}, out {bps:.0f} bit/s"
                    f" (limit {limit:.0f}), session {session}"
                )
                off_while_down = False
                if route_ok and rate_ok:
                    # False: the link carried no more than residual traffic to begin with
                    run.facts["rate_drop_observed"] = baseline > limit
                    if session == "established":
                        run.facts["verified_with_session_up"] = True
                        return True, why
                    off_while_down = True
            if ctx.clock() + ctx.verify_interval_s > deadline:
                if off_while_down:
                    # Traffic is off the link, but the session never came back up inside the
                    # window, so the policy itself could not be observed steering traffic.
                    run.facts["verified_with_session_up"] = False
                    return True, why + " (link still down: steering not observable)"
                return False, f"not drained after {timeout_s:.0f}s: {why}"


class Undrain(Action):
    name = "undrain"
    live = True

    def __init__(self, saved: Callable[[str, str], Mapping[str, Any] | None] | None = None) -> None:
        # saved(device, peer_address) -> the drain's saved_policies fact, if audited.
        self.saved = saved or (lambda _d, _p: None)

    def plan(self, target: Target) -> Plan:
        d, i = target.device, target.interface
        return Plan(
            action=self.name,
            target=target,
            pre_check=[f"{d} {i}: which ends of the link carry netheal drain policies"],
            act=[
                "restore each neighbour's saved export/import-policy leaves; drop unused"
                f" {DRAIN_EXPORT} / {DRAIN_IMPORT} policies"
            ],
            verify=[
                "no netheal policy on the link; with the session up, the peer's best path"
                f" to {d}'s loopback uses the link again (polled every 2 s up to 60 s)"
            ],
            undo=[f"netheal drain via LinkFlapping, or re-apply the drain by hand on {d} {i}"],
        )

    def execute(self, target: Target, ctx: ActionContext) -> ActionResult:
        run = _Run(ctx, self.plan(target))
        stage, t = "pre-check", ctx.clock()
        try:
            if not target.interface:
                raise Refused("no interface given")
            run.load_configs()
            link = run.link(target.device, target.interface)
            run.facts["link"] = link_key(link.local.peer_address)
            ends = [e for e in (link.local, link.remote) if e is not None and run.end_drained(e)]
            if not ends:
                raise Noop(f"{target.device} {target.interface} is not drained")
            run.timings["pre_check_ms"] = run.ms_since(t)

            stage, t = "act", ctx.clock()
            restored = []
            for end in ends:
                cmds, source = self._restore_commands(run, end)
                with ctx.connect(end.device) as client:
                    client.validate(cmds)
                    client.set(cmds)
                restored.append({"device": end.device, "peer": end.peer_address, "from": source})
            run.facts["restored"] = restored
            run.timings["act_ms"] = run.ms_since(t)

            stage, t = "verify", ctx.clock()
            ok, why = self._verify(run, link, ctx.drain_verify_timeout_s)
            run.timings["verify_ms"] = run.ms_since(t)
        except Noop as exc:
            run.timings["pre_check_ms"] = run.ms_since(t)
            return run.finish("noop", f"pre-check: {exc}")
        except Refused as exc:
            run.timings["pre_check_ms"] = run.ms_since(t)
            return run.finish("refused", f"pre-check: {exc}")
        except (SRLError, LinkError) as exc:
            run.timings[stage.replace("-", "_") + "_ms"] = run.ms_since(t)
            return run.finish("failed", f"{stage}: {exc}")
        if ok:
            return run.finish(
                "success",
                f"undrained {target.device} {target.interface}; verified: {why}",
                verify="ok",
                verified=True,
            )
        return run.finish("failed", f"verify: {why}", verify="failed")

    def _restore_commands(self, run: _Run, end: LinkEnd) -> tuple[list[Command], str]:
        config = run.configs[end.device]
        pol = neighbor_policies(config, end.peer_address)
        nb = f"{_BGP}/neighbor[peer-address={end.peer_address}]"
        saved = self.saved(end.device, end.peer_address)
        if saved is not None:
            export, import_, source = (
                saved.get("export_policy"),
                saved.get("import_policy"),
                "audit",
            )
        else:  # computed: drop netheal's entries; equal to the group's list -> inherit again
            export = [p for p in pol.effective_export if p not in DRAIN_POLICIES]
            import_ = [p for p in pol.effective_import if p not in DRAIN_POLICIES]
            export = None if export == pol.group_export_policy else export
            import_ = None if import_ == pol.group_import_policy else import_
            source = "computed"
        cmds = []
        for leaf, value in (("export-policy", export), ("import-policy", import_)):
            if value is None:
                cmds.append(Command(action="delete", path=f"{nb}/{leaf}"))
            else:
                cmds.append(Command(action="replace", path=f"{nb}/{leaf}", value=list(value)))
        still_used = {
            name
            for other in all_neighbor_policies(config)
            if other.peer_address != end.peer_address
            for name in (*other.effective_export, *other.effective_import)
        }
        for name in DRAIN_POLICIES:
            if name in policy_names(config) and name not in still_used:
                cmds.append(Command(action="delete", path=f"/routing-policy/policy[name={name}]"))
        return cmds, source

    @staticmethod
    def _verify(run: _Run, link: Link, timeout_s: float) -> tuple[bool, str]:
        ctx, local = run.ctx, link.local
        ends = [e for e in (link.local, link.remote) if e is not None]
        deadline = ctx.clock() + timeout_s
        polls = 0
        drained: list[str] | None = None  # None: never read successfully
        session = "unknown"
        why = "not checked"
        while True:
            polls += 1
            try:
                for end in ends:
                    with ctx.connect(end.device) as client:
                        run.configs[end.device] = client.running_config()
                drained = [e.device for e in ends if run.end_drained(e)]
                session = run.sessions(local.device).get(local.peer_address, "unknown")
                prefix = f"{loopback(run.configs[local.device])}/32"
                best = run.best_neighbors(link.remote.device, prefix) if link.remote else []
            except SRLError as exc:
                why = f"read failed: {exc}"
            else:
                run.facts.update(verify_polls=polls, session_state=session, peer_best_via=best)
                via_link = (not link.remote) or local.local_address in best
                why = f"drained at {drained or 'no end'}, session {session}, peer best via {best}"
                if not drained and session == "established" and via_link:
                    run.facts["verified_with_session_up"] = True
                    return True, why
            if ctx.clock() + ctx.verify_interval_s > deadline:
                if drained == [] and session != "established":
                    # Policies are gone, but with the session down the return of traffic
                    # to the link cannot be observed inside the window.
                    run.facts["verified_with_session_up"] = False
                    return True, why + " (session down: traffic return not observable)"
                return False, f"not restored after {timeout_s:.0f}s: {why}"
            ctx.sleep(ctx.verify_interval_s)
