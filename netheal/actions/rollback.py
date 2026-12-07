"""Rollback action: replace a device's running config with lkg/<device> from netdrift.

pre-check  lkg/<device> readable; running differs from it (else noop);
           JSON-RPC validate of `replace /` with the lkg config (commits nothing)
act        JSON-RPC set: `replace /` with the lkg config (one transaction)
verify     diff running vs lkg every verify_interval_s until empty, up to verify_timeout_s
"""

from __future__ import annotations

from typing import Any

from netheal.actions.base import Action, ActionContext, ActionResult, Plan, Target, utcnow
from netheal.drivers.srl import Command, SRLClient, SRLError, diff
from netheal.links import drained_neighbors
from netheal.lkg import LKGError, lkg_commit, lkg_config, open_repo, tag_name

# A runaway diff would bloat the audit line; the count is always exact.
MAX_PATHS_IN_AUDIT = 50


class Rollback(Action):
    name = "rollback"
    live = True

    def plan(self, target: Target) -> Plan:
        d = target.device
        return Plan(
            action=self.name,
            target=target,
            pre_check=[
                f"lkg/{d} exists in netdrift and backups/{d}.json parses",
                f"{d} running config differs from lkg/{d} (else nothing to do)",
                f"JSON-RPC validate: replace / on {d} with lkg/{d} (commits nothing)",
            ],
            act=[f"JSON-RPC set: replace / on {d} with lkg/{d}"],
            verify=[f"{d} running config equals lkg/{d}, polled every 2 s for up to 30 s"],
            undo=[f"netheal get {d} before the next change; re-apply it with set replace /"],
        )

    def execute(self, target: Target, ctx: ActionContext) -> ActionResult:
        device = target.device
        plan = self.plan(target)
        started_at = utcnow()
        t_start = ctx.clock()
        timings: dict[str, int] = {}
        facts: dict[str, Any] = {"lkg_tag": tag_name(device)}

        def ms_since(t: float) -> int:
            return round((ctx.clock() - t) * 1000)

        def finish(
            outcome: str, reason: str, verify: str | None = None, verified: bool = False
        ) -> ActionResult:
            timings["total_ms"] = ms_since(t_start)
            now = utcnow()
            return ActionResult.model_validate(
                {
                    "plan": plan,
                    "dry_run": False,
                    "outcome": outcome,
                    "reason": reason,
                    "verify": verify,
                    "started_at": started_at,
                    "done_at": now,
                    "verified_at": now if verified else None,
                    "timings_ms": timings,
                    "facts": facts,
                }
            )

        # --- pre-check ------------------------------------------------------------------
        stage = "pre-check"
        t = ctx.clock()
        try:
            with open_repo() as repo:
                sha = lkg_commit(device, repo)
                good = lkg_config(device, repo)
        except LKGError as exc:
            timings["pre_check_ms"] = ms_since(t)
            return finish("failed", f"pre-check: {exc}")
        facts["lkg_commit"] = sha

        replace = [Command(action="replace", path="/", value=good)]
        try:
            with ctx.connect(device) as client:
                running = client.running_config()
                drained = drained_neighbors(running)
                if drained:
                    # replace / with lkg would silently undo the drain and put traffic back
                    # on a flapping link. An operator undrains first.
                    timings["pre_check_ms"] = ms_since(t)
                    facts["drained_neighbors"] = drained
                    return finish(
                        "refused",
                        f"pre-check: {device} has an active netheal drain (neighbour"
                        f" {', '.join(drained)}): netheal undrain first",
                    )
                paths = diff(good, running)
                facts["changed_count"] = len(paths)
                facts["changed_paths"] = paths[:MAX_PATHS_IN_AUDIT]
                if not paths:
                    timings["pre_check_ms"] = ms_since(t)
                    return finish("noop", f"pre-check: running already equals {tag_name(device)}")
                client.validate(replace)
                timings["pre_check_ms"] = ms_since(t)

                # --- act --------------------------------------------------------------------
                stage = "act"
                t = ctx.clock()
                client.set(replace)
                timings["act_ms"] = ms_since(t)

                # --- verify -----------------------------------------------------------------
                stage = "verify"
                t = ctx.clock()
                ok, polls, remaining, last_error = self._verify(client, good, ctx)
                timings["verify_ms"] = ms_since(t)
        except SRLError as exc:
            key = {"pre-check": "pre_check_ms", "act": "act_ms", "verify": "verify_ms"}[stage]
            timings[key] = ms_since(t)
            return finish("failed", f"{stage}: {exc}")

        facts["verify_polls"] = polls
        if ok:
            return finish(
                "success",
                f"replaced running config with {tag_name(device)} ({sha[:8]}); verified",
                verify="ok",
                verified=True,
            )
        facts["remaining_paths"] = (remaining or [])[:MAX_PATHS_IN_AUDIT]
        why = (
            f"{len(remaining)} paths still differ"
            if remaining is not None
            else f"last read failed: {last_error}"
        )
        return finish(
            "failed",
            f"verify: not equal to {tag_name(device)} after {ctx.verify_timeout_s:.0f}s ({why})",
            verify="failed",
        )

    @staticmethod
    def _verify(
        client: SRLClient, good: dict[str, Any], ctx: ActionContext
    ) -> tuple[bool, int, list[str] | None, str | None]:
        """Poll until running == lkg. Returns (ok, polls, remaining paths, last read error)."""
        deadline = ctx.clock() + ctx.verify_timeout_s
        polls = 0
        remaining: list[str] | None = None
        last_error: str | None = None
        while True:
            polls += 1
            try:
                remaining = diff(good, client.running_config())
                last_error = None
            except SRLError as exc:  # a read can fail mid-commit; keep polling
                remaining, last_error = None, str(exc)
            if remaining == []:
                return True, polls, [], None
            if ctx.clock() + ctx.verify_interval_s > deadline:
                return False, polls, remaining, last_error
            ctx.sleep(ctx.verify_interval_s)
