"""Action contract: plan, pre-check, act, verify. Targets come from alert labels only."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar, Literal

import httpx
from pydantic import BaseModel, ConfigDict

from netheal.drivers.srl import Inventory, SRLClient, SRLCredentials, connect
from netheal.links import link_key

type Outcome = Literal["dry_run", "success", "failed", "noop", "refused"]
type VerifyResult = Literal["ok", "failed"]


def utcnow() -> datetime:
    return datetime.now(UTC)


class Target(BaseModel):
    model_config = ConfigDict(frozen=True)

    device: str
    interface: str | None = None
    peer: str | None = None

    @property
    def key(self) -> str:
        """What a guard cooldown applies to: srl1, srl1/ethernet-1/1, srl1/10.1.12.1."""
        return "/".join(p for p in (self.device, self.interface or self.peer) if p)

    @property
    def link(self) -> str | None:
        """The link a link alert is about, the same from both ends (10.1.12.0/31)."""
        return link_key(self.peer) if self.interface and self.peer else None

    @classmethod
    def from_labels(cls, labels: dict[str, str]) -> Target:
        return cls(
            device=labels["device"],
            interface=labels.get("interface") or None,
            peer=labels.get("peer") or None,
        )


class Plan(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: str
    target: Target
    pre_check: list[str]
    act: list[str]
    verify: list[str]
    undo: list[str]


class ActionResult(BaseModel):
    """What happened. `noop`: pre-check found nothing to do; `refused`: pre-check said no
    (e.g. blast radius). In both cases the device was not touched."""

    model_config = ConfigDict(frozen=True)

    plan: Plan
    dry_run: bool
    outcome: Outcome
    reason: str
    verify: VerifyResult | None = None
    started_at: datetime
    done_at: datetime
    verified_at: datetime | None = None
    timings_ms: dict[str, int] = {}
    # Action-specific evidence for the audit line (lkg commit, changed paths ...).
    # Never config text or secrets.
    facts: dict[str, Any] = {}


@dataclass(frozen=True)
class ActionContext:
    """Everything a live action needs to reach devices. Injectable for tests."""

    inventory: Inventory
    creds: SRLCredentials
    transport_for: Callable[[str], httpx.BaseTransport | None] = lambda _device: None
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    verify_interval_s: float = 2.0
    verify_timeout_s: float = 30.0  # rollback
    drain_verify_timeout_s: float = 60.0  # drain / undrain
    # (device, interface) -> pre-incident out rate in bit/s (netheal.prom), None = unknown
    baseline_bps: Callable[[str, str], float | None] = lambda _device, _interface: None

    def connect(self, device: str) -> SRLClient:
        return connect(device, self.inventory, self.creds, self.transport_for(device))


class Action(ABC):
    name: ClassVar[str]
    # True once the action has device steps (pre-check, act, verify). The guard refuses
    # a live run of an action without them.
    live: ClassVar[bool] = False

    @abstractmethod
    def plan(self, target: Target) -> Plan:
        """Describe the change. Pure: no device access."""

    def execute(self, target: Target, ctx: ActionContext) -> ActionResult:
        """Live run: pre-check, act, verify."""
        raise NotImplementedError(f"{self.name}: live run not implemented")

    def run(self, target: Target, dry_run: bool, ctx: ActionContext | None = None) -> ActionResult:
        if not dry_run:
            if ctx is None:
                raise ValueError(f"{self.name}: a live run needs an ActionContext")
            return self.execute(target, ctx)
        started = utcnow()
        return ActionResult(
            plan=self.plan(target),
            dry_run=True,
            outcome="dry_run",
            reason="dry run: plan only, device not touched",
            started_at=started,
            done_at=utcnow(),
        )
