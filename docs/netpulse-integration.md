# netpulse integration

What netheal needs from netpulse, what was found, and what is still assumed.
Read on 2026-12-06. Re-check after every netpulse phase.

## Where netpulse is

- `CLAUDE.md` and the Makefile default to `../projectNetpulse`. Override with
  `NETPULSE_REPO=<path>` if the repo moves.
- netpulse is at **Phase 0 (scaffolding)**, last commit `1efc8da chore: phase 0 scaffolding`.
  Its Makefile targets (`up`, `down`, `status`, `check`) are stubs.

## Findings

| Item | Found in netpulse | netheal uses until confirmed |
|---|---|---|
| Containerlab lab name | none: `lab/configs/` is empty, no `*.clab.yml` | `netpulse` (**assumed**) |
| Routers (3, SR Linux) | none | `srl1`, `srl2`, `srl3` (**assumed**) |
| Router hostnames | none | `clab-netpulse-srl1`, `clab-netpulse-srl2`, `clab-netpulse-srl3` (Containerlab default `clab-<lab>-<node>`) |
| Mgmt IPs | none | assigned by Containerlab on its mgmt network (default `172.20.20.0/24`); netheal resolves by hostname, never hard-codes IPs |
| Containerlab mgmt network | none | `clab` (Containerlab default, **assumed**) |
| docker-compose network | none: no `docker-compose.yml` | `netpulse_default` (Compose default for project `netpulse`, **assumed**) |
| Prometheus config | folder `prometheus/` exists, no config | `prometheus/prometheus.yml` (**assumed**) |
| Prometheus rules dir | **`prometheus/rules/` exists** (`.gitkeep`) | `prometheus/rules/`; `make attach` copies `netheal.rules.yml` here |
| Prometheus rule tests | **`prometheus/tests/` exists** (`.gitkeep`) | `prometheus/tests/` |
| Alertmanager config path | folder `alertmanager/` exists, no config | **`alertmanager/alertmanager.yml`** (**assumed**); `make attach` merges `alertmanager/netheal-route.yml` into it |
| Prometheus image | not pinned | `prom/prometheus:v3.16.0` (`versions.env`) |
| Alertmanager image | not pinned | `prom/alertmanager:v0.35.1` (`versions.env`) |
| `docs/labels.md` | **missing** | netheal draft in `docs/labels.md`, built from the CLAUDE.md contract |

## Requirements netheal puts on netpulse

1. SR Linux JSON-RPC enabled on the mgmt network-instance
   (`system json-rpc-server network-instance mgmt https`), reachable from the
   netheal containers.
2. Alerts that netheal acts on carry `device` and, where relevant, `interface`,
   `peer`, `source` labels (see `docs/labels.md`).
3. Alertmanager reachable from netheal (for silences) and able to POST to
   `http://netheal:8080/alerts` on the shared network.

## To confirm when netpulse Phase 1-3 land

- [ ] Lab name, node names, topology file path
- [ ] Compose network name and whether netheal joins it or the `clab` network
- [ ] Prometheus/Alertmanager config paths and image tags; update `versions.env`
- [ ] Copy netpulse `docs/labels.md` over the draft, keep netheal additions marked
