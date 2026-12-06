# Label contract

> **Draft.** netpulse has no `docs/labels.md` yet, so this could not be copied.
> It is built from the contract in `CLAUDE.md`. When netpulse publishes its
> version, copy it over this file and keep the sections marked **netheal**.

## Shared labels (netpulse)

| Label | Meaning | Example |
|---|---|---|
| `device` | SR Linux node name, as in the Containerlab topology | `srl1` |
| `interface` | SR Linux interface name | `ethernet-1/1` |
| `peer` | BGP peer name or node name, never an IP | `srl2` |
| `source` | collector that produced the series | `gnmi`, `snmp`, `sysmon`, `netdrift` |

Runbooks take their targets from these alert labels only.

## netheal additions

| Label | Meaning | Values |
|---|---|---|
| `runbook` | **netheal**: runbook that handled the alert | `rollback`, `drain`, `notify` |
| `outcome` | **netheal**: result of the action | `success`, `failed`, `dry_run`, `refused`, `ignored` |

## Never a label

Fingerprints, config diffs, IP addresses and config text. These go in
`audit/actions.jsonl`, not in Prometheus.
