"""Guardrails (netheal/guard.py), one section per guardrail, then through the receiver."""

from __future__ import annotations

import re
from pathlib import Path
from typing import ClassVar

import pytest
import yaml
from fastapi.testclient import TestClient

from netheal.actions import ACTIONS, Target
from netheal.actions.base import Action, ActionContext, ActionResult, Plan, utcnow
from netheal.app import Settings, create_app
from netheal.drivers.srl import Inventory
from netheal.guard import CIRCUIT_OPEN, Guard
from netheal.router import DEFAULT_COOLDOWN_S, GuardConfig, RunbookSpec, load_config
from tests.conftest import AUTH, ROOT, TOKEN, load_payload, with_labels
from tests.test_rollback import FakeClock
from tests.test_srl_driver import CREDS

LIVE = RunbookSpec(action="rollback", dry_run=False, cooldown_s=600, required_labels=("device",))
DRY = LIVE.model_copy(update={"dry_run": True})


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "guard.sqlite3"


@pytest.fixture
def guard(clock: FakeClock, state_path: Path, tmp_path: Path) -> Guard:
    return Guard(False, state_path, pause_file=tmp_path / "PAUSE", clock=clock)


def admit(g: Guard, target: str, spec: RunbookSpec = LIVE, live: bool = True) -> str:
    v = g.admit("rollback", target, spec, live_capable=live)
    return v.reason if not v.allowed else ("dry_run" if v.dry_run else "live")


# --- dry run ------------------------------------------------------------------------------


def test_global_dry_run_wins_over_live_runbook(clock):
    g = Guard(True, clock=clock)
    assert admit(g, "srl1") == "dry_run"


def test_runbook_dry_run_overrides_live_global(guard):
    assert admit(guard, "srl1", DRY) == "dry_run"


def test_live_needs_both_off(guard):
    assert admit(guard, "srl1") == "live"


def test_live_run_of_action_without_device_steps_is_refused(guard):
    assert admit(guard, "srl1", live=False) == "live run not implemented for rollback"


def test_dry_run_spends_no_token(guard):
    for i in range(10):
        assert admit(guard, f"d{i}", DRY) == "dry_run"
    assert guard.state().tokens == 3


# --- cooldown -----------------------------------------------------------------------------


def test_cooldown_default_is_600s():
    spec = RunbookSpec(action="rollback", required_labels=("device",))
    assert spec.cooldown_s == DEFAULT_COOLDOWN_S == 600


def test_cooldown_values_come_from_runbooks_yml():
    cfg = load_config(ROOT / "runbooks.yml")
    assert cfg.runbooks["ConfigDrift"].cooldown_s == 600
    assert cfg.runbooks["LinkFlapping"].cooldown_s == 900


def test_cooldown_per_runbook_and_target(guard, clock):
    assert admit(guard, "srl1") == "live"
    clock.sleep(599)
    assert admit(guard, "srl1") == "cooldown: 1s left"
    assert admit(guard, "srl2") == "live"  # other target
    drain = LIVE.model_copy(update={"action": "drain"})
    assert guard.admit("drain", "srl1", drain, live_capable=True).allowed  # other runbook
    clock.sleep(1)
    guard.resume()  # refill: this test is about the cooldown only
    assert admit(guard, "srl1") == "live"


def test_release_clears_cooldown_and_returns_token(guard):
    admit(guard, "srl1")
    guard.release("rollback", "srl1", dry_run=False)
    assert guard.state().tokens == 3
    assert admit(guard, "srl1") == "live"


# --- rate limit (token bucket) ------------------------------------------------------------


def test_fourth_live_action_in_15_min_opens_the_circuit(guard, clock):
    for device in ("srl1", "srl2", "srl3"):
        assert admit(guard, device) == "live"
        clock.sleep(60)
    reason = admit(guard, "srl1")  # also in cooldown: the rate limit is checked first
    assert reason.startswith(f"{CIRCUIT_OPEN}: rate limit")
    st = guard.state()
    assert st.circuit_open is True
    assert st.tokens == 0
    clock.sleep(3600)  # tokens come back, the circuit stays open
    assert admit(guard, "srl9").startswith(CIRCUIT_OPEN)


def test_spent_token_returns_after_900s(guard, clock):
    for device in ("srl1", "srl2", "srl3"):
        admit(guard, device)
    clock.sleep(899)
    assert guard.state().tokens == 0
    clock.sleep(1)
    assert guard.state().tokens == 3
    assert admit(guard, "srl4") == "live"
    assert guard.state().circuit_open is False


def test_rate_limit_comes_from_runbooks_yml():
    cfg = load_config(ROOT / "runbooks.yml").guard
    assert cfg == GuardConfig(rate_limit_actions=3, rate_limit_per_s=900, circuit_max_failed=2)


# --- circuit breaker ----------------------------------------------------------------------


def test_two_failed_in_a_row_open_the_circuit(guard):
    guard.record_outcome(failed=True)
    assert guard.state().circuit_open is False
    guard.record_outcome(failed=True)
    st = guard.state()
    assert (st.circuit_open, st.circuit_reason) == (True, "2 failed actions in a row")


def test_success_resets_the_failure_streak(guard):
    guard.record_outcome(failed=True)
    guard.record_outcome(failed=False)
    guard.record_outcome(failed=True)
    assert guard.state().circuit_open is False


def test_open_circuit_refuses_everything_until_resume(guard):
    guard.record_outcome(failed=True)
    guard.record_outcome(failed=True)
    assert admit(guard, "srl1") == f"{CIRCUIT_OPEN}: 2 failed actions in a row"
    assert admit(guard, "srl2", DRY).startswith(CIRCUIT_OPEN)
    undrain = guard.admit("undrain", "srl1/e1", LIVE, live_capable=True, rate_limited=False)
    assert undrain.reason.startswith(CIRCUIT_OPEN)
    guard.resume()
    st = guard.state()
    assert (st.circuit_open, st.failed_in_a_row, st.tokens) == (False, 0, 3)
    assert admit(guard, "srl1") == "live"


# --- same link, other end -----------------------------------------------------------------

FLAP = LIVE.model_copy(update={"action": "drain", "cooldown_s": 900})


def test_far_end_of_a_link_is_ignored_not_rate_limited(guard, clock):
    for t in ("a", "b"):
        assert admit(guard, t) == "live"
    link = "10.1.12.0/31"
    v1 = guard.admit("drain", "srl1/ethernet-1/1", FLAP, live_capable=True, link=link)
    assert v1.allowed
    assert guard.state().tokens == 0
    clock.sleep(30)
    v2 = guard.admit("drain", "srl2/ethernet-1/1", FLAP, live_capable=True, link=link)
    assert (v2.allowed, v2.ignored) == (False, True)
    assert v2.reason == "same link already acted on from srl1/ethernet-1/1 30s ago"
    assert guard.state().circuit_open is False
    clock.sleep(900)  # incident over: the far end is a new occurrence
    assert guard.admit("drain", "srl2/ethernet-1/1", FLAP, live_capable=True, link=link).allowed


def test_clear_link_ends_incident_and_cooldown(guard):
    link = "10.1.12.0/31"
    guard.admit("drain", "srl1/ethernet-1/1", FLAP, live_capable=True, link=link)
    guard.clear_link("drain", link)
    for end in ("srl1/ethernet-1/1", "srl2/ethernet-1/1"):
        v = guard.admit("drain", end, FLAP, live_capable=True, link=link)
        assert v.allowed or v.ignored  # srl1 again first, then srl2 is the same incident
        if end.startswith("srl1"):
            assert v.allowed


def test_link_key_is_the_same_from_both_ends():
    assert Target(device="srl1", interface="ethernet-1/1", peer="10.1.12.1").link == "10.1.12.0/31"
    assert Target(device="srl2", interface="ethernet-1/1", peer="10.1.12.0").link == "10.1.12.0/31"
    assert Target(device="srl1", interface="ethernet-1/1").link is None
    assert Target(device="srl1", peer="10.1.12.1").link is None  # not a link alert


# --- pause --------------------------------------------------------------------------------


def test_api_pause_refuses_and_resume_lifts_it(guard):
    guard.pause()
    assert admit(guard, "srl1") == "paused"
    assert admit(guard, "srl1", DRY) == "paused"
    guard.resume()
    assert admit(guard, "srl1") == "live"


def test_pause_file_refuses_until_removed(guard, tmp_path):
    (tmp_path / "PAUSE").touch()
    assert admit(guard, "srl1") == "paused: PAUSE file"
    guard.resume()  # does not override the file
    assert guard.state().paused is True
    (tmp_path / "PAUSE").unlink()
    assert admit(guard, "srl1") == "live"


# --- state survives a restart -------------------------------------------------------------


def test_restart_keeps_cooldowns_bucket_circuit_and_pause(clock, state_path):
    g1 = Guard(False, state_path, clock=clock)
    admit(g1, "srl1")
    admit(g1, "srl2")
    g1.record_outcome(failed=True)
    g2 = Guard(False, state_path, clock=clock)  # "restart"
    assert admit(g2, "srl1") == "cooldown: 600s left"
    assert g2.state().tokens == 1
    g2.record_outcome(failed=True)  # second in a row, across the restart
    g3 = Guard(False, state_path, clock=clock)
    assert g3.state().circuit_open is True
    g3.resume()
    g3.pause()
    assert Guard(False, state_path, clock=clock).state().paused is True


# --- through the receiver -----------------------------------------------------------------


class _Scripted(Action):
    """A live 'rollback' whose outcomes come from a list: no devices needed."""

    name = "rollback"
    live = True
    outcomes: ClassVar[list[str]] = []

    def plan(self, target: Target) -> Plan:
        return Plan(action=self.name, target=target, pre_check=[], act=[], verify=[], undo=[])

    def execute(self, target: Target, ctx: ActionContext) -> ActionResult:
        outcome = self.outcomes.pop(0) if self.outcomes else "success"
        now = utcnow()
        return ActionResult(
            plan=self.plan(target),
            dry_run=False,
            outcome=outcome,  # type: ignore[arg-type]
            reason=f"scripted {outcome}",
            verify={"success": "ok", "failed": "failed"}.get(outcome),  # type: ignore[arg-type]
            started_at=now,
            done_at=now,
        )


@pytest.fixture
def live(tmp_path, audit_path, monkeypatch) -> TestClient:
    monkeypatch.setitem(ACTIONS, "rollback", _Scripted())
    _Scripted.outcomes = []
    settings = Settings(
        token=TOKEN,
        dry_run=False,
        audit_path=audit_path,
        state_path=tmp_path / "state" / "guard.sqlite3",
        pause_file=tmp_path / "PAUSE",
    )
    ctx = ActionContext(inventory=Inventory.load(ROOT / "inventory.yml"), creds=CREDS)
    return TestClient(create_app(settings, ctx))


def _drift(client: TestClient, device: str, n: int) -> None:
    p = with_labels(load_payload("config_drift_firing"), device=device)
    p["alerts"][0]["fingerprint"] = f"drift-{device}"
    p["alerts"][0]["startsAt"] = f"2026-12-07T12:0{n}:00Z"
    assert client.post("/alerts", json=p, headers=AUTH).status_code == 202


def _gauge(client: TestClient, name: str) -> float:
    m = re.search(rf"^{name} (\S+)$", client.get("/metrics").text, re.M)
    assert m, name
    return float(m.group(1))


def test_acceptance_three_rollbacks_then_circuit_open(live, audit_lines):
    """make chaos SCN=drift on srl1, srl2, srl3, then srl1 again inside 15 min."""
    assert _gauge(live, "netheal_circuit_open") == 0
    for n, device in enumerate(("srl1", "srl2", "srl3", "srl1")):
        _drift(live, device, n)
    lines = audit_lines()
    assert [ln["decision"] for ln in lines] == ["success", "success", "success", "refused"]
    assert lines[3]["reason"].startswith("circuit_open: rate limit")
    assert lines[3]["dry_run"] is False
    assert _gauge(live, "netheal_circuit_open") == 1
    assert live.get("/healthz").json()["circuit_open"] is True

    assert live.post("/resume", headers=AUTH).json() == {"paused": False, "circuit_open": False}
    assert _gauge(live, "netheal_circuit_open") == 0
    assert _gauge(live, "netheal_rate_limit_tokens") == 3


def test_two_failed_verifies_open_the_circuit_through_the_receiver(live, audit_lines):
    _Scripted.outcomes = ["failed", "failed"]
    for n, device in enumerate(("srl1", "srl2", "srl3")):
        _drift(live, device, n)
    lines = audit_lines()
    assert [ln["decision"] for ln in lines] == ["failed", "failed", "refused"]
    assert lines[2]["reason"] == "circuit_open: 2 failed actions in a row"
    assert _gauge(live, "netheal_circuit_open") == 1


def test_noop_returns_the_token(live, audit_lines):
    _Scripted.outcomes = ["noop"] * 5
    for n, device in enumerate(("srl1", "srl2", "srl3", "srl1", "srl2")):
        _drift(live, device, n)
    assert all(ln["decision"] == "ignored" for ln in audit_lines())
    assert _gauge(live, "netheal_circuit_open") == 0


def test_pause_file_through_the_receiver(live, audit_lines, tmp_path):
    (tmp_path / "PAUSE").touch()
    _drift(live, "srl1", 0)
    assert audit_lines()[0]["reason"] == "paused: PAUSE file"
    assert _gauge(live, "netheal_paused") == 1


# --- rule and route -------------------------------------------------------------------------


def test_circuit_open_rule():
    rules = yaml.safe_load((ROOT / "prometheus/netheal.rules.yml").read_text(encoding="utf-8"))
    alerts = {r.get("alert"): r for g in rules["groups"] for r in g["rules"]}
    rule = alerts["NethealCircuitOpen"]
    assert rule["expr"].strip() == "netheal_circuit_open == 1"
    assert rule["labels"]["device"] == "netheal"


def test_circuit_open_is_not_routed_to_netheal():
    route = yaml.safe_load((ROOT / "alertmanager/netheal-route.yml").read_text(encoding="utf-8"))
    [matcher] = route["route"]["matchers"]
    regex = matcher.split("=~", 1)[1].strip().strip('"')
    assert re.fullmatch(regex, "ConfigDrift")
    assert not re.fullmatch(regex, "NethealCircuitOpen")


def test_receiver_is_scraped():
    jobs = yaml.safe_load((ROOT / "prometheus/netheal-scrape.yml").read_text(encoding="utf-8"))
    targets = {j["job_name"]: j["static_configs"][0]["targets"] for j in jobs}
    assert targets["netheal"] == ["netheal:9700"]
