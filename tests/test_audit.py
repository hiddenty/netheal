from __future__ import annotations

import os

from tests.conftest import load_payload, post

FIELDS = {
    "ts",
    "fingerprint",
    "alertname",
    "labels",
    "runbook",
    "device",
    "dry_run",
    "decision",
    "reason",
    "plan",
    "alert_starts_at",
    "received_at",
    "action_started_at",
    "action_done_at",
    "verified_at",
    "verify",
    "timings_ms",
    "facts",
}


def test_dry_run_line_has_every_field(client, audit_lines):
    post(client, load_payload("config_drift_firing"))
    [line] = audit_lines()
    assert set(line) == FIELDS
    assert line["fingerprint"] == "3f1c9a7e2b6d4c10"
    assert line["alertname"] == "ConfigDrift"
    assert line["labels"]["source"] == "netheal-drift"
    assert line["alert_starts_at"] == "2026-12-06T15:00:00Z"
    assert line["received_at"] <= line["action_started_at"] <= line["action_done_at"]
    assert line["action_done_at"] <= line["ts"]
    assert line["verified_at"] is None  # dry run: nothing changed, nothing to verify


def test_ignored_line_has_no_action_timings(client, audit_lines):
    post(client, load_payload("config_drift_resolved"))
    [line] = audit_lines()
    assert set(line) == FIELDS
    assert line["action_started_at"] is None
    assert line["action_done_at"] is None


def test_appends_and_never_truncates(client, audit_path, audit_lines):
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_path.write_text('{"existing": true}\n', encoding="utf-8")
    post(client, load_payload("config_drift_firing"))
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == '{"existing": true}'
    assert len(lines) == 2


def test_fsyncs_every_line(client, monkeypatch):
    calls: list[int] = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd)))
    post(client, load_payload("config_drift_firing"))
    post(client, load_payload("link_flapping_firing"))
    assert len(calls) == 2


def test_handler_error_still_writes_a_failed_line(client, audit_lines, monkeypatch):
    from netheal.actions import ACTIONS

    def boom(*_a, **_k):
        raise RuntimeError("stub exploded")

    monkeypatch.setattr(ACTIONS["rollback"], "run", boom)
    post(client, load_payload("config_drift_firing"))
    [line] = audit_lines()
    assert line["decision"] == "failed"
    assert line["reason"] == "RuntimeError: stub exploded"
