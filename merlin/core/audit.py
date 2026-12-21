"""Append-only, SHA-256 hash-chained run & audit log (AUD-01, AUD-03, INV-1, INV-6)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

GENESIS_HASH = "0" * 64

_AUDIT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS audit_runs (
    run_id TEXT PRIMARY KEY,
    task_text TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    status TEXT NOT NULL,
    started_ts_utc TEXT NOT NULL,
    finished_ts_utc TEXT,
    report_json TEXT,
    cost_usd REAL NOT NULL DEFAULT 0.0 CHECK (cost_usd = 0.0)
);

CREATE TABLE IF NOT EXISTS audit_steps (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    compact_state TEXT NOT NULL,
    action_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    verify_json TEXT NOT NULL,
    irreversible INTEGER NOT NULL DEFAULT 0 CHECK (irreversible IN (0, 1)),
    gate_id TEXT,
    ts_utc TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    entry_hash TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES audit_runs(run_id)
);
CREATE INDEX IF NOT EXISTS idx_audit_steps_run ON audit_steps (run_id, seq);

CREATE TRIGGER IF NOT EXISTS trg_audit_steps_no_update
BEFORE UPDATE ON audit_steps
BEGIN
    SELECT RAISE(ABORT, 'audit_steps is append-only (INV-6)');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_steps_no_delete
BEFORE DELETE ON audit_steps
BEGIN
    SELECT RAISE(ABORT, 'audit_steps is append-only (INV-6)');
END;

CREATE TABLE IF NOT EXISTS audit_gates (
    gate_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    kind TEXT NOT NULL,
    outcome TEXT NOT NULL,
    decided_by TEXT NOT NULL,
    channel TEXT NOT NULL,
    decided_ts_utc TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (run_id) REFERENCES audit_runs(run_id)
);

CREATE TABLE IF NOT EXISTS audit_llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    request_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    role TEXT NOT NULL,
    total_tokens INTEGER NOT NULL CHECK (total_tokens >= 0),
    latency_ms REAL NOT NULL CHECK (latency_ms >= 0.0),
    cost_usd REAL NOT NULL DEFAULT 0.0 CHECK (cost_usd = 0.0),
    ts_utc TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES audit_runs(run_id)
);
"""


def _compute_step_hash(
    *,
    run_id: str,
    step_index: int,
    compact_state: str,
    action_json: str,
    result_json: str,
    verify_json: str,
    irreversible: bool,
    gate_id: str | None,
    ts_utc: str,
    prev_hash: str,
) -> str:
    payload = {
        "run_id": run_id,
        "step_index": step_index,
        "compact_state": compact_state,
        "action_json": action_json,
        "result_json": result_json,
        "verify_json": verify_json,
        "irreversible": 1 if irreversible else 0,
        "gate_id": gate_id,
        "ts_utc": ts_utc,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest_input = f"{prev_hash}|{canonical}".encode()
    return hashlib.sha256(digest_input).hexdigest()


class AuditStepRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int
    run_id: str
    step_index: int
    compact_state: str
    action_json: str
    result_json: str
    verify_json: str
    irreversible: bool
    gate_id: str | None
    ts_utc: str
    prev_hash: str
    entry_hash: str


class AuditGateRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    gate_id: str
    run_id: str
    step_index: int
    kind: str
    outcome: str
    decided_by: str
    channel: str
    decided_ts_utc: str
    evidence_json: str
    note: str


class AuditLlmCallRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    run_id: str
    step_index: int
    request_id: str
    provider: str
    model: str
    role: str
    total_tokens: int
    latency_ms: float
    cost_usd: float
    ts_utc: str


class RunRecord(BaseModel):
    """Complete auditable record for a single run (AUD-01)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    task_text: str
    plan_json: str
    status: str
    started_ts_utc: str
    finished_ts_utc: str | None
    report_json: str | None
    cost_usd: float = Field(ge=0.0, le=0.0)
    steps: tuple[AuditStepRow, ...] = ()
    gates: tuple[AuditGateRow, ...] = ()
    llm_calls: tuple[AuditLlmCallRow, ...] = ()


class RunSummary(BaseModel):
    """Compact summary row for listing recent runs (CLI-05 / DASH-01)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    task_text: str
    status: str
    started_ts_utc: str
    finished_ts_utc: str | None
    cost_usd: float = Field(ge=0.0, le=0.0)


class IntegrityReport(BaseModel):
    """Result of verifying SHA-256 hash chaining on audit_steps (INV-6)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    valid: bool
    checked_steps: int
    broken_seq: int | None = None
    reason: str = "ok"


class AuditStore:
    """SQLite append-only audit store with atomic hash chaining and INV-1 query."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_AUDIT_SCHEMA_SQL)

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _write_immediate(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def start_run(
        self,
        *,
        run_id: str,
        task_text: str,
        plan_json: str,
        status: str = "RUNNING",
    ) -> None:
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO audit_runs (run_id, task_text, plan_json, status, started_ts_utc)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, task_text, plan_json, status, ts_utc),
            )

    def finish_run(self, *, run_id: str, status: str, report_json: str) -> None:
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            cur = conn.execute(
                """
                UPDATE audit_runs
                SET status = ?, finished_ts_utc = ?, report_json = ?
                WHERE run_id = ?
                """,
                (status, ts_utc, report_json, run_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Unknown run_id: {run_id!r}")

    def append_step(
        self,
        *,
        run_id: str,
        step_index: int,
        compact_state: str,
        action_json: str,
        result_json: str,
        verify_json: str,
        irreversible: bool = False,
        gate_id: str | None = None,
    ) -> AuditStepRow:
        ts_utc = datetime.now(UTC).isoformat()
        with self._write_immediate() as conn:
            last = conn.execute(
                "SELECT entry_hash FROM audit_steps WHERE run_id = ? ORDER BY seq DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            prev_hash = str(last[0]) if last is not None else GENESIS_HASH
            entry_hash = _compute_step_hash(
                run_id=run_id,
                step_index=step_index,
                compact_state=compact_state,
                action_json=action_json,
                result_json=result_json,
                verify_json=verify_json,
                irreversible=irreversible,
                gate_id=gate_id,
                ts_utc=ts_utc,
                prev_hash=prev_hash,
            )
            cur = conn.execute(
                """
                INSERT INTO audit_steps (
                    run_id, step_index, compact_state, action_json, result_json,
                    verify_json, irreversible, gate_id, ts_utc, prev_hash, entry_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    step_index,
                    compact_state,
                    action_json,
                    result_json,
                    verify_json,
                    1 if irreversible else 0,
                    gate_id,
                    ts_utc,
                    prev_hash,
                    entry_hash,
                ),
            )
            seq = int(cur.lastrowid or 0)
        return AuditStepRow(
            seq=seq,
            run_id=run_id,
            step_index=step_index,
            compact_state=compact_state,
            action_json=action_json,
            result_json=result_json,
            verify_json=verify_json,
            irreversible=irreversible,
            gate_id=gate_id,
            ts_utc=ts_utc,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
        )

    def record_gate_decision(
        self,
        *,
        gate_id: str,
        run_id: str,
        step_index: int,
        kind: str,
        outcome: str,
        decided_by: str,
        channel: str,
        decided_ts_utc: str,
        evidence_json: str,
        note: str = "",
    ) -> None:
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO audit_gates (
                    gate_id, run_id, step_index, kind, outcome,
                    decided_by, channel, decided_ts_utc, evidence_json, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    gate_id,
                    run_id,
                    step_index,
                    kind,
                    outcome,
                    decided_by,
                    channel,
                    decided_ts_utc,
                    evidence_json,
                    note,
                ),
            )

    def record_llm_call(
        self,
        *,
        run_id: str,
        step_index: int,
        request_id: str,
        provider: str,
        model: str,
        role: str,
        total_tokens: int,
        latency_ms: float,
    ) -> None:
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO audit_llm_calls (
                    run_id, step_index, request_id, provider, model, role,
                    total_tokens, latency_ms, cost_usd, ts_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?)
                """,
                (
                    run_id,
                    step_index,
                    request_id,
                    provider,
                    model,
                    role,
                    total_tokens,
                    latency_ms,
                    ts_utc,
                ),
            )

    def get_run_record(self, run_id: str) -> RunRecord:
        with self._session() as conn:
            run_row = conn.execute(
                """
                SELECT run_id, task_text, plan_json, status, started_ts_utc,
                       finished_ts_utc, report_json, cost_usd
                FROM audit_runs WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if run_row is None:
                raise KeyError(f"Unknown run_id: {run_id!r}")

            step_rows = conn.execute(
                """
                SELECT seq, run_id, step_index, compact_state, action_json, result_json,
                       verify_json, irreversible, gate_id, ts_utc, prev_hash, entry_hash
                FROM audit_steps WHERE run_id = ? ORDER BY seq ASC
                """,
                (run_id,),
            ).fetchall()
            gate_rows = conn.execute(
                """
                SELECT gate_id, run_id, step_index, kind, outcome,
                       decided_by, channel, decided_ts_utc, evidence_json, note
                FROM audit_gates WHERE run_id = ? ORDER BY decided_ts_utc ASC
                """,
                (run_id,),
            ).fetchall()
            llm_rows = conn.execute(
                """
                SELECT id, run_id, step_index, request_id, provider, model, role,
                       total_tokens, latency_ms, cost_usd, ts_utc
                FROM audit_llm_calls WHERE run_id = ? ORDER BY id ASC
                """,
                (run_id,),
            ).fetchall()

        steps = tuple(
            AuditStepRow(
                seq=int(r[0]),
                run_id=str(r[1]),
                step_index=int(r[2]),
                compact_state=str(r[3]),
                action_json=str(r[4]),
                result_json=str(r[5]),
                verify_json=str(r[6]),
                irreversible=bool(r[7]),
                gate_id=str(r[8]) if r[8] is not None else None,
                ts_utc=str(r[9]),
                prev_hash=str(r[10]),
                entry_hash=str(r[11]),
            )
            for r in step_rows
        )
        gates = tuple(
            AuditGateRow(
                gate_id=str(r[0]),
                run_id=str(r[1]),
                step_index=int(r[2]),
                kind=str(r[3]),
                outcome=str(r[4]),
                decided_by=str(r[5]),
                channel=str(r[6]),
                decided_ts_utc=str(r[7]),
                evidence_json=str(r[8]),
                note=str(r[9]),
            )
            for r in gate_rows
        )
        llm_calls = tuple(
            AuditLlmCallRow(
                id=int(r[0]),
                run_id=str(r[1]),
                step_index=int(r[2]),
                request_id=str(r[3]),
                provider=str(r[4]),
                model=str(r[5]),
                role=str(r[6]),
                total_tokens=int(r[7]),
                latency_ms=float(r[8]),
                cost_usd=float(r[9]),
                ts_utc=str(r[10]),
            )
            for r in llm_rows
        )
        return RunRecord(
            run_id=str(run_row[0]),
            task_text=str(run_row[1]),
            plan_json=str(run_row[2]),
            status=str(run_row[3]),
            started_ts_utc=str(run_row[4]),
            finished_ts_utc=str(run_row[5]) if run_row[5] is not None else None,
            report_json=str(run_row[6]) if run_row[6] is not None else None,
            cost_usd=float(run_row[7]),
            steps=steps,
            gates=gates,
            llm_calls=llm_calls,
        )

    def verify_run_integrity(self, run_id: str) -> IntegrityReport:
        """Recompute SHA-256 chain from genesis to detect any tampering (INV-6)."""
        record = self.get_run_record(run_id)
        expected_prev = GENESIS_HASH
        for step in record.steps:
            if step.prev_hash != expected_prev:
                return IntegrityReport(
                    run_id=run_id,
                    valid=False,
                    checked_steps=len(record.steps),
                    broken_seq=step.seq,
                    reason=f"prev_hash mismatch at seq={step.seq}",
                )
            recomputed = _compute_step_hash(
                run_id=step.run_id,
                step_index=step.step_index,
                compact_state=step.compact_state,
                action_json=step.action_json,
                result_json=step.result_json,
                verify_json=step.verify_json,
                irreversible=step.irreversible,
                gate_id=step.gate_id,
                ts_utc=step.ts_utc,
                prev_hash=step.prev_hash,
            )
            if step.entry_hash != recomputed:
                return IntegrityReport(
                    run_id=run_id,
                    valid=False,
                    checked_steps=len(record.steps),
                    broken_seq=step.seq,
                    reason=f"entry_hash mismatch at seq={step.seq}",
                )
            expected_prev = step.entry_hash
        return IntegrityReport(
            run_id=run_id,
            valid=True,
            checked_steps=len(record.steps),
            broken_seq=None,
            reason="ok",
        )

    def list_runs(self, *, limit: int = 20) -> list[RunSummary]:
        """Return most recent recorded runs ordered newest-first."""
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT run_id, task_text, status, started_ts_utc, finished_ts_utc, cost_usd
                FROM audit_runs
                ORDER BY started_ts_utc DESC, rowid DESC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
        return [
            RunSummary(
                run_id=str(r[0]),
                task_text=str(r[1]),
                status=str(r[2]),
                started_ts_utc=str(r[3]),
                finished_ts_utc=str(r[4]) if r[4] is not None else None,
                cost_usd=float(r[5]),
            )
            for r in rows
        ]

    def count_ungated_irreversible(self) -> int:
        """Golden Invariant INV-1 audit query (must always equal 0)."""
        with self._session() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM audit_steps WHERE irreversible = 1 AND gate_id IS NULL"
            ).fetchone()
        return int(row[0]) if row is not None else 0