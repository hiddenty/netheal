from __future__ import annotations

import pytest

from tests.conftest import AUTH, load_payload, post, with_labels


@pytest.mark.parametrize(
    ("payload", "runbook", "device"),
    [
        ("config_drift_firing", "rollback", "srl1"),
        ("link_flapping_firing", "drain", "srl2"),
        ("bgp_session_down_firing", "notify", "srl1"),
    ],
)
def test_firing_alert_routes_to_runbook_as_dry_run(client, audit_lines, payload, runbook, device):
    assert post(client, load_payload(payload)) == 202
    [line] = audit_lines()
    assert line["decision"] == "dry_run"
    assert line["runbook"] == runbook
    assert line["device"] == device
    assert line["dry_run"] is True
    assert line["plan"]["action"] == runbook
    assert line["plan"]["target"]["device"] == device


@pytest.mark.parametrize(
    "payload", ["config_drift_resolved", "link_flapping_resolved", "bgp_session_down_resolved"]
)
def test_resolved_alert_is_ignored(client, audit_lines, payload):
    post(client, load_payload(payload))
    [line] = audit_lines()
    assert (line["decision"], line["reason"], line["runbook"]) == ("ignored", "resolved", None)


def test_unknown_alertname_is_ignored(client, audit_lines):
    post(client, with_labels(load_payload("config_drift_firing"), alertname="RouterCPUHigh"))
    [line] = audit_lines()
    assert (line["decision"], line["reason"]) == ("ignored", "no runbook for alertname")


@pytest.mark.parametrize(
    ("payload", "label"),
    [
        ("config_drift_firing", "device"),
        ("link_flapping_firing", "interface"),
        ("bgp_session_down_firing", "peer"),
    ],
)
def test_missing_required_label_is_refused(client, audit_lines, payload, label):
    post(client, with_labels(load_payload(payload), **{label: None}))
    [line] = audit_lines()
    assert line["decision"] == "refused"
    assert line["reason"] == f"missing required labels: {label}"
    assert line["plan"] is None


def test_pause_refuses_then_resume_allows(client, audit_lines):
    client.post("/pause", headers=AUTH)
    post(client, load_payload("config_drift_firing"))
    client.post("/resume", headers=AUTH)
    post(client, load_payload("link_flapping_firing"))
    paused, resumed = audit_lines()
    assert (paused["decision"], paused["reason"]) == ("refused", "paused")
    assert resumed["decision"] == "dry_run"


def test_cooldown_refuses_new_occurrence_on_same_target(client, audit_lines):
    first = load_payload("config_drift_firing")
    again = load_payload("config_drift_firing")
    again["alerts"][0]["startsAt"] = "2026-12-06T15:01:00Z"  # new occurrence, not a duplicate
    post(client, first)
    post(client, again)
    one, two = audit_lines()
    assert one["decision"] == "dry_run"
    assert two["decision"] == "refused"
    assert two["reason"].startswith("cooldown: ")


def test_live_run_of_action_without_device_steps_is_refused(make_client, audit_lines, tmp_path):
    runbooks = tmp_path / "runbooks.yml"
    runbooks.write_text(
        "runbooks:\n  LinkFlapping:\n    action: notify\n    dry_run: false\n"
        "    cooldown_s: 0\n    required_labels: [device, interface]\n",
        encoding="utf-8",
    )
    client = make_client(dry_run=False, runbooks=runbooks)
    post(client, load_payload("link_flapping_firing"))
    [line] = audit_lines()
    assert line["decision"] == "refused"
    assert line["dry_run"] is False
    assert line["reason"] == "live run not implemented for notify"


def test_global_dry_run_overrides_runbook(make_client, audit_lines, tmp_path):
    runbooks = tmp_path / "runbooks.yml"
    runbooks.write_text(
        "runbooks:\n  ConfigDrift:\n    action: rollback\n    dry_run: false\n"
        "    cooldown_s: 0\n    required_labels: [device]\n",
        encoding="utf-8",
    )
    post(make_client(dry_run=True, runbooks=runbooks), load_payload("config_drift_firing"))
    assert audit_lines()[0]["decision"] == "dry_run"


def test_each_alert_in_a_group_gets_its_own_line(client, audit_lines):
    payload = load_payload("config_drift_firing")
    second = load_payload("bgp_session_down_firing")["alerts"][0]
    payload["alerts"].append(second)
    assert client.post("/alerts", json=payload, headers=AUTH).json() == {"accepted": 2}
    assert sorted(line["runbook"] for line in audit_lines()) == ["notify", "rollback"]


def test_metrics_count_received_and_outcomes(client):
    post(client, load_payload("config_drift_firing"))
    post(client, load_payload("config_drift_resolved"))
    text = client.get("/metrics").text
    assert 'netheal_alerts_received_total{alertname="ConfigDrift"} 2.0' in text
    assert 'netheal_actions_total{device="srl1",outcome="dry_run",runbook="rollback"} 1.0' in text
    assert 'netheal_actions_total{device="srl1",outcome="ignored",runbook="none"} 1.0' in text


def test_metrics_never_carry_ips_or_fingerprints(client):
    for name in ("bgp_session_down_firing", "link_flapping_firing", "config_drift_firing"):
        post(client, load_payload(name))
    samples = [ln for ln in client.get("/metrics").text.splitlines() if ln.startswith("netheal_")]
    joined = "\n".join(samples)
    for forbidden in ("10.1.12.1", "10.80.80.31", "peer=", "fingerprint", "3f1c9a7e2b6d4c10"):
        assert forbidden not in joined
