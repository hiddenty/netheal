from __future__ import annotations

from netheal.models import AlertmanagerPayload
from netheal.router import Router, load_runbooks
from tests.conftest import ROOT, load_payload, post


def test_resend_is_ignored_as_duplicate(client, audit_lines):
    payload = load_payload("config_drift_firing")
    post(client, payload)
    post(client, payload)
    first, second = audit_lines()
    assert first["decision"] == "dry_run"
    assert (second["decision"], second["reason"]) == ("ignored", "duplicate")


def test_same_fingerprint_new_starts_at_is_not_a_duplicate():
    router = Router(load_runbooks(ROOT / "runbooks.yml"))
    alert = AlertmanagerPayload.model_validate(load_payload("config_drift_firing")).alerts[0]
    later = alert.model_copy(update={"starts_at": alert.starts_at.replace(minute=30)})
    assert router.route(alert).decision == "route"
    assert router.route(alert).reason == "duplicate"
    assert router.route(later).decision == "route"


def test_resolved_does_not_consume_dedupe_slot():
    router = Router(load_runbooks(ROOT / "runbooks.yml"))
    resolved = AlertmanagerPayload.model_validate(load_payload("config_drift_resolved")).alerts[0]
    firing = AlertmanagerPayload.model_validate(load_payload("config_drift_firing")).alerts[0]
    assert router.route(resolved).reason == "resolved"
    assert router.route(firing).decision == "route"


def test_seen_set_is_bounded():
    router = Router(load_runbooks(ROOT / "runbooks.yml"), max_seen=2)
    base = AlertmanagerPayload.model_validate(load_payload("config_drift_firing")).alerts[0]
    alerts = [base.model_copy(update={"fingerprint": f"fp{i}"}) for i in range(3)]
    for a in alerts:
        router.route(a)
    assert router.route(alerts[0]).decision == "route"  # evicted, so seen as new
    assert router.route(alerts[2]).reason == "duplicate"
