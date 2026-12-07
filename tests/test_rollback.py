from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from netheal.actions import Target
from netheal.actions.base import ActionContext
from netheal.actions.rollback import Rollback
from netheal.app import Settings, create_app
from netheal.drivers.srl import Inventory
from netheal.lkg import bless, lkg_commit
from tests.conftest import AUTH, TOKEN, load_payload
from tests.fake_srl import FakeSRL
from tests.test_srl_driver import CREDS, RUNNING

INVENTORY = Inventory.model_validate({"devices": {"srl1": {"host": "10.80.80.11"}}})
ROGUE_PATH = "/interface[name=ethernet-1/1]/description"


def _drifted() -> dict[str, Any]:
    cfg = copy.deepcopy(RUNNING)
    cfg["srl_nokia-interfaces:interface"][0]["description"] = "rogue"
    return cfg


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _ctx(transport: httpx.BaseTransport, clock: FakeClock) -> ActionContext:
    return ActionContext(
        inventory=INVENTORY,
        creds=CREDS,
        transport_for=lambda _d: transport,
        clock=clock,
        sleep=clock.sleep,
    )


def _methods(fake: FakeSRL) -> list[str]:
    return [r["method"] for r in fake.requests]


@pytest.fixture
def lkg(netdrift) -> str:
    bless("srl1", RUNNING)
    return lkg_commit("srl1")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def test_rollback_restores_lkg_and_verifies(lkg, clock):
    fake = FakeSRL(_drifted())
    result = Rollback().run(Target(device="srl1"), dry_run=False, ctx=_ctx(fake.transport, clock))
    assert result.outcome == "success"
    assert result.verify == "ok"
    assert result.verified_at is not None
    assert fake.running == RUNNING
    assert _methods(fake) == ["get", "validate", "set", "get"]
    validate, set_ = fake.requests[1], fake.requests[2]
    for req in (validate, set_):
        [cmd] = req["params"]["commands"]
        assert cmd == {"action": "replace", "path": "/", "value": RUNNING}
    assert result.facts == {
        "lkg_tag": "lkg/srl1",
        "lkg_commit": lkg,
        "changed_count": 1,
        "changed_paths": [ROGUE_PATH],
        "verify_polls": 1,
    }
    assert set(result.timings_ms) == {"pre_check_ms", "act_ms", "verify_ms", "total_ms"}


def test_rollback_is_noop_when_running_equals_lkg(lkg, clock):
    fake = FakeSRL(RUNNING)
    result = Rollback().run(Target(device="srl1"), dry_run=False, ctx=_ctx(fake.transport, clock))
    assert result.outcome == "noop"
    assert _methods(fake) == ["get"]  # never validated or set


def test_validate_rejection_stops_before_set(lkg, clock):
    fake = FakeSRL(_drifted())

    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "validate":
            fake.fail_next = "Schema validation failed"
        return fake.handle(request)

    result = Rollback().run(
        Target(device="srl1"), dry_run=False, ctx=_ctx(httpx.MockTransport(handler), clock)
    )
    assert result.outcome == "failed"
    assert result.reason.startswith("pre-check: ")
    assert "Schema validation failed" in result.reason
    assert "set" not in _methods(fake)
    assert fake.running == _drifted()


def test_verify_polls_every_2s_and_fails_after_30s(lkg, clock):
    fake = FakeSRL(_drifted())

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] == "set":  # device accepts the commit but nothing changes
            return httpx.Response(200, json={"result": [{}], "id": body["id"], "jsonrpc": "2.0"})
        return fake.handle(request)

    result = Rollback().run(
        Target(device="srl1"), dry_run=False, ctx=_ctx(httpx.MockTransport(handler), clock)
    )
    assert result.outcome == "failed"
    assert result.verify == "failed"
    assert result.verified_at is None
    assert result.facts["verify_polls"] == 16  # t = 0, 2, ... 30
    assert result.facts["remaining_paths"] == [ROGUE_PATH]
    assert result.timings_ms["verify_ms"] == 30_000


def test_missing_lkg_fails_pre_check_without_touching_device(netdrift, clock):
    fake = FakeSRL(_drifted())
    result = Rollback().run(Target(device="srl1"), dry_run=False, ctx=_ctx(fake.transport, clock))
    assert result.outcome == "failed"
    assert "no tag lkg/srl1" in result.reason
    assert fake.requests == []


def test_live_rollback_through_the_receiver(lkg, clock, audit_path, tmp_path):
    runbooks = tmp_path / "runbooks.yml"
    runbooks.write_text(
        "runbooks:\n  ConfigDrift:\n    action: rollback\n    dry_run: false\n"
        "    cooldown_s: 600\n    required_labels: [device]\n",
        encoding="utf-8",
    )
    fake = FakeSRL(_drifted())
    settings = Settings(token=TOKEN, dry_run=False, audit_path=audit_path, runbooks_path=runbooks)
    client = TestClient(create_app(settings, _ctx(fake.transport, clock)))
    assert (
        client.post("/alerts", json=load_payload("config_drift_firing"), headers=AUTH).status_code
        == 202
    )

    [line] = [json.loads(ln) for ln in audit_path.read_text(encoding="utf-8").splitlines()]
    assert line["decision"] == "success"
    assert line["verify"] == "ok"
    assert line["dry_run"] is False
    assert line["facts"]["lkg_commit"] == lkg
    assert line["facts"]["changed_paths"] == [ROGUE_PATH]
    assert {"pre_check_ms", "act_ms", "verify_ms", "total_ms", "received_to_verified_ms"} <= set(
        line["timings_ms"]
    )
    assert fake.running == RUNNING
