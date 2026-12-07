from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

from netheal.drift import SOURCE, DriftChecker, create_app
from netheal.drivers.srl import Inventory
from netheal.lkg import bless
from tests.fake_srl import FakeSRL
from tests.test_srl_driver import CREDS, RUNNING

INVENTORY = Inventory.model_validate(
    {"devices": {"srl1": {"host": "10.80.80.11"}, "srl2": {"host": "10.80.80.12"}}}
)


def _srl2_running():
    cfg = copy.deepcopy(RUNNING)
    cfg["srl_nokia-system:system"]["name"]["host-name"] = "srl2"
    return cfg


@pytest.fixture
def fakes() -> dict[str, FakeSRL]:
    return {"srl1": FakeSRL(RUNNING), "srl2": FakeSRL(_srl2_running(), device="srl2")}


@pytest.fixture
def checker(netdrift, fakes) -> DriftChecker:
    bless("srl1", RUNNING)
    bless("srl2", _srl2_running())
    return DriftChecker(INVENTORY, CREDS, transport_for=lambda d: fakes[d].transport)


@pytest.fixture
def client(checker) -> TestClient:
    return TestClient(create_app(checker, start_loop=False))


def _metric(text: str, line_start: str) -> str:
    [line] = [ln for ln in text.splitlines() if ln.startswith(line_start)]
    return line.rsplit(" ", 1)[1]


def test_no_drift_after_bless(checker, client):
    checker.check_all()
    text = client.get("/metrics").text
    assert _metric(text, f'netheal_config_drift{{device="srl2",source="{SOURCE}"}}') == "0.0"
    assert _metric(text, 'netheal_config_drift_paths{device="srl2"}') == "0.0"
    assert _metric(text, 'netheal_drift_check_success{device="srl2"}') == "1.0"
    assert float(_metric(text, "netheal_drift_check_timestamp ")) > 0


def test_rogue_change_is_drift_with_path(checker, client, fakes):
    checker.check_all()
    fakes["srl2"].running["srl_nokia-interfaces:interface"][0]["description"] = "rogue"
    checker.check_all()
    text = client.get("/metrics").text
    assert _metric(text, f'netheal_config_drift{{device="srl2",source="{SOURCE}"}}') == "1.0"
    assert _metric(text, 'netheal_config_drift_paths{device="srl2"}') == "1.0"
    assert _metric(text, f'netheal_config_drift{{device="srl1",source="{SOURCE}"}}') == "0.0"
    report = client.get("/drift/srl2").json()
    assert report["drift"] is True
    assert report["paths"] == ["/interface[name=ethernet-1/1]/description"]
    assert len(report["lkg_commit"]) == 40


def test_rebless_clears_drift(checker, fakes):
    fakes["srl2"].running["srl_nokia-system:system"]["name"]["host-name"] = "renamed"
    checker.check_all()
    assert checker.report("srl2").drift
    bless("srl2", fakes["srl2"].running)
    checker.check_all()
    assert not checker.report("srl2").drift


def test_failed_check_keeps_last_drift_value(checker, client, fakes):
    fakes["srl2"].running["srl_nokia-system:system"]["name"]["host-name"] = "renamed"
    checker.check_all()
    fakes["srl2"].fail_next = "boom"
    checker.check_all()
    text = client.get("/metrics").text
    assert _metric(text, 'netheal_drift_check_success{device="srl2"}') == "0.0"
    assert _metric(text, f'netheal_config_drift{{device="srl2",source="{SOURCE}"}}') == "1.0"
    report = client.get("/drift/srl2").json()
    assert report["ok"] is False and "boom" in report["error"]


def test_device_without_lkg_is_a_failed_check(netdrift, fakes):
    bless("srl1", RUNNING)
    checker = DriftChecker(INVENTORY, CREDS, transport_for=lambda d: fakes[d].transport)
    checker.check_all()
    report = checker.report("srl2")
    assert report.ok is False
    assert "no tag lkg/srl2" in report.error


def test_metrics_carry_no_paths_or_ips(checker, client, fakes):
    fakes["srl2"].running["srl_nokia-interfaces:interface"][0]["description"] = "rogue"
    checker.check_all()
    samples = "\n".join(
        ln for ln in client.get("/metrics").text.splitlines() if ln.startswith("netheal_")
    )
    for forbidden in ("interface[", "10.80.80", "rogue", "description"):
        assert forbidden not in samples


def test_unknown_device_report_is_404(client):
    assert client.get("/drift/srl9").status_code == 404


def test_loop_runs_checks_until_stopped(checker):
    import threading

    stop = threading.Event()
    calls = []
    real = checker.check_all

    def counting():
        calls.append(1)
        real()
        if len(calls) >= 2:
            stop.set()

    checker.check_all = counting
    checker.run_forever(0.01, stop)
    assert len(calls) == 2
