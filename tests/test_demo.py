from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta

import pytest

from demo import run
from demo.run import AuditLine, RunResult, Timing, matches, p95, summarize

T0 = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _row(scenario: str, n: int, total: float | None, outcome: str = "verified") -> RunResult:
    stages = {"detect_s": 20.0 + n, "notify_s": 2.0, "act_s": 1.5, "verify_s": 0.5}
    return RunResult(
        run_id=f"{scenario}-srl{n}-{n}",
        scenario=scenario,  # type: ignore[arg-type]
        device=f"srl{n}",
        interface="",
        outcome=outcome,  # type: ignore[arg-type]
        acted_on=f"srl{n}",
        t0=T0 + timedelta(minutes=n),
        total_s=total,
        **(stages if outcome == "verified" else {}),
    )


def _line(**kw: object) -> AuditLine:
    base = {
        "alertname": "LinkFlapping",
        "labels": {"device": "srl2", "interface": "ethernet-1/1"},
        "runbook": "drain",
        "decision": "success",
        "reason": "",
        "alert_starts_at": T0,
        "received_at": T0,
        "facts": {"peer_device": "srl1", "peer_interface": "ethernet-1/1"},
    }
    return AuditLine.model_validate(base | kw)


def test_flap_matches_either_end_of_the_link():
    assert matches(_line(), "flap", "srl1", "ethernet-1/1")  # far end acted
    assert matches(_line(), "flap", "srl2", "ethernet-1/1")  # this end acted
    assert not matches(_line(), "flap", "srl1", "ethernet-1/2")
    assert not matches(_line(runbook="undrain"), "flap", "srl1", "ethernet-1/1")


def test_drift_matches_device_and_rollback_only():
    line = _line(alertname="ConfigDrift", runbook="rollback", labels={"device": "srl3"})
    assert matches(line, "drift", "srl3", "")
    assert not matches(line, "drift", "srl1", "")
    assert not matches(line.model_copy(update={"runbook": None}), "drift", "srl3", "")


def test_p95_and_summary_use_verified_runs_only():
    rows = [_row("drift", n, 20.0 + n * 2) for n in range(1, 5)] + [
        _row("drift", 5, None, "timeout")
    ]
    s = summarize(rows)["drift"]
    assert (s["runs"], s["verified"]) == (5, 4)
    med, high = s["stats"]["total"]
    assert med == 25.0
    assert high == pytest.approx(p95([22.0, 24.0, 26.0, 28.0]))
    assert 27.0 < high <= 28.0
    assert p95([3.0]) == 3.0


@pytest.fixture
def paths(tmp_path, monkeypatch):
    for name, rel in (
        ("RESULTS_CSV", "results.csv"),
        ("TIMING_JSON", "timing.json"),
        ("RESULTS_MD", "results.md"),
        ("TTR_PNG", "img/ttr.png"),
    ):
        monkeypatch.setattr(run, name, tmp_path / rel)
    monkeypatch.setattr(run, "ROOT", tmp_path)
    return tmp_path


def test_sample_rebuild_writes_markdown_and_png_matching_the_csv(paths):
    rows = (
        [_row("drift", n, 20.0 + n) for n in range(1, 6)]
        + [_row("flap", n, 60.0 + n) for n in range(1, 5)]
        + [_row("flap", 5, None, "timeout")]
    )
    run.write_csv(rows)
    timing = Timing(
        scrape_interval={"global": "15s", "netheal-drift": "5s", "telegraf": "15s"},
        rule_eval_interval="5s",
        for_={"ConfigDrift": "15s", "LinkFlapping": "0s"},
        group_wait="0s",
        drift_check_interval="10s",
        captured_at=T0,
    )
    (paths / "timing.json").write_text(timing.model_dump_json(), encoding="utf-8")
    assert run.main(["--sample"]) == 0

    with (paths / "results.csv").open(encoding="utf-8") as fh:
        assert len(list(csv.DictReader(fh))) == 10
    md = (paths / "results.md").read_text(encoding="utf-8")
    assert "**9 of 10 runs verified.**" in md
    assert "| drift -> rollback (ConfigDrift) | 5/5 |" in md
    assert "**23.0 / 24.8**" in md  # drift total: median / p95 of 21..25
    assert "| flap -> drain (LinkFlapping) | 4/5 |" in md
    assert "| `for` | 15s (ConfigDrift) | 0s (LinkFlapping) |" in md
    png = (paths / "img" / "ttr.png").read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")
    assert (width, height) == (1600, 700)
