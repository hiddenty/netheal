#!/usr/bin/env bash
# chaos/flap.sh DEVICE IFACE: flap one SR Linux link FLAPS times (default 4) in ~60 s.
#
# Sets the container-side veth of IFACE (ethernet-1/N -> e1-N inside the node) down and
# up from the node's own net namespace with nsenter. nsenter runs in a throwaway
# privileged container (--pid=host, root) because the lab host has no password-less
# sudo; -m also enters the node's mount namespace, so SR Linux's own `ip` is used.
# Writes t0 (epoch ms, just before the first down) to demo/runs/flap-<device>-<t0>.json.
# The link is always left up, even if the script is interrupted.
#
# Env: NETHEAL_IMAGE (from versions.env via make), FLAPS=4, DOWN_S=5, UP_S=10
set -euo pipefail

device=${1:?usage: chaos/flap.sh DEVICE IFACE}
iface=${2:?usage: chaos/flap.sh DEVICE IFACE}
flaps=${FLAPS:-4}
down_s=${DOWN_S:-5}
up_s=${UP_S:-10}
image=${NETHEAL_IMAGE:?run via make chaos (versions.env)}
node="clab-${NETPULSE_LAB:-netpulse}-$device"
root=$(cd "$(dirname "$0")/.." && pwd)
runs="$root/demo/runs"
die() { echo "flap: $*" >&2; exit 1; }

[[ $iface =~ ^ethernet-([0-9]+)/([0-9]+)$ ]] || die "IFACE must look like ethernet-1/1, got $iface"
veth="e${BASH_REMATCH[1]}-${BASH_REMATCH[2]}"
pid=$(docker inspect -f '{{.State.Pid}}' "$node" 2>/dev/null) || die "no container $node"
[[ $pid -gt 0 ]] || die "$node is not running"

ns() {
  docker run --rm --privileged --user 0 --pid=host --network=none \
    --entrypoint nsenter "$image" -t "$pid" -n -m -- "$@"
}

# The interface must exist inside the node before anything is touched.
ns ip link show "$veth" >/dev/null 2>&1 || die "no interface $veth inside $node (for $iface)"

link_up() { ns ip link set "$veth" up || true; }
trap link_up EXIT

mkdir -p "$runs"
t0=$(date +%s%3N)
# One helper run for the whole sequence keeps the timing tight (no per-step docker start).
ns sh -c "for i in \$(seq 1 $flaps); do
  ip link set $veth down; sleep $down_s
  ip link set $veth up;   sleep $up_s
done"
t1=$(date +%s%3N)

run="$runs/flap-$device-$t0.json"
printf '{"scenario": "flap", "device": "%s", "interface": "%s", "t0_ms": %s, "t1_ms": %s, "flaps": %s, "down_s": %s, "up_s": %s}\n' \
  "$device" "$iface" "$t0" "$t1" "$flaps" "$down_s" "$up_s" >"$run"
echo "flap: $device $iface ($veth) flapped $flaps times in $(((t1 - t0) / 1000)) s (t0=$t0, ${run#"$root"/})"
