# Results

Written by `make demo` (`demo/run.py`) from `demo/results.csv`; rebuild without a lab
with `make demo SAMPLE=1`. Lab: netpulse (3 x SR Linux), netheal with dry run off and
every guardrail on.

**10 of 10 runs verified.** Runs from 2026-12-07 14:47 to 15:34 UTC.

![Time to repair, median seconds per stage](img/ttr.png)

Seconds; median and p95 over the verified runs (p95: linear interpolation, so with 5 runs it sits near the slowest).

| Scenario | Verified | Detect | Notify | Act | Verify | **Total** |
|---|---|---|---|---|---|---|
| drift -> rollback (ConfigDrift) | 5/5 | 24.7 / 28.5 | 0.5 / 0.5 | 1.7 / 2.3 | 0.0 / 0.0 | **26.7 / 31.3** |
| flap -> drain (LinkFlapping) | 5/5 | 41.5 / 42.4 | 0.5 / 0.5 | 32.5 / 43.6 | 0.0 / 0.0 | **73.6 / 86.3** |

Each cell: median / p95.

| Stage | From | To | What it contains |
|---|---|---|---|
| Detect | t0 (chaos script, just before the change) | alert `startsAt` | scrape interval, rule evaluation and the rule's `for` (+ the drift check loop for drift; for flap, enough flaps to pass the threshold) |
| Notify | alert `startsAt` | netheal received the webhook | Alertmanager `group_wait` and webhook delivery (`startsAt` is when the alert fired, after `for`) |
| Act | received | action done | pre-check (incl. blast radius / lkg read), validate, set; for drain also the wait for the guard lock while the other end's alert runs |
| Verify | action done | verified | rollback: running == lkg; drain: peer best path off the link and out-rate drop, session up |
| Total | t0 | verified | |

Both actions verify inside the action (polled every 2 s) and set `action_done_at` when the verify loop ends, so the verify time is part of **Act** and Verify is ~0. Drain's Act is long because verify waits for the flapping link's BGP session to come back and the peer's best path to move.

## Timing settings in force

| Setting | drift | flap |
|---|---|---|
| Scrape interval | 5s (netheal-drift) | 15s (telegraf, gNMI) |
| Drift check loop | 10s | - |
| Rule evaluation interval | 5s (group netheal) | 5s (group netheal) |
| `for` | 15s (ConfigDrift) | 0s (LinkFlapping) |
| Alertmanager `group_wait` | 0s (netheal route) | 0s (netheal route) |

Read from Prometheus and Alertmanager at 2026-12-07 14:47 UTC.

## Runs

| Run | Outcome | Acted on | Detect | Notify | Act | Verify | Total |
|---|---|---|---|---|---|---|---|
| `drift-srl1-1796654850879` | verified | srl1 | 18.8 | 0.5 | 1.7 | 0.0 | 20.9 |
| `drift-srl2-1796654905063` | verified | srl2 | 24.6 | 0.4 | 1.4 | 0.0 | 26.5 |
| `drift-srl3-1796654964926` | verified | srl3 | 24.7 | 0.5 | 1.6 | 0.0 | 26.7 |
| `drift-srl1-1796655772203` | verified | srl1 | 27.4 | 0.5 | 1.8 | 0.0 | 29.7 |
| `drift-srl2-1796655835887` | verified | srl2 | 28.8 | 0.4 | 2.4 | 0.0 | 31.7 |
| `flap-srl1-1796655903138` | verified | srl1/ethernet-1/1 | 41.5 | 0.5 | 31.6 | 0.0 | 73.6 |
| `flap-srl2-1796656704659` | verified | srl2/ethernet-1/2 | 35.0 | 0.5 | 7.5 | 0.0 | 42.9 |
| `flap-srl3-1796656877360` | verified | srl3/ethernet-1/2 | 42.3 | 0.5 | 43.7 | 0.0 | 86.4 |
| `flap-srl1-1796657045093` | verified | srl1/ethernet-1/1 | 39.5 | 0.5 | 32.5 | 0.0 | 72.5 |
| `flap-srl2-1796657642195` | verified | srl3/ethernet-1/1 | 42.4 | 0.5 | 43.3 | 0.0 | 86.2 |
