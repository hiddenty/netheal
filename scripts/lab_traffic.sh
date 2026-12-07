#!/usr/bin/env bash
# scripts/lab_traffic.sh start|stop|status [SRC] [DST]: loopback-to-loopback lab traffic.
#
# netpulse's own stream (chaos/traffic_profile.sh, iperf3 client1 -> client2) crosses
# srl1 -> srl3 only, never the srl1-srl2 link, so a drain of srl1 ethernet-1/1 would have
# no traffic to move. This runs a ping flood from SRC's loopback (system0.0) to DST's,
# inside SRC's srbase-default namespace, so it follows the BGP best path both ways and
# shows up in interface out-octets. Both addresses are read from the routers.
#
# Env: TRAFFIC_INTERVAL=0.01 (s between packets), TRAFFIC_SIZE=1000 (bytes)
#      -> about 100 pps x 1 kB = ~0.8 Mbit/s each way.
set -euo pipefail

cmd=${1:-status}
src=${2:-${TRAFFIC_SRC:-srl1}}
dst=${3:-${TRAFFIC_DST:-srl2}}
interval=${TRAFFIC_INTERVAL:-0.01}
size=${TRAFFIC_SIZE:-1000}
lab=${NETPULSE_LAB:-netpulse}
# ping -p fill pattern, "netheal" in hex: marks our flood so stop kills nothing else.
pattern=6e657468656174
die() { echo "lab-traffic: $*" >&2; exit 1; }

node() { echo "clab-$lab-$1"; }
in_ns() { docker exec "$(node "$1")" ip netns exec srbase-default "${@:2}"; }
loopback() {
  in_ns "$1" ip -4 -o addr show dev system0.0 2>/dev/null | awk '{split($4, a, "/"); print a[1]; exit}'
}
pids() { docker exec "$(node "$src")" pgrep -f "ping .*-p $pattern" || true; }

case $cmd in
  start)
    docker inspect "$(node "$src")" >/dev/null 2>&1 || die "no container $(node "$src")"
    docker inspect "$(node "$dst")" >/dev/null 2>&1 || die "no container $(node "$dst")"
    [[ -z $(pids) ]] || { echo "lab-traffic: already running on $src"; exit 0; }
    from=$(loopback "$src"); to=$(loopback "$dst")
    [[ -n $from && -n $to ]] || die "no system0.0 address on $src or $dst"
    docker exec -d "$(node "$src")" ip netns exec srbase-default \
      ping -q -i "$interval" -s "$size" -p "$pattern" -I "$from" "$to"
    sleep 1
    [[ -n $(pids) ]] || die "ping did not start (interval below 0.2 s needs root in the node)"
    echo "lab-traffic: $src $from -> $dst $to, every ${interval}s x ${size} B (make lab-traffic-stop)"
    ;;
  stop)
    p=$(pids)
    [[ -n $p ]] || { echo "lab-traffic: not running on $src"; exit 0; }
    # shellcheck disable=SC2086
    docker exec "$(node "$src")" kill $p
    echo "lab-traffic: stopped on $src"
    ;;
  status)
    [[ -n $(pids) ]] && echo "lab-traffic: running on $src" || echo "lab-traffic: not running on $src"
    ;;
  *) die "usage: scripts/lab_traffic.sh start|stop|status [SRC] [DST]" ;;
esac
