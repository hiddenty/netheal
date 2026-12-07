from __future__ import annotations

import pytest

from tests.conftest import AUTH, load_payload


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "test-token"}],
    ids=["missing", "wrong-token", "no-bearer-prefix"],
)
def test_alerts_rejects_bad_auth(client, audit_lines, headers):
    resp = client.post("/alerts", json=load_payload("config_drift_firing"), headers=headers)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == "Bearer"
    assert audit_lines() == []


def test_alerts_accepts_good_token(client):
    resp = client.post("/alerts", json=load_payload("config_drift_firing"), headers=AUTH)
    assert resp.status_code == 202
    assert resp.json() == {"accepted": 1}


@pytest.mark.parametrize("path", ["/pause", "/resume"])
def test_pause_resume_require_auth(client, path):
    assert client.post(path).status_code == 401
    assert client.post(path, headers=AUTH).status_code == 200


def test_healthz_and_metrics_are_open(client):
    assert client.get("/healthz").json() == {
        "status": "ok",
        "paused": False,
        "circuit_open": False,
        "dry_run": True,
    }
    assert client.get("/metrics").status_code == 200


def test_invalid_payload_is_422(client):
    assert client.post("/alerts", json={"version": "3"}, headers=AUTH).status_code == 422


def test_empty_token_refuses_to_start():
    from netheal.app import Settings

    with pytest.raises(ValueError):
        Settings.from_env({"NETHEAL_TOKEN": ""})
