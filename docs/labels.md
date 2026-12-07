<!-- Copied from netpulse docs/labels.md (commit c187858, /home/dell/projectNetpulse, read 2026-12-06).
     Everything above "## netheal additions" is netpulse's text, unchanged: re-copy it when
     netpulse changes the file. Only the "netheal additions" section is netheal's. -->

# Label contract

Every metric netpulse exposes (Telegraf, `http://10.80.80.31:9273/metrics`)
uses the labels below. Dashboards, alert rules and recording rules depend on
them, so they are a contract, not an implementation detail.

## The rule

**These labels are never renamed, never removed, and their values are never
reformatted.**

In Prometheus, a series is identified by its metric name plus its full label
set. Renaming `device` to `router`, or turning `ethernet-1/1` into `Ethernet1/1`,
does not rename anything: it starts a **new** series. History splits at the
change, and every query, panel and alert that uses the old name silently
returns nothing. Alerts that return nothing do not fire.

New labels may be **added** when a new metric needs them (see `afi_safi`
below). If a change to an existing label ever becomes unavoidable, treat it as
a breaking change: add the new label next to the old one, migrate dashboards
and rules, and only then drop the old one, noting it in docs/PROGRESS.md.

## Labels

| Label | Meaning | Example values | Set on | Where it comes from |
|---|---|---|---|---|
| `device` | The machine the value was measured on: a router's containerlab short name, `labhost` for the lab host (sysmon), or `telegraf` for the collector's own health (internal) | `srl1`, `srl2`, `srl3`, `labhost`, `telegraf` | Every metric | gNMI: the plugin's `source` tag (from the address `srl1:57400`). SNMP: `agent_host_tag` (from `udp://srl1:161`). Both renamed to `device` by `processors.rename`. sysmon: the JSON `host` key, fixed to `labhost` by `sysmon --host` in sysmon.service (json_v2 tag, renamed to `device`). internal: a static tag in telegraf.d/internal.conf |
| `source` | Which collector delivered the value | `gnmi`, `snmp`, `sysmon`, `internal` | Every metric | A temporary `collector` tag set per input, renamed to `source` by `processors.rename` |
| `interface` | The router's own interface name, exactly as SR Linux shows it | `ethernet-1/1`, `ethernet-1/2`, `ethernet-1/3` | `interface_*` | gNMI: key `/interface[name=...]`. SNMP: `ifName` (ifXTable column 1). The same string from both, never ifIndex |
| `peer` | The BGP neighbour's address as configured on this router | `10.1.12.1`, `10.1.23.0` | `bgp_neighbor_*` | gNMI: key `.../bgp/neighbor[peer-address=...]` |

Additional labels, not part of the core four (same rule applies once added):

| Label | Meaning | Example values | Set on |
|---|---|---|---|
| `afi_safi` | BGP address family of a route counter | `ipv4-unicast` | `bgp_neighbor_received_routes`, `_active_routes`, `_sent_routes` |
| `process` | SR Linux daemon name, as the router reports it (gNMI `process[pid]/name`, turned into a tag by a tag_subscription, renamed from `process/name`) | `sr_bgp_mgr`, `sr_xdp_lc` | `platform_process_*` |

## Labels that are deliberately absent

| Not used | Why |
|---|---|
| `host` | It would be the Telegraf container ID, which changes on every redeploy (`omit_hostname = true`) |
| ifIndex | A number that only joins SNMP rows. RFC 2863 only guarantees it until the agent restarts. `interface` carries the name instead |
| `pid` | Process IDs change on every restart and would create a new series each time. `process` (the name) is used instead; each collected name occurs once per router |
| `network_instance_name`, `control_slot`, `cpu_index` | Each has a single value in this lab (`default`, `A`, `all`); dropped in `gnmi.conf` (`tagexclude`) |

## Cardinality

| Label | Values today |
|---|---|
| `device` | 5 (3 routers + the lab host + telegraf) |
| `source` | 4 |
| `interface` | 3 per device (ethernet-1/1-3; uncabled ports are dropped at the input) |
| `peer` | 2 per device |
| `process` | 6 per device (fixed list in `gnmi-process.conf`) |

All label values come from a fixed set. Free-form strings never become labels:
`string_as_label = false` in the Prometheus output, and every state string is
mapped to a number (`processors.enum`, mapping documented in
`telegraf/telegraf.conf`).

## Using the labels

- **Identify routers by `device`, not by Prometheus's `instance`.** When
  Prometheus scrapes Telegraf it adds `job` and `instance`, and `instance` will
  be Telegraf's address (`10.80.80.31:9273`) for every router.
- **The same metric from both protocols has the same name**, so a single query
  compares them:
  `rate(interface_in_octets{device="srl1",interface="ethernet-1/2"}[2m]) * 8`
  returns one line per `source`. SNMP refreshes about every 20 s, so use
  windows of at least 2 min (docs/telemetry-map.md, rule 5).
- **Joins on `device` + `interface`** line up gNMI and SNMP series, and later
  any other source that follows this contract.

## netheal additions

**netheal**: everything in this section is netheal's, not netpulse's.

### Labels on alerts netheal acts on

Runbooks take their targets from these alert labels only (`runbooks.yml`,
`required_labels`). A firing alert without them is refused and audited.

| Alert | Rule owner | Required labels | Other labels |
|---|---|---|---|
| `ConfigDrift` | netheal (`prometheus/netheal.rules.yml`) | `device` | `source="netheal-drift"`, `severity="page"`, `job`, `instance`; no `interface` / `peer` |
| `LinkFlapping` | netheal (`prometheus/netheal.rules.yml`) | `device`, `interface` | `peer` (from `netheal_link_info`; absent if no BGP neighbour on the interface), `source="gnmi"`, `severity="warning"` |
| `BGPSessionDown` | netpulse (`prometheus/rules/alerts.yml`) | `device`, `peer` | `source="gnmi"`, `severity`, `job`, `instance` |

netheal's own alert, which netheal does **not** act on (routed to netpulse's
`alert-receiver` only):

| Alert | Rule owner | Labels |
|---|---|---|
| `NethealCircuitOpen` | netheal (`prometheus/netheal.rules.yml`) | `device="netheal"`, `source="netheal"`, `severity="critical"`, `job`, `instance`; no `interface` / `peer` |

`device="netheal"` and `source="netheal"` are new values, used the way netpulse uses
`device="telegraf"` / `source="internal"` for the collector's own health.

`source="netheal-drift"` is a new value of netpulse's `source` label, set by netheal's
drift exporter (`netheal_config_drift`). `peer` is an IP address (netpulse contract above), so netheal
reads it from the alert but never copies it into a netheal metric label.

### Labels on netheal's own metrics

| Label | Meaning | Values | Set on |
|---|---|---|---|
| `alertname` | Alert received from Alertmanager | the alert rule names | `netheal_alerts_received_total` |
| `runbook` | Runbook that handled the alert | `rollback`, `drain`, `undrain` (operator), `notify`, `none` (no runbook matched) | `netheal_actions_total` |
| `device` | Same meaning as netpulse's `device`, copied from the alert | `srl1`, `srl2`, `srl3`, or empty if the alert had none | `netheal_actions_total` |
| `outcome` | Result of the decision | `dry_run`, `refused`, `ignored`, `success`, `failed` | `netheal_actions_total` |
| `source` | Same meaning as netpulse's `source` | `netheal-drift` | `netheal_config_drift` |
| `device` | as above | `srl1`, `srl2`, `srl3` | `netheal_config_drift`, `netheal_config_drift_paths`, `netheal_drift_check_success`, `netheal_link_info` |
| `interface`, `peer` | Same meaning and values as netpulse's: an interface and the BGP neighbour on its subnet, from the running config | `ethernet-1/1` + `10.1.12.1` | `netheal_link_info` only |
| (none) | Guard state, global | - | `netheal_circuit_open`, `netheal_paused`, `netheal_rate_limit_tokens` |

`netheal_link_info{device,interface,peer} 1` exists so `LinkFlapping` can carry `peer`
(netpulse has no series with both `interface` and `peer`). It is the one exception below:
its `peer` values are exactly netpulse's existing `peer` values (2 per device, no new
values, no new cardinality), never a mgmt address, diff or config text.

### Never a netheal label

Fingerprints, `peer` (except `netheal_link_info`, above), `instance`, config diffs, IP
addresses and config text. They go in `audit/actions.jsonl`, not in Prometheus.
