from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from netheal.attach import (
    AM_YML,
    DASHBOARD_DST,
    GIT_EXCLUDE,
    PROM_YML,
    RULES_DST,
    TOKEN_DST,
    AttachError,
    main,
)

ROOT = Path(__file__).resolve().parent.parent

# Trimmed copies of netpulse's files (comments kept: attach must not lose them).
PROM = """\
# netpulse Prometheus.
---
global:
  scrape_interval: 15s

rule_files:
  - /etc/prometheus/rules/*.yml

scrape_configs:
  # Telegraf's prometheus_client output.
  - job_name: telegraf
    static_configs:
      - targets: ["telegraf:9273"]

  - job_name: prometheus
    static_configs:
      - targets: ["localhost:9090"]
"""

AM = """\
# Alertmanager.
---
route:
  receiver: alert-receiver
  group_by: [device]
  group_wait: 30s
  routes:
    # Critical alerts: 30s group_interval.
    - matchers:
        - severity = "critical"
      group_interval: 30s

receivers:
  - name: alert-receiver
    webhook_configs:
      - url: http://alert-receiver:8080/alerts
        send_resolved: true

inhibit_rules:
  - source_matchers:
      - alertname = "TelemetryMissing"
    target_matchers:
      - alertname != "TelemetryMissing"
    equal: [device]
"""


@pytest.fixture
def netpulse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    np = tmp_path / "netpulse"
    (np / "prometheus" / "rules").mkdir(parents=True)
    (np / "alertmanager").mkdir()
    (np / ".git" / "info").mkdir(parents=True)
    (np / PROM_YML).write_text(PROM, encoding="utf-8")
    (np / AM_YML).write_text(AM, encoding="utf-8")
    (np / GIT_EXCLUDE).write_text("# git ls-files --others --exclude-from=.git/info/exclude\n")
    monkeypatch.setenv("NETHEAL_TOKEN", "s3cret-token")
    return np


def run(mode: str, np: Path) -> int:
    return main([mode, "--netpulse", str(np), "--src", str(ROOT)])


def test_attach_merges_route_first_with_catch_all_last(netpulse):
    assert run("attach", netpulse) == 0
    am = yaml.safe_load((netpulse / AM_YML).read_text(encoding="utf-8"))
    routes = am["route"]["routes"]
    assert routes[0]["receiver"] == "netheal"
    assert routes[0]["continue"] is True
    assert routes[0]["group_by"] == ["alertname", "device"]
    assert routes[1]["matchers"] == ['severity = "critical"']  # netpulse's route kept
    assert routes[-1] == {"receiver": "alert-receiver"}
    assert am["route"]["receiver"] == "alert-receiver"
    [netheal] = [r for r in am["receivers"] if r["name"] == "netheal"]
    hook = netheal["webhook_configs"][0]
    assert hook["url"] == "http://netheal:9700/alerts"
    assert hook["send_resolved"] is True
    assert hook["http_config"]["authorization"] == {
        "type": "Bearer",
        "credentials_file": "/etc/alertmanager/netheal.token",
    }
    assert am["inhibit_rules"]  # untouched


def test_attach_adds_scrape_job_rules_and_token(netpulse):
    run("attach", netpulse)
    prom = yaml.safe_load((netpulse / PROM_YML).read_text(encoding="utf-8"))
    assert [j["job_name"] for j in prom["scrape_configs"]] == [
        "telegraf",
        "prometheus",
        "netheal-drift",
        "netheal",
    ]
    rules = yaml.safe_load((netpulse / RULES_DST).read_text(encoding="utf-8"))
    assert rules["groups"][0]["rules"][0]["alert"] == "ConfigDrift"
    dashboard = json.loads((netpulse / DASHBOARD_DST).read_text(encoding="utf-8"))
    assert dashboard["uid"] == "netheal"
    token = netpulse / TOKEN_DST
    assert token.read_text(encoding="utf-8") == "s3cret-token"
    if os.name == "posix":
        assert token.stat().st_mode & 0o777 == 0o644
    assert "/alertmanager/netheal.token" in (netpulse / GIT_EXCLUDE).read_text()


def test_comments_survive_and_detach_restores_byte_for_byte(netpulse):
    exclude = (netpulse / GIT_EXCLUDE).read_text()
    run("attach", netpulse)
    merged = (netpulse / AM_YML).read_text(encoding="utf-8")
    assert "# Critical alerts: 30s group_interval." in merged
    assert run("detach", netpulse) == 0
    assert (netpulse / PROM_YML).read_text(encoding="utf-8") == PROM
    assert (netpulse / AM_YML).read_text(encoding="utf-8") == AM
    assert (netpulse / GIT_EXCLUDE).read_text() == exclude
    assert not (netpulse / RULES_DST).exists()
    assert not (netpulse / DASHBOARD_DST).exists()
    assert not (netpulse / TOKEN_DST).exists()


def test_attach_is_idempotent(netpulse, capsys):
    run("attach", netpulse)
    first = {p: (netpulse / p).read_text(encoding="utf-8") for p in (PROM_YML, AM_YML)}
    capsys.readouterr()
    assert run("attach", netpulse) == 0
    assert "0 netpulse file(s) changed" in capsys.readouterr().out
    assert {p: (netpulse / p).read_text(encoding="utf-8") for p in first} == first


def test_diff_is_printed_but_token_never_is(netpulse, capsys):
    run("attach", netpulse)
    out = capsys.readouterr().out
    assert "+++ b/alertmanager/alertmanager.yml" in out
    assert "+++ b/prometheus/prometheus.yml" in out
    assert "--- /dev/null" in out  # the rules file is new
    assert "content not shown" in out
    assert "s3cret-token" not in out


def test_alertmanager_without_child_routes(netpulse):
    (netpulse / AM_YML).write_text(
        "route:\n  receiver: default\nreceivers:\n  - name: default\n", encoding="utf-8"
    )
    run("attach", netpulse)
    am = yaml.safe_load((netpulse / AM_YML).read_text(encoding="utf-8"))
    assert [r["receiver"] for r in am["route"]["routes"]] == ["netheal", "default"]
    run("detach", netpulse)
    assert (netpulse / AM_YML).read_text(encoding="utf-8") == (
        "route:\n  receiver: default\nreceivers:\n  - name: default\n"
    )


def test_empty_token_is_refused(netpulse, monkeypatch, capsys):
    monkeypatch.setenv("NETHEAL_TOKEN", "")
    assert run("attach", netpulse) == 1
    assert "NETHEAL_TOKEN is empty" in capsys.readouterr().err
    assert (netpulse / AM_YML).read_text(encoding="utf-8") == AM


def test_existing_netheal_receiver_is_an_error(netpulse):
    from netheal.attach import RouteFragment, attach_alertmanager

    frag = RouteFragment.model_validate(
        yaml.safe_load((ROOT / "alertmanager" / "netheal-route.yml").read_text(encoding="utf-8"))
    )
    with pytest.raises(AttachError, match="already has a receiver"):
        attach_alertmanager(AM.replace("receivers:\n", "receivers:\n  - name: netheal\n"), frag)
