"""Read-only Prometheus queries (netpulse's Prometheus): traffic baselines for verify."""

from __future__ import annotations

import logging
from collections.abc import Callable

import httpx

log = logging.getLogger(__name__)

# Peak out rate (bit/s) of an interface over the last 5 min, 15 s steps. Taken at alert
# time this includes the traffic from before the flapping began: a 2 s sample on the
# device at that moment does not, because the flaps have already moved traffic away.
BASELINE_QUERY = (
    'max_over_time((rate(interface_out_octets{{device="{device}",interface="{interface}",'
    'source="gnmi"}}[1m]) * 8)[5m:15s])'
)

type Baseline = Callable[[str, str], float | None]


def _quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def baseline_bps(
    prom_url: str, transport: httpx.BaseTransport | None = None, timeout_s: float = 3.0
) -> Baseline:
    """baseline(device, interface) -> bit/s, or None if Prometheus has no answer."""

    def query(device: str, interface: str) -> float | None:
        promql = BASELINE_QUERY.format(device=_quote(device), interface=_quote(interface))
        try:
            with httpx.Client(transport=transport, timeout=timeout_s) as client:
                resp = client.get(f"{prom_url.rstrip('/')}/api/v1/query", params={"query": promql})
                resp.raise_for_status()
                result = resp.json()["data"]["result"]
            return max(float(r["value"][1]) for r in result) if result else None
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            log.warning("baseline for %s %s from Prometheus failed: %s", device, interface, exc)
            return None

    return query
