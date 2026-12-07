"""Guardrails, checked before every action: pause, circuit breaker, rate limit, cooldown,
live-capable, dry run. State lives in SQLite so a restart keeps it.

Order of checks in admit(); the first that says no is the audit reason:
  1. pause         POST /pause (persisted) or a PAUSE file in the repo root -> "paused"
  2. circuit       open -> "circuit_open: <why it opened>"
  3. same link    link alerts: the far end of a link acted on within the cooldown is the
                   same incident -> ignored "same link already acted on from ..."
  4. rate limit    live runs: an attempt with no token left opens the circuit ->
                   "circuit_open: rate limit ..." (before the cooldown, so an alert storm
                   trips it even where a cooldown would also have said no)
  5. cooldown      per (runbook, target key) -> "cooldown: Ns left"
  6. live-capable  a live run of an action without device steps -> refused
Allowed: the cooldown starts, and a live run spends a token.

Token bucket: `rate_limit_actions` tokens; a spent token comes back `rate_limit_per_s`
after it was spent. So at most 3 live actions in any 15 min window.
The circuit also opens after `circuit_max_failed` failed live actions in a row
(record_outcome). resume() closes it, clears the failure streak, refills the bucket and
lifts the API pause; a PAUSE file stays in force until it is removed.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from netheal.router import GuardConfig, RunbookSpec

CIRCUIT_OPEN = "circuit_open"


class Verdict(BaseModel):
    model_config = ConfigDict(frozen=True)

    allowed: bool
    dry_run: bool
    reason: str
    ignored: bool = False  # not a refusal: the same incident is already handled


class GuardState(BaseModel):
    """Snapshot for /healthz and /metrics."""

    model_config = ConfigDict(frozen=True)

    paused: bool
    pause_file: bool
    circuit_open: bool
    circuit_reason: str | None
    failed_in_a_row: int
    tokens: int


_SCHEMA = """
CREATE TABLE IF NOT EXISTS cooldown (
    runbook TEXT NOT NULL, target TEXT NOT NULL, at REAL NOT NULL,
    PRIMARY KEY (runbook, target)
);
CREATE TABLE IF NOT EXISTS incident (
    runbook TEXT NOT NULL, link TEXT NOT NULL, target TEXT NOT NULL, at REAL NOT NULL,
    PRIMARY KEY (runbook, link)
);
CREATE TABLE IF NOT EXISTS spent (at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Guard:
    """Thread-safe: one lock and one SQLite transaction around every operation.

    Times are wall clock (time.time), so cooldowns and the bucket survive a restart.
    """

    def __init__(
        self,
        global_dry_run: bool,
        state_path: Path | str = ":memory:",
        config: GuardConfig | None = None,
        pause_file: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.global_dry_run = global_dry_run
        self.config = config or GuardConfig()
        self.pause_file = pause_file
        self._clock = clock
        self._lock = threading.Lock()
        if str(state_path) != ":memory:":
            Path(state_path).parent.mkdir(parents=True, exist_ok=True)
        # Default rollback journal, not WAL: WAL's shared memory is unreliable on the
        # Windows-backed bind mount the lab uses. One process writes; that is enough.
        self._db = sqlite3.connect(str(state_path), check_same_thread=False, isolation_level=None)
        self._db.executescript(_SCHEMA)

    # --- storage (inside _tx) ---------------------------------------------------------

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    @staticmethod
    def _get(db: sqlite3.Connection, name: str, default: str = "") -> str:
        row = db.execute("SELECT value FROM state WHERE name = ?", (name,)).fetchone()
        return str(row[0]) if row else default

    @staticmethod
    def _set(db: sqlite3.Connection, name: str, value: object) -> None:
        db.execute(
            "INSERT INTO state (name, value) VALUES (?, ?)"
            " ON CONFLICT(name) DO UPDATE SET value = excluded.value",
            (name, str(value)),
        )

    def _tokens(self, db: sqlite3.Connection) -> int:
        since = self._clock() - self.config.rate_limit_per_s
        db.execute("DELETE FROM spent WHERE at <= ?", (since,))
        (used,) = db.execute("SELECT COUNT(*) FROM spent").fetchone()
        return max(0, self.config.rate_limit_actions - int(used))

    def _open(self, db: sqlite3.Connection, why: str) -> None:
        self._set(db, "circuit_open", 1)
        self._set(db, "circuit_reason", why)
        self._set(db, "circuit_opened_at", self._clock())

    def _pause_file(self) -> bool:
        return self.pause_file is not None and self.pause_file.exists()

    # --- pause / resume / state -------------------------------------------------------

    @property
    def paused(self) -> bool:
        return self.state().paused

    def pause(self) -> None:
        with self._tx() as db:
            self._set(db, "paused", 1)

    def resume(self) -> None:
        """Operator: lift the API pause, close the circuit, clear the failure streak,
        refill the bucket. A PAUSE file stays in force until it is removed."""
        with self._tx() as db:
            self._set(db, "paused", 0)
            self._set(db, "circuit_open", 0)
            self._set(db, "circuit_reason", "")
            self._set(db, "failed_in_a_row", 0)
            db.execute("DELETE FROM spent")

    def state(self) -> GuardState:
        with self._tx() as db:
            return GuardState(
                paused=self._get(db, "paused") == "1" or self._pause_file(),
                pause_file=self._pause_file(),
                circuit_open=self._get(db, "circuit_open") == "1",
                circuit_reason=self._get(db, "circuit_reason") or None,
                failed_in_a_row=int(self._get(db, "failed_in_a_row", "0")),
                tokens=self._tokens(db),
            )

    # --- the check ----------------------------------------------------------------------

    def admit(
        self,
        runbook: str,
        target: str,
        spec: RunbookSpec,
        live_capable: bool = False,
        rate_limited: bool = True,
        link: str | None = None,
    ) -> Verdict:
        """Check every guardrail; on allow, start the cooldown and (live runs) spend a token.

        target: the cooldown key, Target.key (srl1, or srl1/ethernet-1/1 for a link).
        live_capable: the action has device steps; a live run of one without is refused,
        never silently turned into a dry run.
        rate_limited: False for operator actions (undrain): no token, no cooldown. Pause
        and an open circuit still refuse them.
        link: Target.link for link alerts. Both ends of a flapping link alert; the second
        is the same incident, so it is ignored before it can spend (or miss) a token.
        """
        dry_run = self.global_dry_run or spec.dry_run
        with self._tx() as db:

            def no(reason: str, dry: bool = dry_run) -> Verdict:
                return Verdict(allowed=False, dry_run=dry, reason=reason)

            if self._get(db, "paused") == "1":
                return no("paused")
            if self._pause_file():
                return no("paused: PAUSE file")
            if self._get(db, "circuit_open") == "1":
                return no(f"{CIRCUIT_OPEN}: {self._get(db, 'circuit_reason')}")
            if rate_limited and link:
                row = db.execute(
                    "SELECT target, at FROM incident WHERE runbook = ? AND link = ?",
                    (runbook, link),
                ).fetchone()
                if row is not None and row[0] != target:
                    age = self._clock() - float(row[1])
                    if age < spec.cooldown_s:
                        return Verdict(
                            allowed=False,
                            dry_run=dry_run,
                            ignored=True,
                            reason=f"same link already acted on from {row[0]} {age:.0f}s ago",
                        )
            if rate_limited and not dry_run and self._tokens(db) < 1:
                cfg = self.config
                why = (
                    f"rate limit: {cfg.rate_limit_actions + 1}th action inside"
                    f" {cfg.rate_limit_per_s}s"
                )
                self._open(db, why)
                return no(f"{CIRCUIT_OPEN}: {why}")
            if rate_limited:
                row = db.execute(
                    "SELECT at FROM cooldown WHERE runbook = ? AND target = ?", (runbook, target)
                ).fetchone()
                if row is not None:
                    left = spec.cooldown_s - (self._clock() - float(row[0]))
                    if left > 0:
                        return no(f"cooldown: {left:.0f}s left")
            if not dry_run and not live_capable:
                return no(f"live run not implemented for {runbook}", dry=False)

            now = self._clock()
            if rate_limited:
                # Dry runs start the cooldown too, so they rehearse it.
                db.execute(
                    "INSERT INTO cooldown (runbook, target, at) VALUES (?, ?, ?)"
                    " ON CONFLICT(runbook, target) DO UPDATE SET at = excluded.at",
                    (runbook, target, now),
                )
                if link:
                    db.execute(
                        "INSERT INTO incident (runbook, link, target, at) VALUES (?, ?, ?, ?)"
                        " ON CONFLICT(runbook, link) DO UPDATE SET target = excluded.target,"
                        " at = excluded.at",
                        (runbook, link, target, now),
                    )
                if not dry_run:
                    db.execute("INSERT INTO spent (at) VALUES (?)", (now,))
        return Verdict(allowed=True, dry_run=dry_run, reason="dry run" if dry_run else "allowed")

    def release(self, runbook: str, target: str, dry_run: bool) -> None:
        """Undo admit(): the pre-check refused or found nothing to do, device untouched.
        Otherwise a refusal (blast radius) would hide the next real occurrence, and a
        burst of no-ops would empty the bucket."""
        with self._tx() as db:
            db.execute("DELETE FROM cooldown WHERE runbook = ? AND target = ?", (runbook, target))
            db.execute("DELETE FROM incident WHERE runbook = ? AND target = ?", (runbook, target))
            if not dry_run:
                db.execute(
                    "DELETE FROM spent WHERE rowid = (SELECT rowid FROM spent ORDER BY at DESC"
                    " LIMIT 1)"
                )

    def clear_link(self, runbook: str, link: str, targets: tuple[str, ...] = ()) -> None:
        """An operator restored the link (undrain): the incident is over. Drops the link's
        incident and the cooldown of the end that acted (and of `targets`), so a later
        flap is handled as a new incident."""
        with self._tx() as db:
            row = db.execute(
                "SELECT target FROM incident WHERE runbook = ? AND link = ?", (runbook, link)
            ).fetchone()
            db.execute("DELETE FROM incident WHERE runbook = ? AND link = ?", (runbook, link))
            for t in {*targets, *([str(row[0])] if row else [])}:
                db.execute("DELETE FROM cooldown WHERE runbook = ? AND target = ?", (runbook, t))

    def record_outcome(self, failed: bool) -> None:
        """After a live action that touched (or tried to touch) a device.
        `circuit_max_failed` failures in a row open the circuit; a success resets the
        streak."""
        with self._tx() as db:
            streak = int(self._get(db, "failed_in_a_row", "0")) + 1 if failed else 0
            self._set(db, "failed_in_a_row", streak)
            if streak >= self.config.circuit_max_failed:
                self._open(db, f"{streak} failed actions in a row")
