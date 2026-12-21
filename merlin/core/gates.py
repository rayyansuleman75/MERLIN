"""Blocking HITL gate interface and SQLite queue (GATE-01, Doc 1 §6.7, INV-4)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from merlin.core.dsl.models import GateKind

GateOutcome = Literal["approve", "edit", "abort"]

_GATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS gate_queue (
    gate_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    kind TEXT NOT NULL CHECK (kind IN ('G1', 'G2', 'G3', 'G4', 'G5')),
    status TEXT NOT NULL CHECK (status IN ('GATE_WAIT', 'DECIDED')),
    evidence_json TEXT NOT NULL,
    created_ts_utc TEXT NOT NULL,
    outcome TEXT CHECK (outcome IN ('approve', 'edit', 'abort')),
    decided_by TEXT,
    channel TEXT,
    decided_ts_utc TEXT,
    edited_action_json TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_gate_status ON gate_queue (status, created_ts_utc);
"""


class GateError(Exception):
    """Base error for HITL gate queue operations."""


class GateNotFoundError(GateError):
    """Raised when referencing an unknown gate_id."""


class GateAlreadyDecidedError(GateError):
    """Raised when submitting a second decision for an already-resolved gate."""


class EvidencePack(BaseModel):
    """Structured evidence presented to the human operator before gate approval."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    compact_state: str = ""
    intended_action: str = Field(min_length=1)
    diff_summary: str = ""
    screenshot_path: str | None = None
    candidates: tuple[dict[str, Any], ...] = ()
    manifest: dict[str, Any] | None = None
    reason: str = ""


class GateRequest(BaseModel):
    """Gate entry parked in GATE_WAIT until a human submits an explicit decision."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    gate_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    step_index: int = Field(ge=0)
    kind: GateKind
    evidence: EvidencePack
    created_ts_utc: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class GateDecision(BaseModel):
    """Explicit operator decision releasing a parked gate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    gate_id: str = Field(min_length=1)
    outcome: GateOutcome
    decided_by: str = Field(min_length=1)
    channel: str = Field(min_length=1)
    decided_ts_utc: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    edited_action: dict[str, Any] | None = None
    note: str = ""


class GateRecord(BaseModel):
    """Full stored gate row combining request and optional decision."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request: GateRequest
    status: Literal["GATE_WAIT", "DECIDED"]
    decision: GateDecision | None = None


AuditGateHook = Callable[[GateRequest, GateDecision], None]


class GateQueue:
    """Transport-agnostic HITL queue that blocks indefinitely (zero auto-timeout, INV-4)."""

    def __init__(
        self,
        db_path: Path,
        *,
        on_decision: AuditGateHook | None = None,
    ) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._on_decision = on_decision
        self._waiters: dict[str, asyncio.Event] = {}
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_GATE_SCHEMA_SQL)

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _row_to_record(self, row: tuple[Any, ...]) -> GateRecord:
        evidence = EvidencePack.model_validate_json(str(row[5]))
        request = GateRequest(
            gate_id=str(row[0]),
            run_id=str(row[1]),
            step_index=int(row[2]),
            kind=row[3],
            evidence=evidence,
            created_ts_utc=str(row[6]),
        )
        decision: GateDecision | None = None
        if row[7] is not None:
            edited = json.loads(str(row[11])) if row[11] is not None else None
            decision = GateDecision(
                gate_id=str(row[0]),
                outcome=row[7],
                decided_by=str(row[8]),
                channel=str(row[9]),
                decided_ts_utc=str(row[10]),
                edited_action=edited,
                note=str(row[12] or ""),
            )
        status: Literal["GATE_WAIT", "DECIDED"] = "DECIDED" if row[4] == "DECIDED" else "GATE_WAIT"
        return GateRecord(request=request, status=status, decision=decision)

    def open_gate(self, request: GateRequest) -> GateRecord:
        """Persist a new gate in GATE_WAIT and register an indefinite waiter event."""
        evidence_json = request.evidence.model_dump_json()
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO gate_queue (
                    gate_id, run_id, step_index, kind, status, evidence_json, created_ts_utc
                ) VALUES (?, ?, ?, ?, 'GATE_WAIT', ?, ?)
                """,
                (
                    request.gate_id,
                    request.run_id,
                    request.step_index,
                    request.kind,
                    evidence_json,
                    request.created_ts_utc,
                ),
            )
        self._waiters.setdefault(request.gate_id, asyncio.Event())
        return GateRecord(request=request, status="GATE_WAIT", decision=None)

    def get_gate(self, gate_id: str) -> GateRecord:
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT gate_id, run_id, step_index, kind, status, evidence_json,
                       created_ts_utc, outcome, decided_by, channel, decided_ts_utc,
                       edited_action_json, note
                FROM gate_queue WHERE gate_id = ?
                """,
                (gate_id,),
            ).fetchone()
        if row is None:
            raise GateNotFoundError(f"Gate not found: {gate_id!r}")
        return self._row_to_record(row)

    def list_pending(self) -> list[GateRecord]:
        """Return all gates currently parked in GATE_WAIT ordered oldest-first."""
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT gate_id, run_id, step_index, kind, status, evidence_json,
                       created_ts_utc, outcome, decided_by, channel, decided_ts_utc,
                       edited_action_json, note
                FROM gate_queue
                WHERE status = 'GATE_WAIT'
                ORDER BY created_ts_utc ASC, gate_id ASC
                """
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def submit_decision(self, decision: GateDecision) -> GateRecord:
        """Record an explicit operator decision and release any awaiting coroutine."""
        edited_json = (
            json.dumps(decision.edited_action, sort_keys=True)
            if decision.edited_action is not None
            else None
        )
        with self._session() as conn:
            existing = conn.execute(
                "SELECT status FROM gate_queue WHERE gate_id = ?",
                (decision.gate_id,),
            ).fetchone()
            if existing is None:
                raise GateNotFoundError(f"Gate not found: {decision.gate_id!r}")
            if str(existing[0]) != "GATE_WAIT":
                raise GateAlreadyDecidedError(f"Gate already decided: {decision.gate_id!r}")

            conn.execute(
                """
                UPDATE gate_queue
                SET status = 'DECIDED',
                    outcome = ?,
                    decided_by = ?,
                    channel = ?,
                    decided_ts_utc = ?,
                    edited_action_json = ?,
                    note = ?
                WHERE gate_id = ?
                """,
                (
                    decision.outcome,
                    decision.decided_by,
                    decision.channel,
                    decision.decided_ts_utc,
                    edited_json,
                    decision.note,
                    decision.gate_id,
                ),
            )

        record = self.get_gate(decision.gate_id)
        if self._on_decision is not None and record.decision is not None:
            self._on_decision(record.request, record.decision)

        event = self._waiters.get(decision.gate_id)
        if event is not None:
            event.set()
        return record

    async def wait_for_decision(self, gate_id: str) -> GateDecision:
        """Block indefinitely until an explicit decision exists (INV-4: no timeout parameter)."""
        record = self.get_gate(gate_id)
        if record.status == "DECIDED" and record.decision is not None:
            return record.decision

        event = self._waiters.setdefault(gate_id, asyncio.Event())
        while True:
            await event.wait()
            record = self.get_gate(gate_id)
            if record.status == "DECIDED" and record.decision is not None:
                self._waiters.pop(gate_id, None)
                return record.decision
            event.clear()