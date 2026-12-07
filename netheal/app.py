"""FastAPI receiver: POST /alerts, /undrain, /pause, /resume; GET /healthz, /metrics.

Run: uvicorn --factory netheal.app:create_app --host 0.0.0.0 --port 9700
"""

from __future__ import annotations

import logging
import os
import secrets
import threading
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Response, status
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    generate_latest,
)
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from netheal.actions import ACTIONS, Action, Target, Undrain
from netheal.actions.base import ActionContext, utcnow
from netheal.audit import AuditLog, AuditRecord, Decision
from netheal.drivers.srl import DEFAULT_INVENTORY, Inventory, SRLCredentials
from netheal.guard import Guard
from netheal.models import Alert, AlertmanagerPayload
from netheal.prom import baseline_bps
from netheal.router import Router, RunbookSpec, load_config

log = logging.getLogger("netheal")


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    token: SecretStr = Field(min_length=1)
    dry_run: bool = True
    audit_path: Path = Path("audit/actions.jsonl")
    runbooks_path: Path = Path("runbooks.yml")
    inventory_path: Path = DEFAULT_INVENTORY
    prom_url: str | None = None  # netpulse Prometheus, for drain traffic baselines
    # Guard state (cooldowns, bucket, circuit, pause). None = in memory, lost on restart;
    # the container sets NETHEAL_STATE_PATH so a restart keeps it.
    state_path: Path | None = None
    # A file whose existence pauses every action (the repo root's PAUSE in the container).
    pause_file: Path | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        values: dict[str, str] = {"token": env.get("NETHEAL_TOKEN", "")}
        for key, field in (
            ("NETHEAL_DRY_RUN", "dry_run"),
            ("NETHEAL_AUDIT_PATH", "audit_path"),
            ("NETHEAL_RUNBOOKS", "runbooks_path"),
            ("NETHEAL_INVENTORY", "inventory_path"),
            ("NETHEAL_PROM_URL", "prom_url"),
            ("NETHEAL_STATE_PATH", "state_path"),
            ("NETHEAL_PAUSE_FILE", "pause_file"),
        ):
            if env.get(key):
                values[field] = env[key]
        return cls.model_validate(values)


class Metrics:
    def __init__(self, guard: Guard) -> None:
        self.registry = CollectorRegistry()
        # Read from the guard's state on every scrape, so they are right after a restart.
        Gauge(
            "netheal_circuit_open",
            "1 while the circuit breaker is open: every action is refused until netheal resume.",
            registry=self.registry,
        ).set_function(lambda: float(guard.state().circuit_open))
        Gauge(
            "netheal_paused",
            "1 while actions are paused (POST /pause or a PAUSE file).",
            registry=self.registry,
        ).set_function(lambda: float(guard.state().paused))
        Gauge(
            "netheal_rate_limit_tokens",
            "Live actions left in the token bucket (a spent token returns 900 s later).",
            registry=self.registry,
        ).set_function(lambda: guard.state().tokens)
        self.alerts_received = Counter(
            "netheal_alerts_received",
            "Alerts received from Alertmanager.",
            ["alertname"],
            registry=self.registry,
        )
        self.actions = Counter(
            "netheal_actions",
            "Decisions taken per alert, by runbook, device and outcome.",
            ["runbook", "device", "outcome"],
            registry=self.registry,
        )


class Netheal:
    """Alert -> router -> guard -> action -> audit. One audit line per alert."""

    def __init__(self, settings: Settings, ctx: ActionContext | None = None) -> None:
        self.settings = settings
        self._ctx = ctx
        config = load_config(settings.runbooks_path)
        self.router = Router(config.runbooks)
        self.guard = Guard(
            global_dry_run=settings.dry_run,
            state_path=settings.state_path or ":memory:",
            config=config.guard,
            pause_file=settings.pause_file,
        )
        self.audit = AuditLog(settings.audit_path)
        self.metrics = Metrics(self.guard)
        # Router and guard state is shared; background tasks run in a thread pool.
        self._lock = threading.Lock()

    def context(self) -> ActionContext:
        """Device access for live actions, built on first use (dry runs never need it)."""
        if self._ctx is None:
            url = self.settings.prom_url
            self._ctx = ActionContext(
                inventory=Inventory.load(self.settings.inventory_path),
                creds=SRLCredentials.load(),
                baseline_bps=baseline_bps(url) if url else lambda _d, _i: None,
            )
        return self._ctx

    def handle(self, alert: Alert, received_at: datetime) -> None:
        with self._lock:
            try:
                record = self._decide(alert, received_at)
            except Exception as exc:  # every alert gets an audit line, even on a bug
                log.exception("handling %s failed", alert.fingerprint)
                record = self._record(
                    alert, received_at, "failed", f"{type(exc).__name__}: {exc}", None, None
                )
            self._finish(record)

    def undrain(self, device: str, interface: str) -> AuditRecord:
        """Operator undrain (netheal undrain / POST /undrain): guard, action, one audit line."""
        now = utcnow()
        alert = Alert(
            status="firing",
            labels={"alertname": MANUAL_UNDRAIN, "device": device, "interface": interface},
            startsAt=now,
            fingerprint="manual",
        )
        with self._lock:
            try:
                record = self._run(
                    alert, now, "undrain", UNDRAIN_SPEC, Undrain(self._saved), operator=True
                )
            except Exception as exc:
                log.exception("undrain %s %s failed", device, interface)
                record = self._record(
                    alert, now, "failed", f"{type(exc).__name__}: {exc}", "undrain", None
                )
            self._finish(record)
        return record

    def _saved(self, device: str, peer: str) -> dict[str, Any] | None:
        """saved_policies of the last successful drain of (device, peer), from the audit log."""
        line = self.audit.find_last(
            lambda r: (
                r.get("runbook") == "drain"
                and r.get("decision") == "success"
                and r.get("device") == device
                and (r.get("facts") or {}).get("peer") == peer
            )
        )
        saved = (line or {}).get("facts", {}).get("saved_policies")
        return saved if isinstance(saved, dict) else None

    def _finish(self, record: AuditRecord) -> None:
        self.audit.write(record)
        self.metrics.actions.labels(
            runbook=record.runbook or "none",
            device=record.device or "",
            outcome=record.decision,
        ).inc()
        log.info(
            "%s %s %s -> %s (%s)",
            record.alertname,
            record.device,
            record.runbook,
            record.decision,
            record.reason,
        )

    def _record(
        self,
        alert: Alert,
        received_at: datetime,
        decision: Decision,
        reason: str,
        runbook: str | None,
        dry_run: bool | None,
    ) -> AuditRecord:
        return AuditRecord(
            ts=utcnow(),
            fingerprint=alert.fingerprint,
            alertname=alert.alertname,
            labels=alert.labels,
            runbook=runbook,
            device=alert.labels.get("device") or None,
            dry_run=self.settings.dry_run if dry_run is None else dry_run,
            decision=decision,
            reason=reason,
            alert_starts_at=alert.starts_at,
            received_at=received_at,
        )

    def _decide(self, alert: Alert, received_at: datetime) -> AuditRecord:
        route = self.router.route(alert)
        if route.decision != "route" or route.spec is None or route.runbook is None:
            decision: Decision = "refused" if route.decision == "refused" else "ignored"
            return self._record(alert, received_at, decision, route.reason, route.runbook, None)

        return self._run(alert, received_at, route.runbook, route.spec, ACTIONS[route.runbook])

    def _run(
        self,
        alert: Alert,
        received_at: datetime,
        runbook: str,
        spec: RunbookSpec,
        action: Action,
        operator: bool = False,
    ) -> AuditRecord:
        """operator: an action a person asked for (undrain). Pause and the open circuit
        still refuse it; it takes no token, has no cooldown and does not count failures."""
        target = Target.from_labels(alert.labels)
        # Cooldown per target (device, or device + interface for a link), so draining one
        # link does not hide a second link's alert from the blast-radius check.
        # admit() starts the cooldown and takes a token before the action, so a failed or
        # crashed run still counts.
        verdict = self.guard.admit(
            runbook, target.key, spec, action.live, rate_limited=not operator, link=target.link
        )
        if not verdict.allowed:
            decision: Decision = "ignored" if verdict.ignored else "refused"
            return self._record(
                alert, received_at, decision, verdict.reason, runbook, verdict.dry_run
            )

        ctx = None if verdict.dry_run else self.context()
        counts = not operator and not verdict.dry_run
        try:
            result = action.run(target, dry_run=verdict.dry_run, ctx=ctx)
        except Exception:
            if counts:
                self.guard.record_outcome(failed=True)
            raise
        if result.outcome in ("refused", "noop"):
            # The pre-check left the device untouched: no cooldown, token back.
            if not operator:
                self.guard.release(runbook, target.key, verdict.dry_run)
        elif counts:
            self.guard.record_outcome(failed=result.outcome == "failed")
        link = result.facts.get("link")
        if operator and result.outcome == "success" and isinstance(link, str):
            # Undrain restored the link: its drain incident and cooldown are over.
            self.guard.clear_link("drain", link, (target.key,))
        base = self._record(
            alert,
            received_at,
            OUTCOME_DECISION[result.outcome],
            result.reason,
            runbook,
            verdict.dry_run,
        )
        timings = dict(result.timings_ms)
        if result.verified_at is not None:
            timings["received_to_verified_ms"] = _ms(received_at, result.verified_at)
        return base.model_copy(
            update={
                "plan": result.plan.model_dump(mode="json"),
                "action_started_at": result.started_at,
                "action_done_at": result.done_at,
                "verified_at": result.verified_at,
                "verify": result.verify,
                "timings_ms": timings or None,
                "facts": result.facts or None,
            }
        )


OUTCOME_DECISION: dict[str, Decision] = {
    "dry_run": "dry_run",
    "success": "success",
    "failed": "failed",
    "noop": "ignored",  # pre-check found nothing to do
    "refused": "refused",  # pre-check said no (blast radius ...)
}

MANUAL_UNDRAIN = "netheal undrain"
UNDRAIN_SPEC = RunbookSpec(
    action="undrain", dry_run=False, cooldown_s=0, required_labels=("device", "interface")
)


class UndrainRequest(BaseModel):
    device: str = Field(min_length=1)
    interface: str = Field(min_length=1)


def _ms(start: datetime, end: datetime) -> int:
    return round((end - start).total_seconds() * 1000)


def create_app(settings: Settings | None = None, ctx: ActionContext | None = None) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = settings or Settings.from_env()
    service = Netheal(settings, ctx)
    app = FastAPI(title="netheal", version="0.1.0")
    app.state.netheal = service

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        expected = f"Bearer {settings.token.get_secret_value()}"
        if authorization is None or not secrets.compare_digest(
            authorization.encode(), expected.encode()
        ):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "invalid or missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    authed = [Depends(require_token)]

    @app.post("/alerts", status_code=status.HTTP_202_ACCEPTED, dependencies=authed)
    def post_alerts(payload: AlertmanagerPayload, background: BackgroundTasks) -> dict[str, int]:
        received_at = utcnow()
        for alert in payload.alerts:
            service.metrics.alerts_received.labels(alertname=alert.alertname).inc()
            background.add_task(service.handle, alert, received_at)
        return {"accepted": len(payload.alerts)}

    @app.post("/pause", dependencies=authed)
    def pause() -> dict[str, bool]:
        service.guard.pause()
        log.warning("paused: every action is refused until /resume")
        return {"paused": True}

    @app.post("/undrain", dependencies=authed)
    def undrain(req: UndrainRequest) -> AuditRecord:
        """Synchronous: the operator waits for pre-check, act and verify (up to ~60 s)."""
        return service.undrain(req.device, req.interface)

    @app.post("/resume", dependencies=authed)
    def resume() -> dict[str, bool]:
        """Lift the API pause and close the circuit (netheal resume)."""
        before = service.guard.state()
        service.guard.resume()
        log.warning(
            "resumed: circuit closed (was %s), bucket refilled",
            f"open: {before.circuit_reason}" if before.circuit_open else "closed",
        )
        after = service.guard.state()
        return {"paused": after.paused, "circuit_open": after.circuit_open}

    @app.get("/healthz")
    def healthz() -> dict[str, bool | str]:
        st = service.guard.state()
        return {
            "status": "ok",
            "paused": st.paused,
            "circuit_open": st.circuit_open,
            "dry_run": settings.dry_run,
        }

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(service.metrics.registry), media_type=CONTENT_TYPE_LATEST)

    return app
