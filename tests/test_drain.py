from __future__ import annotations

import dataclasses
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from netheal.actions import Target
from netheal.actions.base import ActionContext
from netheal.actions.drain import Drain, Undrain
from netheal.actions.rollback import Rollback
from netheal.app import Settings, create_app
from netheal.drivers.srl import Inventory, diff
from netheal.links import (
    DRAIN_EXPORT,
    DRAIN_IMPORT,
    drained_neighbors,
    links,
    mask_drains,
    neighbor_policies,
    policy_names,
)
from netheal.lkg import bless
from netheal.router import RunbookSpec
from tests.conftest import AUTH, TOKEN, load_payload
from tests.fake_srl import FakeSRL
from tests.test_rollback import FakeClock
from tests.test_srl_driver import CREDS

INVENTORY = Inventory.model_validate(
    {"devices": {"srl1": {"host": "10.80.80.11"}, "srl2": {"host": "10.80.80.12"}}}
)
FAST_BPS = 1_000_000  # lab traffic on a link carrying the best path
IDLE_BPS = 2_000  # keepalives


def _intf(name: str, prefix: str) -> dict[str, Any]:
    return {
        "name": name,
        "admin-state": "enable",
        "subinterface": [{"index": 0, "ipv4": {"address": [{"ip-prefix": prefix}]}}],
    }


def _router(asn: int, intfs: list[tuple[str, str]], peers: list[tuple[str, int]]) -> dict[str, Any]:
    return {
        "srl_nokia-interfaces:interface": [_intf(n, p) for n, p in intfs],
        "srl_nokia-routing-policy:routing-policy": {
            "policy": [
                {"name": "EXPORT-LAB", "default-action": {"policy-result": "reject"}},
                {"name": "IMPORT-LAB", "default-action": {"policy-result": "reject"}},
            ]
        },
        "srl_nokia-network-instance:network-instance": [
            {
                "name": "default",
                "protocols": {
                    "srl_nokia-bgp:bgp": {
                        "autonomous-system": asn,
                        "group": [
                            {
                                "group-name": "EBGP",
                                "export-policy": ["EXPORT-LAB"],
                                "import-policy": ["IMPORT-LAB"],
                            }
                        ],
                        "neighbor": [
                            {"peer-address": a, "peer-as": pa, "peer-group": "EBGP"}
                            for a, pa in peers
                        ],
                    }
                },
            }
        ],
    }


SRL1 = _router(
    65001,
    [
        ("ethernet-1/1", "10.1.12.0/31"),
        ("ethernet-1/2", "10.1.13.0/31"),
        ("system0", "10.0.0.1/32"),
    ],
    [("10.1.12.1", 65002), ("10.1.13.1", 65003)],
)
SRL2 = _router(
    65002,
    [
        ("ethernet-1/1", "10.1.12.1/31"),
        ("ethernet-1/2", "10.1.23.0/31"),
        ("system0", "10.0.0.2/32"),
    ],
    [("10.1.12.0", 65001), ("10.1.23.1", 65003)],
)


class Lab:
    """srl1 + srl2 behind fake JSON-RPC. BGP RIB, sessions and out-octets react to the
    drain policies in srl1's running config, like the netpulse lab does."""

    def __init__(self, clock: FakeClock, route_moves: bool = True) -> None:
        self.clock = clock
        self.route_moves = route_moves
        self.fakes = {"srl1": FakeSRL(SRL1, device="srl1"), "srl2": FakeSRL(SRL2, device="srl2")}
        self.sessions: dict[str, dict[str, str]] = {
            "srl1": {"10.1.12.1": "established", "10.1.13.1": "established"},
            "srl2": {"10.1.12.0": "established", "10.1.23.1": "established"},
        }
        self.octets = {("srl1", "ethernet-1/1"): 0.0, ("srl1", "ethernet-1/2"): 0.0}
        self._last = clock()

    def srl1_drained_toward_srl2(self) -> bool:
        return "10.1.12.1" in drained_neighbors(self.fakes["srl1"].running)

    def _tick(self) -> None:
        now = self.clock()
        dt, self._last = now - self._last, now
        e11 = IDLE_BPS if self.srl1_drained_toward_srl2() and self.route_moves else FAST_BPS
        self.octets[("srl1", "ethernet-1/1")] += e11 / 8 * dt
        self.octets[("srl1", "ethernet-1/2")] += IDLE_BPS / 8 * dt

    def _state(self, device: str, path: str) -> Any:
        if path.endswith("/statistics/out-octets"):
            self._tick()
            interface = path.split("[name=", 1)[1].split("]", 1)[0]
            return str(int(self.octets[(device, interface)]))
        if path.endswith("/protocols/bgp/neighbor"):
            rows = [
                {"peer-address": p, "session-state": s} for p, s in self.sessions[device].items()
            ]
            return {"neighbor": rows}
        if "/local-rib/route[prefix=10.0.0.1/32]" in path and device == "srl2":
            moved = self.route_moves and self.srl1_drained_toward_srl2()
            best = "10.1.23.1" if moved else "10.1.12.0"
            return {"route": [{"neighbor": best, "best-route": True}]}
        return None

    def transport_for(self, device: str) -> httpx.BaseTransport:
        fake = self.fakes[device]

        def handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            cmds = body.get("params", {}).get("commands", [])
            if body.get("method") == "get" and all(c.get("datastore") == "state" for c in cmds):
                results = [self._state(device, c["path"]) for c in cmds]
                if all(r is not None for r in results):
                    fake.requests.append(body)
                    payload = {"result": results, "id": body.get("id"), "jsonrpc": "2.0"}
                    return httpx.Response(200, json=payload)
            return fake.handle(request)

        return httpx.MockTransport(handle)

    def ctx(self) -> ActionContext:
        return ActionContext(
            inventory=INVENTORY,
            creds=CREDS,
            transport_for=self.transport_for,
            clock=self.clock,
            sleep=self.clock.sleep,
        )

    def methods(self, device: str) -> list[str]:
        return [r["method"] for r in self.fakes[device].requests]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def lab(clock: FakeClock) -> Lab:
    return Lab(clock)


E11 = Target(device="srl1", interface="ethernet-1/1")
E12 = Target(device="srl1", interface="ethernet-1/2")


# --- links from config ------------------------------------------------------------------


def test_links_map_interface_to_neighbour_from_config():
    found = links("srl1", SRL1)
    assert {i: e.peer_address for i, e in found.items()} == {
        "ethernet-1/1": "10.1.12.1",
        "ethernet-1/2": "10.1.13.1",
    }
    assert found["ethernet-1/1"].local_address == "10.1.12.0"


def test_target_key_is_per_link():
    assert E11.key == "srl1/ethernet-1/1"
    assert Target(device="srl1").key == "srl1"


# --- drain ------------------------------------------------------------------------------


def test_drain_success_prepends_lowers_local_pref_and_verifies(lab):
    result = Drain().run(E11, dry_run=False, ctx=lab.ctx())

    assert result.outcome == "success", result.reason
    assert result.verify == "ok"
    assert result.verified_at is not None
    running = lab.fakes["srl1"].running
    pol = neighbor_policies(running, "10.1.12.1")
    assert pol.export_policy == [DRAIN_EXPORT, "EXPORT-LAB"]
    assert pol.import_policy == [DRAIN_IMPORT, "IMPORT-LAB"]
    assert neighbor_policies(running, "10.1.13.1").drained is False
    assert {DRAIN_EXPORT, DRAIN_IMPORT} <= policy_names(running)
    # validate before set, nothing written on the peer
    srl1 = lab.methods("srl1")
    assert srl1.index("validate") < srl1.index("set")
    assert "set" not in lab.methods("srl2")

    f = result.facts
    assert f["peer"] == "10.1.12.1"
    assert f["peer_device"] == "srl2"
    assert f["saved_policies"] == {
        "export_policy": None,  # inherited from group EBGP
        "import_policy": None,
        "group_export_policy": ["EXPORT-LAB"],
        "group_import_policy": ["IMPORT-LAB"],
    }
    assert f["peer_best_via"] == ["10.1.23.1"]
    assert f["out_bps_before"] > f["out_bps_after"]
    assert f["verified_with_session_up"] is True
    assert {"pre_check_ms", "act_ms", "verify_ms", "total_ms"} <= set(result.timings_ms)


def test_drain_prepend_uses_own_as_three_times(lab):
    Drain().run(E11, dry_run=False, ctx=lab.ctx())
    policies = lab.fakes["srl1"].running["srl_nokia-routing-policy:routing-policy"]["policy"]
    drain = next(p for p in policies if p["name"] == DRAIN_EXPORT)
    action = drain["statement"][0]["action"]
    assert action["bgp"]["as-path"]["prepend"] == {"as-number": 65001, "repeat-n": 3}
    assert action["policy-result"] == "next-policy"
    imp = next(p for p in policies if p["name"] == DRAIN_IMPORT)
    lp = imp["statement"][0]["action"]["bgp"]["local-preference"]
    assert lp == {"value": 50, "operation": "set"}


def test_drain_of_drained_link_is_noop(lab):
    Drain().run(E11, dry_run=False, ctx=lab.ctx())
    before = len(lab.fakes["srl1"].requests)
    result = Drain().run(E11, dry_run=False, ctx=lab.ctx())
    assert result.outcome == "noop"
    assert "already drained" in result.reason
    assert "set" not in lab.methods("srl1")[before:]


def test_second_link_is_refused_by_blast_radius(lab):
    assert Drain().run(E11, dry_run=False, ctx=lab.ctx()).outcome == "success"
    before = lab.fakes["srl1"].running
    result = Drain().run(E12, dry_run=False, ctx=lab.ctx())
    assert result.outcome == "refused"
    assert "blast radius" in result.reason
    assert "ethernet-1/1->10.1.12.1 established, drained" in result.reason
    assert lab.fakes["srl1"].running == before


def test_other_session_down_refuses(lab):
    lab.sessions["srl1"]["10.1.13.1"] = "active"
    result = Drain().run(E11, dry_run=False, ctx=lab.ctx())
    assert result.outcome == "refused"
    assert "blast radius: srl1" in result.reason
    assert "set" not in lab.methods("srl1")


def test_peer_side_without_other_session_refuses(lab):
    lab.sessions["srl2"]["10.1.23.1"] = "idle"
    result = Drain().run(E11, dry_run=False, ctx=lab.ctx())
    assert result.outcome == "refused"
    assert "blast radius: srl2" in result.reason


def test_unknown_interface_fails_before_any_write(lab):
    result = Drain().run(
        Target(device="srl1", interface="ethernet-1/9"), dry_run=False, ctx=lab.ctx()
    )
    assert result.outcome == "failed"
    assert result.reason.startswith("pre-check:")
    assert "set" not in lab.methods("srl1")


def test_alert_peer_must_match_config(lab):
    target = Target(device="srl1", interface="ethernet-1/1", peer="10.1.13.1")
    result = Drain().run(target, dry_run=False, ctx=lab.ctx())
    assert result.outcome == "refused"
    assert "config neighbour 10.1.12.1" in result.reason


def test_verify_fails_when_peer_keeps_the_path(clock):
    lab = Lab(clock, route_moves=False)
    result = Drain().run(E11, dry_run=False, ctx=lab.ctx())
    assert result.outcome == "failed"
    assert result.verify == "failed"
    assert "not drained after 60s" in result.reason
    # the drain stays in place for the operator; undrain is the undo
    assert lab.srl1_drained_toward_srl2()


def test_verify_fails_when_traffic_returns_after_link_comes_back(clock):
    # Live run 2026-12-07: off the link while it was down, then the session came back
    # while the only other path failed, so traffic went back over the drained link.
    # The early "off while down" must not turn that into verify ok.
    lab = Lab(clock)
    lab.sessions["srl1"]["10.1.12.1"] = "idle"
    calls = 0

    def sleep(seconds: float) -> None:
        nonlocal calls
        calls += 1
        if calls == 5:  # baseline sample + 4 polls with the link down
            lab.sessions["srl1"]["10.1.12.1"] = "established"
            lab.route_moves = False
        clock.sleep(seconds)

    result = Drain().run(E11, dry_run=False, ctx=dataclasses.replace(lab.ctx(), sleep=sleep))
    assert result.outcome == "failed", result.reason
    assert result.verify == "failed"
    assert "not drained after 60s" in result.reason
    assert result.facts["peer_best_via"] == ["10.1.12.0"]


def test_verify_passes_when_link_stays_down_with_traffic_off(clock):
    lab = Lab(clock)
    lab.sessions["srl1"]["10.1.12.1"] = "idle"
    result = Drain().run(E11, dry_run=False, ctx=lab.ctx())
    assert result.outcome == "success", result.reason
    assert result.facts["verified_with_session_up"] is False
    assert "steering not observable" in result.reason


def test_drain_dry_run_touches_nothing(lab):
    result = Drain().run(E11, dry_run=True, ctx=None)
    assert result.outcome == "dry_run"
    assert lab.fakes["srl1"].requests == []


# --- undrain ----------------------------------------------------------------------------


def test_undrain_restores_saved_policies_and_verifies(lab):
    drained = Drain().run(E11, dry_run=False, ctx=lab.ctx())
    saved = drained.facts["saved_policies"]
    result = Undrain(lambda d, p: saved if (d, p) == ("srl1", "10.1.12.1") else None).run(
        E11, dry_run=False, ctx=lab.ctx()
    )
    assert result.outcome == "success", result.reason
    assert result.verify == "ok"
    assert result.facts["restored"] == [{"device": "srl1", "peer": "10.1.12.1", "from": "audit"}]
    running = lab.fakes["srl1"].running
    pol = neighbor_policies(running, "10.1.12.1")
    assert pol.export_policy is None and pol.import_policy is None  # inherits from group again
    assert not policy_names(running) & {DRAIN_EXPORT, DRAIN_IMPORT}
    assert running == SRL1


def test_undrain_without_audit_computes_restore(lab):
    Drain().run(E11, dry_run=False, ctx=lab.ctx())
    result = Undrain().run(E11, dry_run=False, ctx=lab.ctx())
    assert result.outcome == "success", result.reason
    assert result.facts["restored"][0]["from"] == "computed"
    assert lab.fakes["srl1"].running == SRL1


def test_undrain_of_undrained_link_is_noop(lab):
    result = Undrain().run(E11, dry_run=False, ctx=lab.ctx())
    assert result.outcome == "noop"
    assert "set" not in lab.methods("srl1")


# --- drift and rollback stay out of a drain's way -----------------------------------------


def test_drain_is_not_drift():
    lab_clock = FakeClock()
    lab = Lab(lab_clock)
    Drain().run(E11, dry_run=False, ctx=lab.ctx())
    good, running = mask_drains(SRL1, lab.fakes["srl1"].running)
    assert diff(good, running) == []
    assert diff(SRL1, lab.fakes["srl1"].running)  # unmasked it does differ


def test_other_change_on_drained_router_is_still_drift():
    lab = Lab(FakeClock())
    Drain().run(E11, dry_run=False, ctx=lab.ctx())
    running = lab.fakes["srl1"].running
    running["srl_nokia-interfaces:interface"][0]["description"] = "rogue"
    good, masked = mask_drains(SRL1, running)
    assert diff(good, masked) == ["/interface[name=ethernet-1/1]/description"]


def test_rollback_refuses_while_drained(lab, netdrift):
    bless("srl1", SRL1)
    Drain().run(E11, dry_run=False, ctx=lab.ctx())
    before = lab.fakes["srl1"].running
    result = Rollback().run(Target(device="srl1"), dry_run=False, ctx=lab.ctx())
    assert result.outcome == "refused"
    assert "netheal undrain first" in result.reason
    assert lab.fakes["srl1"].running == before


# --- through the receiver: guard, audit ---------------------------------------------------


def _flap(device: str, interface: str, starts: str, peer: str | None = None) -> dict[str, Any]:
    payload = load_payload("link_flapping_firing")
    alert = payload["alerts"][0]
    alert["labels"].update(device=device, interface=interface)
    if peer:
        alert["labels"]["peer"] = peer
    alert["startsAt"] = starts
    alert["fingerprint"] = f"{device}-{interface}"
    return payload


@pytest.fixture
def live_client(lab, audit_path, tmp_path) -> TestClient:
    runbooks = tmp_path / "runbooks.yml"
    runbooks.write_text(
        "runbooks:\n  LinkFlapping:\n    action: drain\n    dry_run: false\n"
        "    cooldown_s: 900\n    required_labels: [device, interface]\n",
        encoding="utf-8",
    )
    settings = Settings(token=TOKEN, dry_run=False, audit_path=audit_path, runbooks_path=runbooks)
    return TestClient(create_app(settings, lab.ctx()))


def test_alert_drains_then_second_link_hits_blast_radius_not_cooldown(live_client, audit_lines):
    r1 = live_client.post(
        "/alerts", json=_flap("srl1", "ethernet-1/1", "2026-12-06T15:10:00Z"), headers=AUTH
    )
    r2 = live_client.post(
        "/alerts", json=_flap("srl1", "ethernet-1/2", "2026-12-06T15:11:00Z"), headers=AUTH
    )
    assert (r1.status_code, r2.status_code) == (202, 202)
    first, second = audit_lines()
    assert first["decision"] == "success"
    assert first["verify"] == "ok"
    assert first["facts"]["saved_policies"]["group_export_policy"] == ["EXPORT-LAB"]
    assert second["decision"] == "refused"
    assert "blast radius" in second["reason"]
    assert second["dry_run"] is False


def test_same_link_again_is_in_cooldown(live_client, audit_lines):
    live_client.post(
        "/alerts", json=_flap("srl1", "ethernet-1/1", "2026-12-06T15:10:00Z"), headers=AUTH
    )
    live_client.post(
        "/alerts", json=_flap("srl1", "ethernet-1/1", "2026-12-06T15:12:00Z"), headers=AUTH
    )
    _, second = audit_lines()
    assert second["decision"] == "refused"
    assert second["reason"].startswith("cooldown: ")


def test_blast_radius_refusal_starts_no_cooldown(live_client, audit_lines):
    # ethernet-1/2 first: drain it, then ethernet-1/1 is refused by blast radius.
    live_client.post(
        "/alerts", json=_flap("srl1", "ethernet-1/2", "2026-12-06T15:09:00Z"), headers=AUTH
    )
    live_client.post(
        "/alerts", json=_flap("srl1", "ethernet-1/1", "2026-12-06T15:10:00Z"), headers=AUTH
    )
    live_client.post("/undrain", json={"device": "srl1", "interface": "ethernet-1/2"}, headers=AUTH)
    # The real flap on ethernet-1/1 right after: not hidden by the earlier refusal.
    live_client.post(
        "/alerts", json=_flap("srl1", "ethernet-1/1", "2026-12-06T15:12:00Z"), headers=AUTH
    )
    drain, refused, undrain, again = audit_lines()
    assert (drain["decision"], refused["decision"]) == ("success", "refused")
    assert "blast radius" in refused["reason"]
    assert undrain["decision"] == "success"
    assert again["decision"] == "success"
    assert again["verify"] == "ok"


def test_far_end_alert_after_drain_is_ignored_not_cooled_down(live_client, audit_lines):
    live_client.post(
        "/alerts", json=_flap("srl1", "ethernet-1/1", "2026-12-06T15:10:00Z"), headers=AUTH
    )
    live_client.post(
        "/alerts", json=_flap("srl2", "ethernet-1/1", "2026-12-06T15:10:00Z"), headers=AUTH
    )
    _, far = audit_lines()
    assert far["decision"] == "ignored"
    assert "already drained at srl1" in far["reason"]


def test_far_end_with_peer_label_is_the_same_incident(live_client, audit_lines):
    # Real LinkFlapping alerts carry peer: both ends map to link 10.1.12.0/31.
    live_client.post(
        "/alerts",
        json=_flap("srl1", "ethernet-1/1", "2026-12-06T15:10:00Z", "10.1.12.1"),
        headers=AUTH,
    )
    live_client.post(
        "/alerts",
        json=_flap("srl2", "ethernet-1/1", "2026-12-06T15:10:00Z", "10.1.12.0"),
        headers=AUTH,
    )
    drain, far = audit_lines()
    assert drain["decision"] == "success"
    assert far["decision"] == "ignored"
    assert far["reason"].startswith("same link already acted on from srl1/ethernet-1/1")
    assert live_client.get("/healthz").json()["circuit_open"] is False


def test_far_end_cannot_trip_the_rate_limit(live_client, audit_lines):
    guard = live_client.app.state.netheal.guard
    # Two tokens spent elsewhere; the drain takes the last one.
    for t in ("x1", "x2"):
        guard.admit("rollback", t, guard_spec(), live_capable=True)
    live_client.post(
        "/alerts",
        json=_flap("srl1", "ethernet-1/1", "2026-12-06T15:10:00Z", "10.1.12.1"),
        headers=AUTH,
    )
    live_client.post(
        "/alerts",
        json=_flap("srl2", "ethernet-1/1", "2026-12-06T15:10:00Z", "10.1.12.0"),
        headers=AUTH,
    )
    drain, far = audit_lines()
    assert drain["decision"] == "success"
    assert (far["decision"], guard.state().circuit_open) == ("ignored", False)


def test_undrain_ends_the_incident_so_a_new_flap_drains_again(live_client, audit_lines):
    flap = _flap("srl1", "ethernet-1/1", "2026-12-06T15:10:00Z", "10.1.12.1")
    live_client.post("/alerts", json=flap, headers=AUTH)
    live_client.post("/undrain", json={"device": "srl1", "interface": "ethernet-1/1"}, headers=AUTH)
    # Same end, inside its 900 s cooldown: undrain cleared it.
    again = _flap("srl1", "ethernet-1/1", "2026-12-06T15:14:00Z", "10.1.12.1")
    live_client.post("/alerts", json=again, headers=AUTH)
    drain, undrain, second = audit_lines()
    assert (drain["decision"], undrain["decision"]) == ("success", "success")
    assert undrain["facts"]["link"] == "10.1.12.0/31"
    assert second["decision"] == "success", second["reason"]


def guard_spec() -> RunbookSpec:
    return RunbookSpec(action="rollback", dry_run=False, required_labels=("device",))


def test_undrain_endpoint_restores_from_audit_and_audits(live_client, audit_lines, lab):
    live_client.post(
        "/alerts", json=_flap("srl1", "ethernet-1/1", "2026-12-06T15:10:00Z"), headers=AUTH
    )
    resp = live_client.post(
        "/undrain", json={"device": "srl1", "interface": "ethernet-1/1"}, headers=AUTH
    )
    assert resp.status_code == 200
    assert resp.json()["decision"] == "success"
    _drain, undrain = audit_lines()
    assert undrain["runbook"] == "undrain"
    assert undrain["alertname"] == "netheal undrain"
    assert undrain["verify"] == "ok"
    assert undrain["facts"]["restored"][0]["from"] == "audit"
    assert lab.fakes["srl1"].running == SRL1


def test_undrain_endpoint_needs_token(live_client):
    resp = live_client.post("/undrain", json={"device": "srl1", "interface": "ethernet-1/1"})
    assert resp.status_code == 401


def test_undrain_while_paused_is_refused_and_audited(live_client, audit_lines, lab):
    live_client.post(
        "/alerts", json=_flap("srl1", "ethernet-1/1", "2026-12-06T15:10:00Z"), headers=AUTH
    )
    live_client.post("/pause", headers=AUTH)
    resp = live_client.post(
        "/undrain", json={"device": "srl1", "interface": "ethernet-1/1"}, headers=AUTH
    )
    assert resp.json()["decision"] == "refused"
    assert audit_lines()[-1]["reason"] == "paused"
    assert lab.srl1_drained_toward_srl2()


# --- drift exporter: interface -> peer for the LinkFlapping rule ------------------------


def test_drift_exporter_exports_links_from_config_and_masks_drain(netdrift):
    from prometheus_client import generate_latest

    from netheal.drift import DriftChecker

    lab = Lab(FakeClock())
    bless("srl1", SRL1)
    bless("srl2", SRL2)
    Drain().run(E11, dry_run=False, ctx=lab.ctx())
    checker = DriftChecker(INVENTORY, CREDS, lab.transport_for)
    checker.check_all()
    text = generate_latest(checker.metrics.registry).decode()
    for device, interface, peer in (
        ("srl1", "ethernet-1/1", "10.1.12.1"),
        ("srl1", "ethernet-1/2", "10.1.13.1"),
        ("srl2", "ethernet-1/1", "10.1.12.0"),
    ):
        assert (
            f'netheal_link_info{{device="{device}",interface="{interface}",peer="{peer}"}} 1.0'
            in text
        )
    assert "system0" not in text  # the loopback has no neighbour on its subnet
    report = checker.report("srl1")
    assert report is not None
    assert report.drift is False  # the drain is not drift
    assert report.drained == ["10.1.12.1"]


# --- traffic baseline from Prometheus ---------------------------------------------------


def test_baseline_from_prometheus_peak_is_used(lab):
    import dataclasses

    ctx = dataclasses.replace(lab.ctx(), baseline_bps=lambda _d, _i: 5_000_000.0)
    result = Drain().run(E11, dry_run=False, ctx=ctx)
    assert result.outcome == "success", result.reason
    assert result.facts["out_bps_5m_peak"] == 5_000_000
    assert result.facts["out_bps_before"] == 5_000_000
    assert result.facts["rate_drop_observed"] is True


def test_prometheus_baseline_query_and_failures():
    from netheal.prom import baseline_bps

    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["query"])
        body = {"status": "success", "data": {"result": [{"value": [0, "818993.5"]}]}}
        return httpx.Response(200, json=body)

    query = baseline_bps("http://prom:9090", transport=httpx.MockTransport(answer))
    assert query("srl1", "ethernet-1/1") == 818993.5
    assert 'device="srl1",interface="ethernet-1/1",source="gnmi"' in seen[0]
    assert query('x"}) or vector(1', "e") == 818993.5
    assert '\\"' in seen[1]  # label values are escaped, not spliced into PromQL

    empty = httpx.MockTransport(lambda _r: httpx.Response(200, json={"data": {"result": []}}))
    assert baseline_bps("http://prom:9090", transport=empty)("srl1", "e") is None
    down = httpx.MockTransport(lambda _r: httpx.Response(503))
    assert baseline_bps("http://prom:9090", transport=down)("srl1", "e") is None
