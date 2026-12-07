"""Map alerts to runbooks; dedupe by fingerprint + startsAt."""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from netheal.models import Alert

type ActionName = Literal["rollback", "drain", "notify", "undrain"]


DEFAULT_COOLDOWN_S = 600


class RunbookSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: ActionName
    dry_run: bool = True
    cooldown_s: int = Field(default=DEFAULT_COOLDOWN_S, ge=0)
    required_labels: tuple[str, ...]


class GuardConfig(BaseModel):
    """The `guard:` block of runbooks.yml (netheal/guard.py)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rate_limit_actions: int = Field(default=3, ge=1)  # token bucket size ...
    rate_limit_per_s: int = Field(default=900, ge=1)  # ... refilled in full over this period
    circuit_max_failed: int = Field(default=2, ge=1)  # failed live actions in a row


class RunbookFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    guard: GuardConfig = GuardConfig()
    runbooks: dict[str, RunbookSpec]


def load_config(path: Path) -> RunbookFile:
    return RunbookFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def load_runbooks(path: Path) -> dict[str, RunbookSpec]:
    return load_config(path).runbooks


class Route(BaseModel):
    """The router's verdict. `route` means: hand to the guard."""

    model_config = ConfigDict(frozen=True)

    decision: Literal["route", "ignored", "refused"]
    reason: str
    runbook: ActionName | None = None
    spec: RunbookSpec | None = None


class Router:
    """Not thread-safe: the caller serialises calls."""

    def __init__(self, runbooks: dict[str, RunbookSpec], max_seen: int = 10_000) -> None:
        self.runbooks = runbooks
        self._seen: OrderedDict[tuple[str, datetime], None] = OrderedDict()
        self._max_seen = max_seen

    def route(self, alert: Alert) -> Route:
        if alert.status != "firing":
            return Route(decision="ignored", reason="resolved")

        # Alertmanager re-sends a firing alert every group_interval / repeat_interval
        # with the same fingerprint and startsAt. A new occurrence gets a new startsAt.
        key = (alert.fingerprint, alert.starts_at)
        if key in self._seen:
            return Route(decision="ignored", reason="duplicate")
        self._seen[key] = None
        if len(self._seen) > self._max_seen:
            self._seen.popitem(last=False)

        spec = self.runbooks.get(alert.alertname)
        if spec is None:
            return Route(decision="ignored", reason="no runbook for alertname")

        missing = [lbl for lbl in spec.required_labels if not alert.labels.get(lbl)]
        if missing:
            return Route(
                decision="refused",
                reason=f"missing required labels: {', '.join(missing)}",
                runbook=spec.action,
                spec=spec,
            )
        return Route(decision="route", reason="matched", runbook=spec.action, spec=spec)
