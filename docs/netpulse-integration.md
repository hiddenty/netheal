# netpulse integration

What netheal needs from netpulse and what was read from it.
Read on 2026-12-06 from the running lab and its repo. Re-check after every netpulse change.

## Where netpulse is

- **The live netpulse repo is `/home/dell/projectNetpulse` inside WSL** (last commit
  `b8f2725`, Phase 10). The running lab's topology file is
  `/home/dell/projectNetpulse/lab/netpulse.clab.yml` (containerlab label `clab-topo-file`).
- `NETPULSE_REPO` defaults to `/home/dell/projectNetpulse` (Makefile).
- `C:\Users\dell\Documents\projectNetpulse` is an older Phase 0 copy. Do not read it.

## Findings

| Item | Value | Source |
|---|---|---|
| Containerlab lab name | `netpulse` | `lab/netpulse.clab.yml` |
| Routers | `srl1`, `srl2`, `srl3`, SR Linux `26.7.2`, type `ixr-d2l`, eBGP triangle AS 65001-65003 | topology |
| Router mgmt IPs | `10.80.80.11`, `.12`, `.13` (pinned) | topology |
| Mgmt network | **`netpulse-mgmt`**, `10.80.80.0/24`, created by containerlab | topology `mgmt:` |
| Pinned addresses in use | `.11-.13` routers, `.21-.22` clients, `.31` telegraf, `.41` prometheus, `.51` grafana, `.61` alertmanager, `.62` alert-receiver | `docker network inspect netpulse-mgmt` |
| netheal address | **`10.80.80.70`** (fixed in `docker-compose.yml`), DNS name `netheal` on the network | netheal choice |
| Prometheus | `prom/prometheus:v3.16.0`, `http://10.80.80.41:9090`, config `prometheus/prometheus.yml` | topology, repo |
| Prometheus rules | `prometheus/rules/alerts.yml`, `recording.yml`; tests in `prometheus/tests/` | repo |
| Alertmanager | **`prom/alertmanager:v0.33.0`**, `http://10.80.80.61:9093`, config `alertmanager/alertmanager.yml` | topology, repo |
| Alertmanager routing | root `group_by: [device]`, receiver `alert-receiver` (webhook, `send_resolved: true`); `severity=critical` child route with `group_interval: 30s`; `TelemetryMissing` inhibits a device's other alerts | `alertmanager.yml` |
| Label contract | `docs/labels.md` copied, netheal additions marked | netpulse `docs/labels.md` |
| `peer` label | **BGP neighbour IP** (e.g. `10.1.12.1`), not a name | netpulse `docs/labels.md` |

### netpulse alerts

| Alert | Labels | netheal |
|---|---|---|
| `BGPSessionDown` | `device`, `peer`, `source`, `job`, `instance`, `severity=critical` | runbook `notify` |
| `BGPSessionFlapping`, `InterfaceDown`, `InterfaceErrorsRising`, `TelemetryMissing`, `RouterCPUHigh`, `HostDiskFillingSoon`, `HostMemoryLow` | see netpulse `prometheus/rules/alerts.yml` | ignored (audited) |

`ConfigDrift` and `LinkFlapping` do not exist in netpulse; netheal adds them in
`prometheus/netheal.rules.yml` (`make attach`). `LinkFlapping` reads netpulse's
`interface_oper_state` and `interface_interface_transitions` (gNMI) and joins
`netheal_link_info` for `peer`. A drain's verify also reads netpulse Prometheus
(`NETHEAL_PROM_URL`, default `http://10.80.80.41:9090`, read-only) for the traffic baseline.

## Requirements netheal puts on netpulse

1. SR Linux JSON-RPC on the mgmt network-instance, reachable from `10.80.80.70`.
   **Checked 2026-12-06: enabled on srl1-3** (containerlab default), nothing to add:
   ```
   A:srl1# info from running /system json-rpc-server
       admin-state enable
       network-instance mgmt {
           http  { admin-state enable }
           https { admin-state enable tls-profile clab-profile }
       }
   ```
   netheal uses `http://<mgmt-ip>:80/jsonrpc` (`inventory.yml`), basic auth from `.env`.
   Wire format checked on v26.7.2: methods `get`, `validate`, `set`; params
   `{"commands":[{"path","datastore"}]}` / `{"commands":[{"action","path","value"}]}`;
   errors `{"error":{"code":-1,"message":...}}`; bad login is HTTP 401; unknown method -32601.
   `validate` returns `[{}]` and commits nothing.
   Name resolution differs by place (WSL host: `clab-netpulse-srl1` via /etc/hosts;
   containers: `srl1`), so netheal connects by mgmt IP.
2. Alerts netheal acts on carry the labels in `docs/labels.md`, netheal additions.
3. Alertmanager POSTs to `http://netheal:9700/alerts` with
   `Authorization: Bearer $NETHEAL_TOKEN` (`make attach`, see below).
   Reachability checked: `docker exec clab-netpulse-alertmanager wget -qO- http://netheal:9700/healthz`.

4. Prometheus scrapes `netheal-drift:9701` every 5 s (`prometheus/netheal-scrape.yml`,
   appended to netpulse `prometheus/prometheus.yml` by `make attach`).

## Lab notes

- One-shot config change from the host on v26.7.2: `sr_cli -ec "<set command>"`
  (`-e` candidate, `-c` commit), as netpulse's topology uses. `sr_cli -c "enter candidate;
  set ...; commit now"` does **not** work: `;` is not a command separator and sr_cli still
  exits 0. Example: `docker exec clab-netpulse-srl2 sr_cli -ec "set / interface ethernet-1/1 description rogue"`.
- Drift test 2026-12-06: that change showed as `netheal_config_drift{device="srl2"} 1` after
  8.8 s, path `/interface[name=ethernet-1/1]/description`; restored to `to srl1 e1-1`.
- **netdrift holds device secrets.** The running config at `/` includes
  `/system/tls/profile/key` and `/system/snmp/.../community` (`$aes1$` encrypted) and
  `/system/aaa/authentication/linuxadmin-user/password` (yescrypt hash). Keep netdrift private.

## Open

- [x] JSON-RPC on the routers' mgmt instance (enabled, see above).
- [x] How `make attach` adds the netheal route: `credentials_file` (see below).

## make attach / make detach

`scripts/attach.sh` + `netheal/attach.py`. netpulse bind-mounts its `prometheus/` and
`alertmanager/` folders, so attach edits files there; nothing in netpulse's topology changes.

| netpulse file | attach | detach |
|---|---|---|
| `prometheus/prometheus.yml` | `netheal-drift` scrape job appended to `scrape_configs` | block removed |
| `prometheus/rules/netheal.rules.yml` | copied (netpulse's `rules/*.yml` glob loads it) | deleted |
| `alertmanager/alertmanager.yml` | netheal route first in `route.routes` (`continue: true`), catch-all to `alert-receiver` last, `netheal` receiver first in `receivers` | blocks removed |
| `alertmanager/netheal.token` | `NETHEAL_TOKEN` from .env, mode 0644 | deleted |
| `.git/info/exclude` | `/alertmanager/netheal.token` | block removed |

- Edits are text between `# >>> netheal` / `# <<< netheal` markers: netpulse's comments
  survive and detach restores each file byte for byte (checked: `git status` clean after detach).
- Validated with promtool / amtool from the pinned images, then
  `amtool config routes test`: ConfigDrift -> `netheal,alert-receiver`, InterfaceDown ->
  `alert-receiver`. A failure at any step restores netpulse and reloads it.
- Reload: Alertmanager `POST /-/reload`. Prometheus runs without `--web.enable-lifecycle`
  (`POST /-/reload` -> 403), so attach falls back to SIGHUP. Both are then checked through
  their APIs (rules, scrape config, Alertmanager config).
- **Catch-all route.** Once a child route matches, Alertmanager no longer passes the alert to
  the parent's receiver, even with `continue: true`. Without the catch-all, ConfigDrift would
  reach netheal only.
- **netpulse's receiver may not see a short ConfigDrift.** netpulse groups with
  `group_wait: 30s`; a rollback resolves ConfigDrift in ~20 s, and Alertmanager does not send
  a resolved notification for an alert it never sent as firing. Seen 2026-12-06: routed to
  `alert-receiver` (routes test) but nothing in `data/alerts/alerts.jsonl`.
- **LAB SHORTCUT:** the token file is world-readable (Alertmanager runs as `nobody`).
  Production: a secret mount readable only by Alertmanager's user.
