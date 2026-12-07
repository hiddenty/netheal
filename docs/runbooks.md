# Runbooks

`runbooks.yml` maps an alertname to an action. Every action goes through the guard
(`netheal/guard.py`, in this order: pause, circuit breaker, same link, rate limit, cooldown,
live-capable; then dry run; see [guardrails.md](guardrails.md)) and writes one line to
`audit/actions.jsonl`, refusals and ignored alerts included. A live run needs
`dry_run: false` in the runbook **and** `NETHEAL_DRY_RUN=false` in `.env`; either one being
true forces a dry run. Targets come from alert labels only; a missing required label is
`refused` before anything else.

| Alert | Runbook | Labels used | Mode | Cooldown | Rate-limit token | Undo |
|---|---|---|---|---|---|---|
| `ConfigDrift` (netheal) | rollback | `device` | live | 600 s per device | 1 per live run | `make bless` to keep a change |
| `LinkFlapping` (netheal) | drain | `device`, `interface`, `peer` | live | 900 s per device/interface | 1 per live run | `netheal undrain` |
| `BGPSessionDown` (netpulse) | notify | `device`, `peer` | dry run only | 300 s per device/peer | none | none |
| operator | undrain | CLI arguments `DEVICE IFACE` | live | none | none | drain again |

Global guardrails (all runbooks together, `runbooks.yml` `guard:`): 3 live actions per
900 s, the 4th opens the circuit; 2 failed live actions in a row open the circuit; while open,
or while paused, every action is refused until `netheal resume`. State (cooldowns, tokens,
circuit, pause) is kept in SQLite (`state/guard.sqlite3`) across restarts.

## rollback (ConfigDrift) - live

| Step | What |
|---|---|
| Trigger | `ConfigDrift`: `netheal_config_drift == 1` for 15 s (rule evaluated every 5 s; the drift exporter compares every 10 s, scraped every 5 s). |
| Labels used | `device` (required). `source`, `job`, `instance`, `severity` are not read. |
| Pre-check | Read `backups/<device>.json` at tag `lkg/<device>` from netdrift. Diff running vs lkg: no difference -> `ignored`, device untouched. JSON-RPC `validate` of `replace /` with the lkg config (commits nothing). Any failure -> `failed`, device untouched. |
| Action | JSON-RPC `set`: `replace /` with the lkg config, one transaction. |
| Verify | Diff running vs lkg every 2 s, up to 30 s, until empty. Empty -> `success`, `verify: ok`; else `failed`, `verify: failed`, remaining paths in the audit line. |
| Undo | Not automatic. Before the next change: `netheal get <device>` for the current config; to keep a change instead, `make bless DEVICE=<device>` (only once the device is known good). |
| Guardrails | `dry_run: false` (live once `NETHEAL_DRY_RUN=false`). Cooldown 600 s per device, starts before the action, so a failed run counts; a pre-check that finds nothing to do (`ignored`) or `refused` starts none. Spends 1 rate-limit token; a failed verify counts toward the circuit's 2-in-a-row. Refuses while any drain is active (see below). |

Audit line fields set by rollback: `decision`, `verify`, `facts.lkg_tag`, `facts.lkg_commit`,
`facts.changed_count`, `facts.changed_paths` (first 50), `facts.verify_polls`,
`facts.remaining_paths` (on verify failure), `timings_ms.pre_check_ms`, `act_ms`, `verify_ms`,
`total_ms`, `received_to_verified_ms`. No config text: netdrift holds secrets.

Measured 2026-12-06 (`make chaos SCN=drift DEVICE=srl2`: rogue description + 203.0.113.0/24
blackhole): alert fired 28 s after t0, rollback took 2.0 s (pre-check 1.2 s, set 0.8 s,
verify 0.1 s, 1 poll), the alert resolved 20 s later.

## drain (LinkFlapping) - live

| Step | What |
|---|---|
| Trigger | `LinkFlapping`: `changes(interface_oper_state[2m]) > 3` **or** `increase(interface_interface_transitions[2m]) > 3` (gNMI), `for: 0s`. The counter is needed: a 5 s down between two 15 s scrapes leaves `interface_oper_state` unchanged (measured: 0 changes for 4 flaps; the counter rose by 8). `peer` comes from `netheal_link_info` (drift exporter: the BGP neighbour on the interface's subnet in the running config). |
| Labels used | `device`, `interface` (required, the target); `peer` (checked against the running config, and its /31 identifies the link for the same-link guard). |
| Pre-check | From running config (all inventory routers): interface -> neighbour -> far-end router and interface. Alert `peer` must match the config. Neither end drained already (else `ignored`). **Blast radius**: both ends must keep >= 1 other BGP session that is `established` (state datastore) and not drained at either end; else `refused`, device untouched. Out-rate baseline: max of the Prometheus 5 min peak of `interface_out_octets` (pre-flap traffic) and a 2 s sample on the device. |
| Action | One `validate` + one `set` on the flapping router only: policy `netheal-drain` (statement: AS-path prepend own AS x3, `next-policy`) chained before the neighbour's export policies, policy `netheal-drain-import` (local-preference 50, `next-policy`) chained before its import policies. Chained, so the lab's prefix filters (`EXPORT-LAB` / `IMPORT-LAB`) still apply. The neighbour's own policy leaves before the change are saved in `facts.saved_policies`. |
| Verify | Every 2 s, up to 60 s: the far-end router's BGP best route to this router's loopback no longer uses the link (`bgp-rib` local-rib, `best-route`) **and** the interface out-octets rate is at most max(20 % of baseline, 16 kbit/s). Passes with the session `established`; if the link is still down at the deadline but traffic is off (judged on the last poll), passes with `verified_with_session_up: false`. If the link came back and traffic returned to it (e.g. the only other path failed inside the window), verify fails: the drain stays in place, `netheal undrain` is the undo. |
| Undo | `netheal undrain DEVICE IFACE` (or `make undrain`, or `POST /undrain`): restores each drained end's neighbour policy leaves (from the drain's audit line; else netheal's entries removed, back to the group's when equal), deletes `netheal-drain*` policies nobody uses. Verify: no netheal policy on the link and, with the session up, the far end's best path uses the link again. Guarded (pause) and audited (`runbook: undrain`, `alertname: netheal undrain`). |
| Guardrails | `dry_run: false`. Cooldown 900 s per device/interface (`srl1/ethernet-1/1`), so the second link's alert reaches the blast-radius check instead of a cooldown. Only a run that got past pre-check starts it: a `refused` or `ignored` (noop) pre-check does not, so a refusal (e.g. while the lab converges) cannot hide the next real flap. Both ends of a flapping link alert: the guard treats the second as the same incident (`ignored`, before the rate limit; see guardrails.md). A successful undrain clears the link's cooldown. Spends 1 rate-limit token; a failed verify counts toward the circuit. |

A drain is intended config: the drift exporter and `netheal diff` mask `netheal-drain*`
policies and the drained neighbour's policy leaves, so it does not raise `ConfigDrift`.
Rollback refuses while any drain is active (`replace /` would undo it): undrain first.

Audit facts: `peer`, `local_address`, `peer_device`, `peer_interface`, `saved_policies`,
`other_sessions`, `out_bps_5m_peak`, `out_bps_at_alert`, `out_bps_before`, `out_bps_after`,
`rate_drop_observed`, `peer_best_via`, `session_state`, `verify_polls`,
`verified_with_session_up`. Undrain: `restored` (device, peer, `from: audit|computed`).

Measured 2026-12-06 (`make lab-traffic`, then `make chaos SCN=flap DEVICE=srl1
IFACE=ethernet-1/1`): drain `success`, `verify: ok` 8.2 s after the alert (pre-check 3.2 s,
set 0.3 s, verify 4.7 s, 2 polls); srl2's best path to 10.0.0.1 moved to 10.1.23.1; e1-1
out rate 327 kbit/s (5 min peak) -> 1.2 kbit/s. The same alert from srl2's side: `ignored`
(already drained at srl1). `make chaos ... IFACE=ethernet-1/2` straight after: `refused`,
"blast radius: srl1 would have no other established, undrained BGP session" (from srl1 and
srl3). `make undrain DEVICE=srl1 IFACE=ethernet-1/1`: `success`, e1-1 back to 832 kbit/s,
`netheal diff srl1`: 0 changed.

### Lab traffic

`make lab-traffic` (stop: `make lab-traffic-stop`): ping flood from srl1's loopback to
srl2's (`system0.0`, read from the routers) inside `srbase-default`, ~0.8 Mbit/s. netpulse's
iperf3 stream (client1 -> client2) only crosses srl1 -> srl3, never srl1-srl2.

### Flap injection

`chaos/flap.sh DEVICE IFACE` (`make chaos SCN=flap`): `ethernet-1/N` is the veth `e1-N`
inside the node (checked before anything is touched); down 5 s / up 10 s, 4 times, via
`nsenter -t <pid> -n -m` in a throwaway privileged container (no password-less sudo on the
lab host). The link is always left up. t0 goes to `demo/runs/flap-<device>-<t0>.json`.

### undrain (operator)

| Step | What |
|---|---|
| Trigger | `netheal undrain DEVICE IFACE`, `make undrain`, or `POST /undrain` (bearer token). Not alert-driven. |
| Labels used | none: device and interface are the command's arguments. |
| Pre-check / action / verify | See the drain table's Undo row. |
| Guardrails | Pause and circuit apply (refused while either is on). No cooldown, no rate-limit token, so it is always available to back out a drain. Audited as `runbook: undrain`. |

## notify (BGPSessionDown) - dry run

| Step | What |
|---|---|
| Trigger | netpulse's `BGPSessionDown`: `bgp_neighbor_session_state{source="gnmi"} != 6` for 1m, `severity: critical`. |
| Labels used | `device`, `peer` (required). |
| Pre-check | none: no device change. |
| Action | Plan only: one audit line `decision: dry_run` with the plan (BGP session `device -> peer` down). |
| Verify | The audit line is written. |
| Undo | none. |
| Guardrails | `dry_run: true` in `runbooks.yml`, so it stays a dry run whatever `NETHEAL_DRY_RUN` says; the action has no device steps, so the guard refuses a live run (`live run not implemented for notify`). Cooldown 300 s per device/peer. No rate-limit token. |
