#!/usr/bin/env bash
# chaos/drift.sh DEVICE: config drift on one SR Linux node, in a single commit.
#   - interface ethernet-1/1 description "rogue"         (the Phase 3 change)
#   - static route 203.0.113.0/24 to a blackhole next-hop-group
# Writes t0 (epoch ms, taken just before the commit) to demo/runs/drift-<device>-<t0>.json.
# ConfigDrift should fire and netheal's rollback should undo both changes.
set -euo pipefail

device=${1:?usage: chaos/drift.sh DEVICE}
node="clab-${NETPULSE_LAB:-netpulse}-$device"
root=$(cd "$(dirname "$0")/.." && pwd)
runs="$root/demo/runs"

docker inspect "$node" >/dev/null 2>&1 || { echo "drift: no container $node" >&2; exit 1; }
mkdir -p "$runs"

t0=$(date +%s%3N)
# One candidate, one commit. sr_cli exits 0 even when a command fails: checked below.
docker exec -i "$node" sr_cli -e -c >/dev/null <<'CLI'
set / interface ethernet-1/1 description rogue
set / network-instance default next-hop-groups group netheal-chaos-blackhole blackhole generate-icmp false
set / network-instance default static-routes route 203.0.113.0/24 next-hop-group netheal-chaos-blackhole
CLI

docker exec "$node" sr_cli "info from running / interface ethernet-1/1 description" |
  grep -q rogue || { echo "drift: description change not committed on $device" >&2; exit 1; }
docker exec "$node" sr_cli "info from running / network-instance default static-routes" |
  grep -q 203.0.113.0/24 || { echo "drift: static route not committed on $device" >&2; exit 1; }

run="$runs/drift-$device-$t0.json"
printf '{"scenario": "drift", "device": "%s", "t0_ms": %s}\n' "$device" "$t0" >"$run"
echo "drift: $device rogue description + 203.0.113.0/24 blackhole committed (t0=$t0, ${run#"$root"/})"
