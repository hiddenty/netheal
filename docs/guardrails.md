# Guardrails

Every action (rollback, drain, notify, operator undrain) goes through `netheal/guard.py`
before it can touch a device, and every decision writes one line to
`audit/actions.jsonl`, refusals included. Values below are the ones in `runbooks.yml`,
`.env.example` and `docker-compose.yml` today.

| Guardrail | Value | Set in | Applies to | When it says no (audit `reason`) | Undo / reset | Test (`tests/`) |
|---|---|---|---|---|---|---|
| Dry run | global `NETHEAL_DRY_RUN=true` (default; `false` in the lab `.env`); per runbook `dry_run`: ConfigDrift `false`, LinkFlapping `false`, BGPSessionDown `true` | `.env`, `runbooks.yml` | every action | not a refusal: the action runs as a plan only, `decision: dry_run`. Effective dry run = global **or** runbook, so a runbook can make itself safer, never less safe | set both to `false` and restart (`make up`) | `test_guard.py::test_global_dry_run_wins_over_live_runbook`, `test_runbook_dry_run_overrides_live_global`, `test_live_needs_both_off` |
| Live-capable | an action without device steps (`notify`) cannot run live | `netheal/actions/*` (`live = True`) | live runs | `live run not implemented for notify` | - | `test_guard.py::test_live_run_of_action_without_device_steps_is_refused` |
| Cooldown | per (runbook, target), default **600 s**: ConfigDrift 600 s (target `device`), LinkFlapping 900 s (target `device/interface`, so a second link still reaches the blast-radius check), BGPSessionDown 300 s | `runbooks.yml` `cooldown_s` | alert-driven actions, dry runs too (they rehearse it) | `cooldown: 412s left` | expires; a pre-check `refused` / `ignored` (noop) starts none | `test_guard.py::test_cooldown_*`, `test_release_clears_cooldown_and_returns_token` |
| Same link, other end | both ends of a flapping link alert; link = the `peer` label's /31 (`10.1.12.0/31` from either end) | `netheal/guard.py` | link alerts (LinkFlapping) | `decision: ignored`, `same link already acted on from srl1/ethernet-1/1 12s ago`, for the runbook's cooldown (900 s). Checked **before** the rate limit, so the far end's alert can never spend or miss a token and open the circuit | a successful `netheal undrain` ends the incident and clears the acting end's cooldown | `test_guard.py::test_far_end_of_a_link_is_ignored_not_rate_limited`, `test_clear_link_ends_incident_and_cooldown`; `test_drain.py::test_far_end_cannot_trip_the_rate_limit`, `test_undrain_ends_the_incident_so_a_new_flap_drains_again` |
| Rate limit (token bucket) | **3 live actions per 900 s**, global across runbooks and devices; a spent token returns 900 s after it was spent | `runbooks.yml` `guard.rate_limit_actions`, `guard.rate_limit_per_s` | alert-driven live actions (dry runs and operator undrain spend none; a noop/refused pre-check gives its token back) | the 4th attempt **opens the circuit**: `circuit_open: rate limit: 4th action inside 900s`. Checked before the cooldown, so an alert storm trips it even on a target in cooldown | `netheal resume` refills the bucket | `test_guard.py::test_fourth_live_action_in_15_min_opens_the_circuit`, `test_spent_token_returns_after_900s`, `test_acceptance_three_rollbacks_then_circuit_open` |
| Circuit breaker | opens on the rate limit (above) or after **2 failed live actions in a row** (verify failed, or the act / a read failed, or the action crashed); a success resets the streak | `runbooks.yml` `guard.circuit_max_failed` | while open: **every** action, dry runs and operator undrain included | `circuit_open: 2 failed actions in a row` (or the rate-limit reason) | `netheal resume` (`make resume`, `POST /resume`): closes it, clears the streak, refills the bucket | `test_guard.py::test_two_failed_in_a_row_open_the_circuit`, `test_success_resets_the_failure_streak`, `test_open_circuit_refuses_everything_until_resume`, `test_two_failed_verifies_open_the_circuit_through_the_receiver` |
| Pause | `POST /pause` (`netheal pause`, `make pause`) or a file named `PAUSE` in the repo root | API, filesystem | every action | `paused` / `paused: PAUSE file` | `netheal resume` lifts the API pause; the file pauses until it is deleted | `test_guard.py::test_api_pause_refuses_and_resume_lifts_it`, `test_pause_file_refuses_until_removed`, `test_pause_file_through_the_receiver` |
| Persistence | cooldowns, spent tokens, failure streak, circuit state and API pause in SQLite `state/guard.sqlite3` (`NETHEAL_STATE_PATH`), git-ignored | `docker-compose.yml` | all of the above | - | `make resume`; deleting the file resets everything | `test_guard.py::test_restart_keeps_cooldowns_bucket_circuit_and_pause` |
| Alert | `NethealCircuitOpen`: `netheal_circuit_open == 1`, `for: 0s`, `severity: critical`, `device: netheal` | `prometheus/netheal.rules.yml` | - | routed to netpulse's normal receiver (`alert-receiver`), **not** to netheal (`alertmanager/netheal-route.yml` does not match it; `make attach` checks with `amtool config routes test`) | resolves on `netheal resume` | `test_guard.py::test_circuit_open_rule`, `test_circuit_open_is_not_routed_to_netheal` |

Order of checks (the first "no" is the reason): pause, circuit, same link, rate limit,
cooldown, live-capable. On allow the cooldown starts and a live run spends a token, before the
action runs, so a crashed action still counts.

Per-action checks (pre-check, blast radius, verify) are in [runbooks.md](runbooks.md).

## Metrics (receiver, `netheal:9700/metrics`, scrape job `netheal`)

| Metric | Meaning |
|---|---|
| `netheal_circuit_open` | 1 while the circuit is open |
| `netheal_paused` | 1 while paused (API or PAUSE file) |
| `netheal_rate_limit_tokens` | live actions left before the circuit opens |
| `netheal_actions_total{runbook,device,outcome}` | decisions per runbook, device and outcome |
| `netheal_alerts_received_total{alertname}` | alerts received from Alertmanager |

## Operator commands

```
make pause            # or: touch PAUSE
make resume           # netheal resume: lift pause, close circuit, refill bucket
curl -s 127.0.0.1:9700/healthz   # {"paused": ..., "circuit_open": ..., "dry_run": ...}
```
