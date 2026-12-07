#!/usr/bin/env bash
# make attach / make detach: wire netheal into the running netpulse Prometheus and
# Alertmanager, or take it out again.
#
#   1. edit netpulse files (netheal/attach.py, run in the pinned netheal image), print diffs
#   2. validate: promtool check config, amtool check-config (+ routes test on attach);
#      a failed attach is rolled back
#   3. reload: POST /-/reload to both; Prometheus falls back to SIGHUP because netpulse runs
#      it without --web.enable-lifecycle (POST answers 403)
#   4. confirm both loaded the new config
#
# Env (exported by the Makefile from versions.env): NETPULSE_REPO NETHEAL_IMAGE
# PROMETHEUS_IMAGE ALERTMANAGER_IMAGE PROM_URL AM_URL PROM_CONTAINER
set -euo pipefail

mode=${1:?usage: scripts/attach.sh attach|detach}
root=$(cd "$(dirname "$0")/.." && pwd)
die() { echo "$mode: $*" >&2; exit 1; }
[[ -d ${NETPULSE_REPO:-} ]] || die "NETPULSE_REPO=${NETPULSE_REPO:-} is not a directory"
np=$(cd "$NETPULSE_REPO" && pwd)
for f in prometheus/prometheus.yml alertmanager/alertmanager.yml; do
  [[ -f $np/$f ]] || die "$np/$f not found: is NETPULSE_REPO right?"
done

edit() {  # edit attach|detach
  NETHEAL_TOKEN=${token:-} docker run --rm --user "$(id -u):$(id -g)" -e NETHEAL_TOKEN \
    -v "$np:/netpulse" -v "$root:/src:ro" --entrypoint python "$NETHEAL_IMAGE" \
    -m netheal.attach "$1" --netpulse /netpulse --src /src
}

promtool() {
  docker run --rm --entrypoint promtool -v "$np/prometheus:/etc/prometheus:ro" \
    "$PROMETHEUS_IMAGE" "$@"
}

amtool() {
  docker run --rm --entrypoint amtool -v "$np/alertmanager:/etc/alertmanager:ro" \
    "$ALERTMANAGER_IMAGE" "$@"
}
AM_CONFIG=/etc/alertmanager/alertmanager.yml
routes_test() { amtool config routes test --config.file="$AM_CONFIG" "$@"; }

validate() {
  promtool check config /etc/prometheus/prometheus.yml >/dev/null || return 1
  amtool check-config "$AM_CONFIG" >/dev/null || return 1
  echo "validated: promtool check config, amtool check-config"
}

# Python reads JSON from stdin and prints "ok" if the check passes.
json_check() { python3 -c "import json,sys; d=json.load(sys.stdin); print('ok' if ($1) else 'no')"; }

prom_loaded() {  # prom_loaded yes|no
  local want=$1 rules config
  rules=$(curl -sf "$PROM_URL/api/v1/rules?type=alert" |
    json_check "any(r['name']=='ConfigDrift' for g in d['data']['groups'] for r in g['rules'])")
  config=$(curl -sf "$PROM_URL/api/v1/status/config" | json_check "'netheal-drift' in d['data']['yaml']")
  [[ $want == yes && $rules == ok && $config == ok ]] || [[ $want == no && $rules == no && $config == no ]]
}

am_loaded() {  # am_loaded yes|no
  local got
  got=$(curl -sf "$AM_URL/api/v2/status" | json_check "'name: netheal' in d['config']['original']")
  [[ ($1 == yes && $got == ok) || ($1 == no && $got == no) ]]
}

reload() {  # reload yes|no  (yes: netheal should now be loaded)
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$AM_URL/-/reload")
  [[ $code == 200 ]] || die "Alertmanager reload: HTTP $code"
  code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$PROM_URL/-/reload")
  if [[ $code == 403 ]]; then
    docker kill -s HUP "$PROM_CONTAINER" >/dev/null
    echo "reloaded: Alertmanager (POST /-/reload), Prometheus (SIGHUP: lifecycle API is off)"
  elif [[ $code == 200 ]]; then
    echo "reloaded: Alertmanager, Prometheus (POST /-/reload)"
  else
    die "Prometheus reload: HTTP $code"
  fi
  for _ in $(seq 1 20); do
    if prom_loaded "$1" && am_loaded "$1"; then
      echo "confirmed: Prometheus rules+scrape and Alertmanager route $([[ $1 == yes ]] && echo loaded || echo removed)"
      return 0
    fi
    sleep 0.5
  done
  die "Prometheus/Alertmanager did not pick up the change (check: docker logs $PROM_CONTAINER)"
}

restore() {  # EXIT trap during attach: put netpulse back as it was
  echo "$mode: failed, restoring netpulse files and reloading" >&2
  edit detach >/dev/null || echo "$mode: restore failed: run make detach" >&2
  curl -s -o /dev/null -X POST "$AM_URL/-/reload" || true
  docker kill -s HUP "$PROM_CONTAINER" >/dev/null 2>&1 || true
}

case $mode in
  attach)
    token=$(sed -n 's/^NETHEAL_TOKEN=//p' "$root/.env" 2>/dev/null | tr -d "\"'\r")
    [[ -n $token ]] || die "NETHEAL_TOKEN is empty in .env"
    # The image carries netheal/attach.py: rebuild so it matches this checkout.
    docker compose -f "$root/docker-compose.yml" build -q netheal
    # From here on, any failure (die, set -e, set -u) restores netpulse and reloads it.
    trap restore EXIT
    edit attach
    validate || die "validation failed"
    route=$(routes_test alertname=ConfigDrift device=srl2 severity=page)
    other=$(routes_test alertname=InterfaceDown device=srl2 severity=critical)
    circuit=$(routes_test alertname=NethealCircuitOpen device=netheal severity=critical)
    echo "routes test: ConfigDrift -> $route | InterfaceDown -> $other | NethealCircuitOpen -> $circuit"
    [[ $route == netheal,* ]] || die "ConfigDrift does not reach netheal first"
    [[ $route == *,* ]] || die "ConfigDrift no longer reaches netpulse's receiver"
    [[ $other != *netheal* ]] || die "InterfaceDown must not reach netheal"
    [[ $circuit != *netheal* && -n $circuit ]] || die "NethealCircuitOpen must reach netpulse's receiver only"
    reload yes
    trap - EXIT
    ;;
  detach)
    edit detach
    validate || die "netpulse config invalid after detach: check git -C $np diff"
    reload no
    ;;
  *) die "usage: scripts/attach.sh attach|detach" ;;
esac
echo "netpulse working tree:"
git -C "$np" status --short | sed 's/^/  /'
