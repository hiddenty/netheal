"""Append-only JSONL audit writer: one line per decision, fsynced."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

type Decision = Literal["dry_run", "refused", "ignored", "success", "failed"]


class AuditRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    ts: datetime
    fingerprint: str
    alertname: str
    labels: dict[str, str]
    runbook: str | None
    device: str | None
    dry_run: bool
    decision: Decision
    reason: str
    plan: dict[str, Any] | None = None
    alert_starts_at: datetime
    received_at: datetime
    action_started_at: datetime | None = None
    action_done_at: datetime | None = None
    verified_at: datetime | None = None
    verify: Literal["ok", "failed"] | None = None
    timings_ms: dict[str, int] | None = None
    facts: dict[str, Any] | None = None


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def find_last(self, match: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
        """Newest line for which match(line) is true (lines that do not parse are skipped)."""
        if not self.path.is_file():
            return None
        with self._lock:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        for raw in reversed(lines):
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if isinstance(line, dict) and match(line):
                return line
        return None

    def write(self, record: AuditRecord) -> None:
        line = record.model_dump_json() + "\n"
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
