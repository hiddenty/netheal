"""Drift exporter: every NETHEAL_DRIFT_INTERVAL s, diff each device's running config
against lkg/<device> in netdrift.

Run: uvicorn --factory netheal.drift:create_app --host 0.0.0.0 --port 9701

GET /metrics            Prometheus gauges (no paths, diffs or IPs in labels)
GET /drift              last report for every device (JSON)
GET /drift/{device}     last report for one device: the rollback action logs its paths
GET /healthz
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
from fastapi import FastAPI, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Gauge, generate_latest
from pydantic import BaseModel, ConfigDict

from netheal.actions.base import utcnow
from netheal.drivers.srl import Inventory, SRLCredentials, SRLError, connect, diff
from netheal.links import LinkError, drained_neighbors, links, mask_drains
from netheal.lkg import LKGError, lkg_commit, lkg_config, open_repo

log = logging.getLogger("netheal.drift")

SOURCE = "netheal-drift"
DEFAULT_INTERVAL_S = 10.0

type TransportFor = Callable[[str], httpx.BaseTransport | None]


class DriftReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    device: str
    checked_at: datetime
    ok: bool  # False: the check itself failed (device unreachable, no lkg tag ...)
    drift: bool
    paths: list[str]
    lkg_commit: str | None = None
    error: str | None = None
    links: dict[str, str] = {}  # interface -> BGP neighbour, from running config
    drained: list[str] = []  # neighbours with a netheal drain (masked out of `paths`)


class DriftMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.drift = Gauge(
            "netheal_config_drift",
            "1 if the running config differs from lkg/<device>, else 0.",
            ["device", "source"],
            registry=self.registry,
        )
        self.paths = Gauge(
            "netheal_config_drift_paths",
            "Number of config paths that differ from lkg/<device>.",
            ["device"],
            registry=self.registry,
        )
        self.success = Gauge(
            "netheal_drift_check_success",
            "1 if the last drift check of the device completed, else 0.",
            ["device"],
            registry=self.registry,
        )
        self.timestamp = Gauge(
            "netheal_drift_check_timestamp",
            "Unix time the last drift check cycle finished.",
            registry=self.registry,
        )
        # Joined by the LinkFlapping rule to give the alert its `peer` label. The values are
        # netpulse's `peer` label values (BGP neighbour addresses, docs/labels.md).
        self.link = Gauge(
            "netheal_link_info",
            "1 for each interface with a BGP neighbour on its subnet (running config).",
            ["device", "interface", "peer"],
            registry=self.registry,
        )


class DriftChecker:
    def __init__(
        self,
        inventory: Inventory,
        creds: SRLCredentials,
        transport_for: TransportFor | None = None,
    ) -> None:
        self.inventory = inventory
        self.creds = creds
        self._transport_for: TransportFor = transport_for or (lambda _device: None)
        self.metrics = DriftMetrics()
        self._reports: dict[str, DriftReport] = {}
        self._link_labels: dict[str, set[tuple[str, str]]] = {}
        self._lock = threading.Lock()

    def reports(self) -> dict[str, DriftReport]:
        with self._lock:
            return dict(self._reports)

    def report(self, device: str) -> DriftReport | None:
        with self._lock:
            return self._reports.get(device)

    def check_device(self, device: str) -> DriftReport:
        link_map: dict[str, str] = {}
        try:
            with connect(device, self.inventory, self.creds, self._transport_for(device)) as c:
                running = c.running_config()
            try:
                link_map = {i: e.peer_address for i, e in links(device, running).items()}
            except LinkError:
                link_map = {}
            with open_repo() as repo:  # fresh each time: sees tags moved by bless
                sha = lkg_commit(device, repo)
                good = lkg_config(device, repo)
        except (LKGError, SRLError) as exc:
            return DriftReport(
                device=device,
                checked_at=utcnow(),
                ok=False,
                drift=False,
                paths=[],
                error=str(exc),
                links=link_map,
            )
        # A netheal drain is intended, not drift: mask it, or ConfigDrift would roll it back.
        good_m, running_m = mask_drains(good, running)
        paths = diff(good_m, running_m)
        try:
            drained = drained_neighbors(running)
        except LinkError:
            drained = []
        return DriftReport(
            device=device,
            checked_at=utcnow(),
            ok=True,
            drift=bool(paths),
            paths=paths,
            lkg_commit=sha,
            links=link_map,
            drained=drained,
        )

    def _set_links(self, device: str, link_map: dict[str, str]) -> None:
        current = set(link_map.items())
        for interface, peer in self._link_labels.get(device, set()) - current:
            self.metrics.link.remove(device, interface, peer)
        for interface, peer in current:
            self.metrics.link.labels(device=device, interface=interface, peer=peer).set(1)
        self._link_labels[device] = current

    def check_all(self) -> None:
        for device in sorted(self.inventory.devices):
            report = self.check_device(device)
            previous = self.report(device)
            with self._lock:
                self._reports[device] = report
            m = self.metrics
            m.success.labels(device=device).set(1 if report.ok else 0)
            if report.links or report.ok:
                self._set_links(device, report.links)
            if report.ok:
                # A failed check keeps the last known drift value rather than reporting 0.
                m.drift.labels(device=device, source=SOURCE).set(1 if report.drift else 0)
                m.paths.labels(device=device).set(len(report.paths))
            if report.error and (previous is None or previous.error != report.error):
                log.warning("%s: drift check failed: %s", device, report.error)
            elif report.drift and (previous is None or previous.paths != report.paths):
                log.warning("%s: drift from lkg: %s", device, ", ".join(report.paths))
            elif not report.drift and previous is not None and previous.drift:
                log.info("%s: back in line with lkg", device)
        self.metrics.timestamp.set(time.time())

    def run_forever(self, interval_s: float, stop: threading.Event) -> None:
        while not stop.is_set():
            started = time.monotonic()
            try:
                self.check_all()
            except Exception:  # keep the loop alive; the timestamp gauge goes stale
                log.exception("drift check cycle failed")
            stop.wait(max(0.0, interval_s - (time.monotonic() - started)))


def create_app(
    checker: DriftChecker | None = None,
    interval_s: float | None = None,
    start_loop: bool = True,
) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    checker = checker or DriftChecker(Inventory.load(), SRLCredentials.load())
    interval = interval_s or float(os.environ.get("NETHEAL_DRIFT_INTERVAL", DEFAULT_INTERVAL_S))
    stop = threading.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        thread = None
        if start_loop:
            thread = threading.Thread(
                target=checker.run_forever, args=(interval, stop), name="drift", daemon=True
            )
            thread.start()
            log.info(
                "checking %s every %.0fs", ", ".join(sorted(checker.inventory.devices)), interval
            )
        yield
        stop.set()
        if thread is not None:
            thread.join(timeout=interval + 5)

    app = FastAPI(title="netheal-drift", version="0.1.0", lifespan=lifespan)
    app.state.checker = checker

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(checker.metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/drift")
    def all_reports() -> dict[str, DriftReport]:
        return checker.reports()

    @app.get("/drift/{device}")
    def one_report(device: str) -> DriftReport:
        report = checker.report(device)
        if report is None:
            raise HTTPException(404, f"no drift report for {device!r} yet")
        return report

    return app
