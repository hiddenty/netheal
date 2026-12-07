# netheal

[![CI](../../actions/workflows/ci.yml/badge.svg)](../../actions/workflows/ci.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)

Alert-driven, guarded self-healing for the [netpulse](https://github.com/hiddenty/netpulse)
SR Linux lab: Alertmanager fires, netheal checks, acts, verifies, and audits every step.
Config drift is rolled back to the last known good config in git, and a flapping link is
drained from BGP. Every action passes guardrails first, and an action without a passing
verify is not counted as done.

![Time to repair, median seconds per stage](docs/img/ttr.png)

## Overview

- **Detect:** a drift exporter compares each router's running config with its last known
  good (`lkg/<device>` tag in the netdrift git repo) and feeds Prometheus. netheal adds two
  rules to netpulse's Prometheus, `ConfigDrift` and `LinkFlapping`, and takes netpulse's own
  `BGPSessionDown`.
- **Decide:** Alertmanager posts to netheal's webhook. `runbooks.yml` maps the alertname to an
  action and the alert labels to its target. Nothing is hard-coded per device.
- **Guard:** dry run, cooldowns, a 3-per-15-minutes rate limit, a circuit breaker, pause, and a
  same-link check, all enforced in [`netheal/guard.py`](netheal/guard.py) before any device is
  touched ([docs/guardrails.md](docs/guardrails.md)).
- **Act and verify:** each action has a pre-check, one JSON-RPC `validate` + `set`, and a
  verify loop. Rollback verifies running == lkg. Drain verifies that the far end's best path
  left the link and the traffic moved ([docs/runbooks.md](docs/runbooks.md)).
- **Audit:** one JSON line per decision in `audit/actions.jsonl`, dry runs, refusals and
  ignored alerts included ([sample](docs/audit-sample.jsonl)).
- **Measure:** `make demo` injects faults and times every stage from fault to verified repair
  ([docs/results.md](docs/results.md)).

## Architecture

```mermaid
flowchart LR
  subgraph lab["netpulse lab (Containerlab)"]
    direction TB
    srl["srl1 · srl2 · srl3<br/>SR Linux, eBGP triangle"]
    tg["Telegraf<br/>gNMI"]
    prom["Prometheus<br/>+ netheal rules"]
    am["Alertmanager<br/>+ netheal route"]
    graf["Grafana<br/>netheal dashboard"]
  end
  git[("netdrift git<br/>backups/&lt;device&gt;.json<br/>tag lkg/&lt;device&gt;")]
  drift["netheal-drift<br/>drift exporter :9701"]
  nh["netheal<br/>receiver :9700<br/>router → guard → action"]
  audit[("audit/actions.jsonl")]

  srl -- "gNMI" --> tg -- "scrape" --> prom
  srl -- "JSON-RPC get (running)" --> drift
  git -- "lkg config" --> drift
  drift -- "scrape 5 s<br/>netheal_config_drift" --> prom
  prom -- "ConfigDrift, LinkFlapping,<br/>BGPSessionDown" --> am
  am -- "webhook + bearer token" --> nh
  git -- "lkg config" --> nh
  nh -- "JSON-RPC validate / set" --> srl
  nh --> audit
  nh -- "netheal_* metrics" --> prom
  prom --> graf
```

| Component | Address | Config |
|---|---|---|
| netheal receiver | `http://netheal:9700` on `netpulse-mgmt` (10.80.80.70), `127.0.0.1:9700` on the host | [docker-compose.yml](docker-compose.yml), [runbooks.yml](runbooks.yml) |
| netheal-drift exporter | `http://netheal-drift:9701` (10.80.80.71), `127.0.0.1:9701` on the host | [docker-compose.yml](docker-compose.yml) |
| Rules, scrape jobs | merged into netpulse's Prometheus by `make attach` | [prometheus/](prometheus/) |
| Alertmanager route | merged into netpulse's Alertmanager by `make attach` | [alertmanager/netheal-route.yml](alertmanager/netheal-route.yml) |
| Grafana dashboard | `netheal / Self-healing` in netpulse's Grafana | [grafana/dashboards/netheal.json](grafana/dashboards/netheal.json) |
| Routers | `inventory.yml` (mirrors the netpulse topology) | [inventory.yml](inventory.yml) |

netheal never edits netpulse by hand: `make attach` adds its blocks to netpulse's config,
validates them with `promtool` and `amtool`, and reloads. `make detach` restores the files.

## Quick start

**1. Prerequisites:** the [netpulse](https://github.com/hiddenty/netpulse) lab running
(`make up` there), Docker, make and git, on the same Linux/WSL2 host. netdrift is a git repo
next to this one (`../netdrift`, or set `NETDRIFT_REPO`):

```bash
git init ../netdrift          # skip if you already have netdrift
```

**2. Configure:**

```bash
git clone <this repo> netheal && cd netheal
cp .env.example .env
```

| Variable | What to set |
|---|---|
| `SRL_USER`, `SRL_PASS` | the SR Linux login netpulse uses (lab: the factory admin) |
| `NETHEAL_TOKEN` | a long random string; Alertmanager sends it as a bearer token |
| `NETHEAL_DRY_RUN` | leave `true` for the first run |

**3. Deploy and attach:**

```bash
make up        # build and start netheal + netheal-drift on the netpulse network
make seed      # first time: bless each router's running config as lkg/<device>
make attach    # rules, scrape jobs, route and dashboard into netpulse; validate, reload
```

**4. Try it in dry run:**

```bash
make chaos SCN=drift DEVICE=srl2        # rogue description + blackhole route on srl2
tail -1 audit/actions.jsonl              # ~30 s later: decision "dry_run" with the plan
make replay P=link_flapping_firing       # post a recorded alert without a fault
```

**5. Go live:** set `NETHEAL_DRY_RUN=false` in `.env`, then `make up`. Rollback and drain now
act. notify stays a dry run (`dry_run: true` in `runbooks.yml`).

```bash
make chaos SCN=drift DEVICE=srl3                       # rolled back, verify ok
make lab-traffic                                        # traffic for the drain verify
make chaos SCN=flap DEVICE=srl1 IFACE=ethernet-1/1      # drained, verify ok
make undrain DEVICE=srl1 IFACE=ethernet-1/1             # back to normal
make pause / make resume                                # stop everything / reopen
make demo                                               # 10 timed runs -> docs/results.md
```

`make help` lists every target. `make check` runs ruff and pytest; CI also replays every
recorded payload through a running receiver and rebuilds the demo report.

## How a repair works

1. A fault: `chaos/drift.sh` writes t0 to `demo/runs/` and changes srl3's config.
2. Within 10 s the drift exporter sees running != `lkg/srl3`. Prometheus scrapes it, and
   `ConfigDrift` fires after its 15 s `for`.
3. Alertmanager posts to `netheal:9700/alerts`. netheal checks the token, deduplicates by
   fingerprint, and maps `ConfigDrift` to `rollback` with target `device=srl3`.
4. The guard checks pause, circuit, same link, rate limit, cooldown and live-capable, then
   spends a token and starts the cooldown.
5. Rollback pre-checks (lkg exists, running differs, `validate` passes), sets `replace /` with
   the lkg config, and polls until running == lkg.
6. One audit line records the decision, plan, timings and facts (no config text):

```json
{"alertname": "ConfigDrift", "runbook": "rollback", "device": "srl3", "dry_run": false,
 "decision": "success", "reason": "replaced running config with lkg/srl3 (49073adf); verified",
 "verify": "ok", "timings_ms": {"pre_check_ms": 1125, "act_ms": 733, "verify_ms": 105,
 "total_ms": 1962, "received_to_verified_ms": 2012}, "facts": {"changed_count": 3, "...": "..."}}
```

## Runbooks

| Alert | Action | Target labels | Mode | Verify | Undo |
|---|---|---|---|---|---|
| `ConfigDrift` | rollback to `lkg/<device>` | `device` | live | running == lkg | `make bless` to keep a change |
| `LinkFlapping` | drain the link from BGP (prepend + local-pref) | `device`, `interface`, `peer` | live | far end's best path off the link, traffic moved | `netheal undrain` |
| `BGPSessionDown` | notify (audit only) | `device`, `peer` | dry run | audit line written | none |

Pre-checks, blast radius and every audited fact: [docs/runbooks.md](docs/runbooks.md).

## Guardrails

| Guardrail | Value |
|---|---|
| Dry run | `NETHEAL_DRY_RUN=true` by default; global **or** per runbook, so a runbook can only be safer |
| Cooldown | per runbook and target: rollback 600 s, drain 900 s, notify 300 s |
| Rate limit | 3 live actions per 15 minutes; the 4th opens the circuit |
| Circuit breaker | also opens after 2 failed live actions in a row; `make resume` closes it; alert `NethealCircuitOpen` goes to netpulse's normal receiver |
| Pause | `make pause` or `touch PAUSE` |
| Same link | the far end of a link already acted on is the same incident (`ignored`) |
| Blast radius | a drain is refused if either router would be left without another established BGP session |

Kept in SQLite (`state/guard.sqlite3`) across restarts. Each guardrail is covered by tests in
[tests/test_guard.py](tests/test_guard.py). Full table: [docs/guardrails.md](docs/guardrails.md).

## Results

`make demo`: 5 drift and 5 flap runs on the lab, dry run off, every guardrail on.
**10 of 10 verified.** Median / p95 seconds, from [docs/results.md](docs/results.md):

| Scenario | Detect | Notify | Act | Total |
|---|---|---|---|---|
| drift → rollback | 24.7 / 28.5 | 0.5 / 0.5 | 1.7 / 2.3 | **26.7 / 31.3** |
| flap → drain | 41.5 / 42.4 | 0.5 / 0.5 | 32.5 / 43.6 | **73.6 / 86.3** |

Detection is most of the time: scrape interval, rule evaluation and `for`. The drain's Act
includes its verify, which waits for the flapping session to come back and the far end's best
path to move. `make demo SAMPLE=1` rebuilds the report and chart from the committed CSV
without a lab; CI checks that it still matches.

## Design decisions

| Decision | Why | Passed over |
|---|---|---|
| Alertmanager webhook as the trigger | netpulse already routes, groups and deduplicates alerts; netheal adds one route | polling Prometheus from netheal |
| Last known good in git (netdrift tags) | every lkg is a reviewable commit; rollback reads the tagged commit, never the working tree | device rescue configs / checkpoints only |
| SR Linux JSON-RPC `validate` then `set` | one transaction, validated before commit, same API for get, diff and change | gNMI Set (the lab's gNMI is TLS-only: client certificates for one more client); CLI scraping |
| Drain by chained BGP policies | AS-path prepend + local-pref before the lab's own policies, so its prefix filters still apply; undrain restores the saved policy list | shutting the interface (takes the session down) |
| Guard in one module, checked in a fixed order | every action, including operator undrain, goes through the same code and writes one audit line | per-action checks |
| SQLite for guard state | survives restarts with no extra service | Redis; in-memory only |
| Verify inside the action | an action without a passing verify is `failed`, and counts toward the circuit | fire-and-forget |

## Lab shortcuts vs production

| In this lab | In production | Why |
|---|---|---|
| SR Linux factory admin over JSON-RPC on HTTP | a dedicated netheal user limited to the paths its runbooks touch, over HTTPS | least privilege; credentials in clear text on the wire |
| credentials and token in `.env` | a secrets manager, mounted as files | env vars leak through `docker inspect` and process listings |
| one receiver, guard state in a local SQLite file | an HA pair with shared state (or a leader lock) | one instance is a single point of failure, and two would not share cooldowns |
| live actions within minutes of an alert | change windows, a human approval step for the first runs of a runbook, ticket per action | a wrong fix at scale is worse than a slow one |
| blast radius from three routers | blast radius from the whole topology and traffic matrix | a drain that is safe in a triangle may not be in a fabric |

## Troubleshooting

| Symptom | Fix |
|---|---|
| Every action is `refused` with `circuit_open` | `make resume` after you know why: the audit lines before it show the failed verifies or the burst |
| Every action is `refused` with `paused: PAUSE file` | `rm PAUSE` in the repo root |
| `no tag lkg/<device>` | `make seed` (first time) or `make bless DEVICE=<device>` |
| All lab links down after a containerlab node restart | the veths are gone: recreate each with `containerlab tools veth create -a clab-netpulse-srl1:e1-1 -b clab-netpulse-srl2:e1-1` |
| `make attach` fails with `set: pipefail: invalid option` | a script was saved with Windows line endings (an editor on Windows): `sed -i 's/$//' scripts/*.sh chaos/*.sh` |
| A drain stays after a test | `make undrain DEVICE=<device> IFACE=<interface>` |

## Roadmap

- notify with device steps: collect BGP neighbour state and the last flaps into the audit line
  before a human looks.
- Runbooks for interface errors (shut / no-shut with a counter check) and BGP session reset.
- A change-window and approval mode: plan in dry run, act after a human `approve`.

## Licence

[MIT](LICENSE)
