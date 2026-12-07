"""Demo harness: N chaos runs per scenario -> demo/results.csv, docs/results.md, docs/img/ttr.png.

  python -m demo.run --scenario drift|flap|all --runs 5     (make demo; needs the lab)
  python -m demo.run --sample                               (make demo SAMPLE=1; no lab)

Each run: wait until drift = 0 and no netheal-relevant alert fires, bless the device,
wait for a rate-limit token, run the chaos script (it writes t0 to demo/runs/<id>.json),
wait for the matching audit line (verify ok = verified; failed or 180 s timeout = failed),
undo (undrain for flap), wait 30 s. `netheal resume` only if the circuit opened.

Stages, from t0 and the audit line:
  detect = alert_starts_at - t0      notify = received_at - alert_starts_at
  act    = action_done_at - received_at   verify = verified_at - action_done_at
  total  = verified_at - t0

Runs in the demo image (demo/Dockerfile) on the netpulse network, with the Docker socket
and this repo mounted at its host path. Env: PROM_URL, AM_URL, NETHEAL_URL, NETHEAL_TOKEN.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
import yaml
from pydantic import BaseModel, ConfigDict

ROOT = Path(__file__).resolve().parent.parent
AUDIT = ROOT / "audit" / "actions.jsonl"
RESULTS_CSV = ROOT / "demo" / "results.csv"
TIMING_JSON = ROOT / "demo" / "timing.json"
RESULTS_MD = ROOT / "docs" / "results.md"
TTR_PNG = ROOT / "docs" / "img" / "ttr.png"

VERIFY_TIMEOUT_S = 180
SETTLE_S = 30
CLEAN_TIMEOUT_S = 300
TOKEN_TIMEOUT_S = 960
# Alerts that must not be firing before a run starts (netheal's own and those it acts on).
QUIET_ALERTS = {"ConfigDrift", "LinkFlapping", "BGPSessionDown", "NethealCircuitOpen"}

type Scenario = Literal["drift", "flap"]
SCENARIOS: tuple[Scenario, ...] = ("drift", "flap")
ALERTNAME: dict[Scenario, str] = {"drift": "ConfigDrift", "flap": "LinkFlapping"}
RUNBOOK: dict[Scenario, str] = {"drift": "rollback", "flap": "drain"}
# Rotation, so per-target cooldowns (600 s drift, 900 s per link) never block a run.
# Flap: one interface per router, each a different link of the triangle.
TARGETS: dict[Scenario, list[tuple[str, str]]] = {
    "drift": [("srl1", ""), ("srl2", ""), ("srl3", "")],
    "flap": [("srl1", "ethernet-1/1"), ("srl2", "ethernet-1/2"), ("srl3", "ethernet-1/2")],
}
STAGES = ("detect", "notify", "act", "verify")


def log(msg: str) -> None:
    print(f"{datetime.now(UTC):%H:%M:%S} {msg}", flush=True)


# --- models ---------------------------------------------------------------------------


class RunResult(BaseModel):
    """One row of demo/results.csv."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    scenario: Scenario
    device: str
    interface: str
    outcome: Literal["verified", "failed", "timeout"]
    acted_on: str  # device/interface the audit line is for (flap: either end of the link)
    t0: datetime
    alert_starts_at: datetime | None = None
    received_at: datetime | None = None
    action_done_at: datetime | None = None
    verified_at: datetime | None = None
    detect_s: float | None = None
    notify_s: float | None = None
    act_s: float | None = None
    verify_s: float | None = None
    total_s: float | None = None
    reason: str = ""


class Timing(BaseModel):
    """Prometheus / Alertmanager timing settings in force during the runs."""

    model_config = ConfigDict(frozen=True)

    scrape_interval: dict[str, str]  # job -> interval
    rule_eval_interval: str  # netheal rule group
    for_: dict[str, str]  # alertname -> for
    group_wait: str  # netheal Alertmanager route
    drift_check_interval: str
    captured_at: datetime


class AuditLine(BaseModel):
    model_config = ConfigDict(extra="ignore")

    alertname: str
    labels: dict[str, str]
    runbook: str | None
    decision: str
    reason: str
    verify: str | None = None
    alert_starts_at: datetime
    received_at: datetime
    action_done_at: datetime | None = None
    verified_at: datetime | None = None
    facts: dict[str, Any] | None = None


# --- the lab ----------------------------------------------------------------------------


class Lab:
    def __init__(self) -> None:
        self.prom = os.environ.get("PROM_URL", "http://10.80.80.41:9090").rstrip("/")
        self.am = os.environ.get("AM_URL", "http://10.80.80.61:9093").rstrip("/")
        self.netheal = os.environ.get("NETHEAL_URL", "http://netheal:9700").rstrip("/")
        token = os.environ.get("NETHEAL_TOKEN", "")
        if not token:
            raise SystemExit("NETHEAL_TOKEN not set (make demo passes --env-file .env)")
        self.http = httpx.Client(timeout=10.0)
        self.auth = {"Authorization": f"Bearer {token}"}

    def query(self, promql: str) -> list[dict[str, Any]]:
        r = self.http.get(f"{self.prom}/api/v1/query", params={"query": promql})
        r.raise_for_status()
        return list(r.json()["data"]["result"])

    def firing(self) -> list[str]:
        r = self.http.get(f"{self.prom}/api/v1/alerts")
        r.raise_for_status()
        return sorted(
            f"{a['labels']['alertname']}{{{a['labels'].get('device', '')}}}"
            for a in r.json()["data"]["alerts"]
            if a["state"] == "firing" and a["labels"]["alertname"] in QUIET_ALERTS
        )

    def drifted(self) -> list[str]:
        return sorted(r["metric"]["device"] for r in self.query("netheal_config_drift == 1"))

    def health(self) -> dict[str, Any]:
        r = self.http.get(f"{self.netheal}/healthz")
        r.raise_for_status()
        return dict(r.json())

    def tokens(self) -> float:
        r = self.http.get(f"{self.netheal}/metrics")
        r.raise_for_status()
        m = re.search(r"^netheal_rate_limit_tokens (\S+)$", r.text, re.M)
        return float(m.group(1)) if m else 0.0

    def resume(self) -> None:
        self.http.post(f"{self.netheal}/resume", headers=self.auth).raise_for_status()

    def undrain(self, device: str, interface: str) -> dict[str, Any]:
        r = self.http.post(
            f"{self.netheal}/undrain",
            json={"device": device, "interface": interface},
            headers=self.auth,
            timeout=150.0,
        )
        r.raise_for_status()
        return dict(r.json())

    def timing(self) -> Timing:
        cfg = yaml.safe_load(
            self.http.get(f"{self.prom}/api/v1/status/config").json()["data"]["yaml"]
        )
        glob = cfg.get("global", {})
        scrape = {"global": str(glob.get("scrape_interval", "1m"))}
        for job in cfg.get("scrape_configs", []):
            if job["job_name"] in ("telegraf", "netheal-drift", "netheal"):
                scrape[job["job_name"]] = str(job.get("scrape_interval", scrape["global"]))
        groups = self.http.get(f"{self.prom}/api/v1/rules").json()["data"]["groups"]
        netheal = next(g for g in groups if g["name"] == "netheal")
        fors = {
            r["name"]: f"{int(r.get('duration', 0))}s"
            for r in netheal["rules"]
            if r.get("type") == "alerting"
        }
        am = yaml.safe_load(self.http.get(f"{self.am}/api/v2/status").json()["config"]["original"])
        route = next(r for r in am["route"].get("routes", []) if r.get("receiver") == "netheal")
        return Timing(
            scrape_interval=scrape,
            rule_eval_interval=f"{int(netheal['interval'])}s",
            for_=fors,
            group_wait=str(route.get("group_wait", am["route"].get("group_wait", "30s"))),
            drift_check_interval=f"{os.environ.get('NETHEAL_DRIFT_INTERVAL', '10')}s",
            captured_at=datetime.now(UTC),
        )


def wait_until(
    what: str, check: Callable[[], bool], timeout_s: float, every_s: float = 2.0
) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if check():
                return True
        except httpx.HTTPError as exc:
            log(f"  {what}: {exc}")
        if time.monotonic() > deadline:
            return False
        time.sleep(every_s)


def audit_lines(offset: int) -> Iterator[AuditLine]:
    """Audit lines after byte `offset`."""
    if not AUDIT.exists():
        return
    with AUDIT.open("rb") as fh:
        fh.seek(offset)
        for raw in fh:
            try:
                yield AuditLine.model_validate_json(raw)
            except ValueError:
                continue


def matches(line: AuditLine, scenario: Scenario, device: str, interface: str) -> bool:
    if line.alertname != ALERTNAME[scenario] or line.runbook != RUNBOOK[scenario]:
        return False
    if scenario == "drift":
        return line.labels.get("device") == device
    # Either end of the flapped link may act: the far end comes from the drain's facts.
    here = (line.labels.get("device"), line.labels.get("interface"))
    facts = line.facts or {}
    there = (facts.get("peer_device"), facts.get("peer_interface"))
    return (device, interface) in (here, there)


def _s(a: datetime | None, b: datetime | None) -> float | None:
    return None if a is None or b is None else round((b - a).total_seconds(), 3)


def one_run(lab: Lab, scenario: Scenario, device: str, interface: str) -> RunResult:
    label = f"{scenario} {device} {interface}".strip()

    # 1. clean state
    def clean() -> bool:
        return not lab.drifted() and not lab.firing()

    if not wait_until("clean", clean, CLEAN_TIMEOUT_S, 5.0):
        log(f"  not clean after {CLEAN_TIMEOUT_S}s (drift {lab.drifted()}, firing {lab.firing()})")
        if lab.drifted():
            # Never bless a drifted router: that would make the rogue config the lkg.
            raise SystemExit("drift did not clear: fix it (netheal diff), then rerun")
    # 2. bless: lkg = the clean running config
    subprocess.run(["docker", "exec", "netheal", "netheal", "bless", device], check=True)
    # 3. a rate-limit token, so the guard does not refuse the run (3 actions per 15 min)
    if lab.tokens() < 1:
        log("  rate limit: waiting for a token (3 live actions per 900 s)")
        if not wait_until("token", lambda: lab.tokens() >= 1, TOKEN_TIMEOUT_S, 5.0):
            log("  no token after 16 min")
    # 4. chaos
    offset = AUDIT.stat().st_size if AUDIT.exists() else 0
    log(f"run {label}: chaos")
    cmd = ["bash", f"chaos/{scenario}.sh", device] + ([interface] if interface else [])
    out = subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True, text=True).stdout
    print("  " + out.strip(), flush=True)
    m = re.search(r"(demo/runs/\S+\.json)", out)
    if not m:
        raise SystemExit(f"chaos/{scenario}.sh printed no run file")
    run_file = ROOT / m.group(1)
    t0 = datetime.fromtimestamp(json.loads(run_file.read_text())["t0_ms"] / 1000, UTC)
    run_id = run_file.stem
    # 5. the audit line
    found: AuditLine | None = None
    deadline = t0.timestamp() + VERIFY_TIMEOUT_S
    while time.time() < deadline and found is None:
        for line in audit_lines(offset):
            if matches(line, scenario, device, interface) and line.decision in (
                "success",
                "failed",
            ):
                found = line
                break
        else:
            time.sleep(1.0)
    result: RunResult
    if found is None:
        result = RunResult(
            run_id=run_id, scenario=scenario, device=device, interface=interface,
            outcome="timeout", acted_on="", t0=t0,
            reason=f"no {RUNBOOK[scenario]} audit line within {VERIFY_TIMEOUT_S}s",
        )  # fmt: skip
    else:
        ok = found.decision == "success" and found.verify == "ok" and found.verified_at
        result = RunResult(
            run_id=run_id,
            scenario=scenario,
            device=device,
            interface=interface,
            outcome="verified" if ok else "failed",
            acted_on="/".join(
                p for p in (found.labels.get("device"), found.labels.get("interface")) if p
            ),
            t0=t0,
            alert_starts_at=found.alert_starts_at,
            received_at=found.received_at,
            action_done_at=found.action_done_at,
            verified_at=found.verified_at,
            detect_s=_s(t0, found.alert_starts_at),
            notify_s=_s(found.alert_starts_at, found.received_at),
            act_s=_s(found.received_at, found.action_done_at),
            verify_s=_s(found.action_done_at, found.verified_at),
            total_s=_s(t0, found.verified_at) if ok else None,
            reason=found.reason[:200],
        )
    log(f"  {result.outcome}: total {result.total_s} s ({result.reason[:100]})")
    # 6. undo. Resume first if the circuit opened: an open circuit refuses undrain too.
    if lab.health().get("circuit_open"):
        log("  circuit open: netheal resume")
        lab.resume()
    if scenario == "flap":
        rec = lab.undrain(device, interface)
        log(f"  undrain: {rec['decision']} ({rec['reason'][:90]})")
    time.sleep(SETTLE_S)
    return result


# --- report ---------------------------------------------------------------------------


def p95(xs: list[float]) -> float:
    if len(xs) == 1:
        return xs[0]
    return statistics.quantiles(xs, n=20, method="inclusive")[18]


def summarize(rows: list[RunResult]) -> dict[Scenario, dict[str, Any]]:
    out: dict[Scenario, dict[str, Any]] = {}
    for scn in SCENARIOS:
        runs = [r for r in rows if r.scenario == scn]
        if not runs:
            continue
        ok = [r for r in runs if r.outcome == "verified"]
        stats: dict[str, tuple[float, float] | None] = {}
        for stage in (*STAGES, "total"):
            xs = [getattr(r, f"{stage}_s") for r in ok]
            xs = [x for x in xs if x is not None]
            stats[stage] = (statistics.median(xs), p95(xs)) if xs else None
        out[scn] = {"runs": len(runs), "verified": len(ok), "stats": stats}
    return out


def write_csv(rows: list[RunResult]) -> None:
    fields = list(RunResult.model_fields)
    with RESULTS_CSV.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        for r in rows:
            d = r.model_dump(mode="json")
            w.writerow({k: "" if d[k] is None else d[k] for k in fields})


def read_csv() -> list[RunResult]:
    # An empty cell is None for the optional fields (times, stages), "" for the others.
    nullable = {k for k, f in RunResult.model_fields.items() if f.default is None}
    with RESULTS_CSV.open(encoding="utf-8") as fh:
        return [
            RunResult.model_validate(
                {k: (None if v == "" and k in nullable else v) for k, v in row.items()}
            )
            for row in csv.DictReader(fh)
        ]


SCENARIO_TITLE: dict[Scenario, str] = {
    "drift": "drift -> rollback (ConfigDrift)",
    "flap": "flap -> drain (LinkFlapping)",
}


def write_markdown(rows: list[RunResult], timing: Timing) -> None:
    summary = summarize(rows)
    total_ok = sum(s["verified"] for s in summary.values())
    total = sum(s["runs"] for s in summary.values())
    first, last = min(r.t0 for r in rows), max(r.t0 for r in rows)
    lines = [
        "# Results",
        "",
        "Written by `make demo` (`demo/run.py`) from `demo/results.csv`; rebuild without a lab",
        "with `make demo SAMPLE=1`. Lab: netpulse (3 x SR Linux), netheal with dry run off and",
        "every guardrail on.",
        "",
        f"**{total_ok} of {total} runs verified.** Runs from {first:%Y-%m-%d %H:%M} to"
        f" {last:%H:%M} UTC.",
        "",
        "![Time to repair, median seconds per stage](img/ttr.png)",
        "",
        "Seconds; median and p95 over the verified runs (p95: linear interpolation, so with"
        " 5 runs it sits near the slowest).",
        "",
        "| Scenario | Verified | Detect | Notify | Act | Verify | **Total** |",
        "|---|---|---|---|---|---|---|",
    ]
    for scn, s in summary.items():
        cells = []
        for stage in (*STAGES, "total"):
            v = s["stats"][stage]
            cell = "-" if v is None else f"{v[0]:.1f} / {v[1]:.1f}"
            cells.append(f"**{cell}**" if stage == "total" else cell)
        lines.append(
            f"| {SCENARIO_TITLE[scn]} | {s['verified']}/{s['runs']} | {' | '.join(cells)} |"
        )
    lines += [
        "",
        "Each cell: median / p95.",
        "",
        "| Stage | From | To | What it contains |",
        "|---|---|---|---|",
        "| Detect | t0 (chaos script, just before the change) | alert `startsAt` |"
        " scrape interval, rule evaluation and the rule's `for` (+ the drift check loop for"
        " drift; for flap, enough flaps to pass the threshold) |",
        "| Notify | alert `startsAt` | netheal received the webhook | Alertmanager"
        " `group_wait` and webhook delivery (`startsAt` is when the alert fired, after `for`) |",
        "| Act | received | action done | pre-check (incl. blast radius / lkg read), validate,"
        " set; for drain also the wait for the guard lock while the other end's alert runs |",
        "| Verify | action done | verified | rollback: running == lkg; drain: peer best path"
        " off the link and out-rate drop, session up |",
        "| Total | t0 | verified | |",
        "",
        "Both actions verify inside the action (polled every 2 s) and set `action_done_at`"
        " when the verify loop ends, so the verify time is part of **Act** and Verify is ~0."
        " Drain's Act is long because verify waits for the flapping link's BGP session to"
        " come back and the peer's best path to move.",
        "",
        "## Timing settings in force",
        "",
        "| Setting | drift | flap |",
        "|---|---|---|",
        f"| Scrape interval | {timing.scrape_interval.get('netheal-drift', '-')} (netheal-drift)"
        f" | {timing.scrape_interval.get('telegraf', timing.scrape_interval['global'])}"
        " (telegraf, gNMI) |",
        f"| Drift check loop | {timing.drift_check_interval} | - |",
        f"| Rule evaluation interval | {timing.rule_eval_interval} (group netheal)"
        f" | {timing.rule_eval_interval} (group netheal) |",
        f"| `for` | {timing.for_.get('ConfigDrift', '-')} (ConfigDrift)"
        f" | {timing.for_.get('LinkFlapping', '-')} (LinkFlapping) |",
        f"| Alertmanager `group_wait` | {timing.group_wait} (netheal route)"
        f" | {timing.group_wait} (netheal route) |",
        "",
        f"Read from Prometheus and Alertmanager at {timing.captured_at:%Y-%m-%d %H:%M} UTC.",
        "",
        "## Runs",
        "",
        "| Run | Outcome | Acted on | Detect | Notify | Act | Verify | Total |",
        "|---|---|---|---|---|---|---|---|",
    ]

    def f(x: float | None) -> str:
        return "-" if x is None else f"{x:.1f}"

    for r in rows:
        lines.append(
            f"| `{r.run_id}` | {r.outcome} | {r.acted_on or '-'} | {f(r.detect_s)} |"
            f" {f(r.notify_s)} | {f(r.act_s)} | {f(r.verify_s)} | {f(r.total_s)} |"
        )
    failed = [r for r in rows if r.outcome != "verified"]
    if failed:
        lines += ["", "Not verified:", ""]
        lines += [f"- `{r.run_id}`: {r.outcome}, {r.reason}" for r in failed]
    RESULTS_MD.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


# Reference palette (dataviz skill), categorical slots 1-4: adjacent pairs pass CVD checks.
STAGE_COLORS = {"detect": "#257de0", "notify": "#f47230", "act": "#00b894", "verify": "#f2a600"}
TEXT, TEXT_2, GRID = "#191919", "#666666", "#e5e5e5"


def write_png(rows: list[RunResult]) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    summary = summarize(rows)
    scns = [s for s in SCENARIOS if s in summary][::-1]  # first scenario on top
    plt.rcParams.update({"font.size": 15})
    fig, ax = plt.subplots(figsize=(16, 7), dpi=100)
    widest = 0.0
    for y, scn in enumerate(scns):
        left = 0.0
        for stage in STAGES:
            v = summary[scn]["stats"][stage]
            width = v[0] if v else 0.0
            ax.barh(
                y, width, left=left, height=0.5, color=STAGE_COLORS[stage],
                edgecolor="white", linewidth=2, label=stage if y == 0 else None,
            )  # fmt: skip
            if width >= 2.5:
                ax.text(
                    left + width / 2, y, f"{width:.1f}", ha="center", va="center",
                    fontsize=14, color="white" if stage == "detect" else TEXT,
                )  # fmt: skip
            left += width
        widest = max(widest, left)
        s = summary[scn]
        total = s["stats"]["total"]
        ax.text(
            left + 0.6, y + 0.07, f"{total[0]:.1f} s" if total else "-", ha="left",
            va="center", fontsize=18, fontweight="bold", color=TEXT,
        )  # fmt: skip
        ax.text(
            left + 0.6, y - 0.15, f"median total, {s['verified']}/{s['runs']} verified",
            ha="left", va="center", fontsize=12, color=TEXT_2,
        )  # fmt: skip
    ax.set_yticks(range(len(scns)), [SCENARIO_TITLE[s] for s in scns], fontsize=16, color=TEXT)
    ax.set_xlim(0, widest * 1.3 + 1)
    ax.set_xlabel("seconds from fault (t0) to verified repair, median per stage", color=TEXT_2)
    ax.tick_params(axis="x", colors=TEXT_2, labelsize=13)
    ax.tick_params(axis="y", length=0)
    ax.grid(axis="x", color=GRID, linewidth=1)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.set_title(
        "netheal time to repair: median seconds per stage", loc="left", fontsize=19,
        color=TEXT, pad=40,
    )  # fmt: skip
    ax.legend(
        loc="lower left", bbox_to_anchor=(0, 1.0), ncol=4, frameon=False, fontsize=14,
        handlelength=1.2, borderaxespad=0.3,
    )  # fmt: skip
    fig.tight_layout()
    TTR_PNG.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(TTR_PNG, facecolor="white")
    plt.close(fig)


def report(rows: list[RunResult], timing: Timing) -> None:
    write_markdown(rows, timing)
    write_png(rows)
    s = summarize(rows)
    log(
        f"wrote {RESULTS_MD.relative_to(ROOT)}, {TTR_PNG.relative_to(ROOT)}: "
        + ", ".join(f"{k} {v['verified']}/{v['runs']}" for k, v in s.items())
    )


# --- main -------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m demo.run", description=__doc__.split("\n")[0])
    p.add_argument("--scenario", choices=["drift", "flap", "all"], default="all")
    p.add_argument("--runs", type=int, default=5)
    p.add_argument("--sample", action="store_true", help="rebuild the report from results.csv")
    args = p.parse_args(argv)

    if args.sample:
        timing = Timing.model_validate_json(TIMING_JSON.read_text(encoding="utf-8"))
        report(read_csv(), timing)
        return 0

    lab = Lab()
    timing = lab.timing()
    TIMING_JSON.write_text(timing.model_dump_json(indent=2) + "\n", encoding="utf-8")
    scns: list[Scenario] = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    rows: list[RunResult] = []
    for scn in scns:
        for i in range(args.runs):
            device, interface = TARGETS[scn][i % len(TARGETS[scn])]
            rows.append(one_run(lab, scn, device, interface))
            write_csv(rows)  # keep what we have if a later run aborts
    report(rows, timing)
    ok = sum(r.outcome == "verified" for r in rows)
    log(f"{ok}/{len(rows)} runs verified")
    return 0 if ok >= len(rows) - len(rows) // 10 else 1


if __name__ == "__main__":
    sys.exit(main())
