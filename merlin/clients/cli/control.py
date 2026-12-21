"""Cross-process SQLite control signals and status formatting (CLI-04, KRN-03/04)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from merlin.core.audit import AuditStore
from merlin.core.gates import GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore

_CONTROL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS cli_control_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    signal TEXT NOT NULL CHECK (signal IN ('KILL')),
    reason TEXT NOT NULL,
    requested_by TEXT NOT NULL,
    ts_utc TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0 CHECK (acknowledged IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_cli_ctrl_run
    ON cli_control_signals (run_id, acknowledged, id);
"""


class ControlSignal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    run_id: str
    signal: str
    reason: str
    requested_by: str
    ts_utc: str
    acknowledged: bool


class ControlSignalStore:
    """Persists operator kill requests so `merlin kill` reaches another terminal process."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_CONTROL_SCHEMA_SQL)

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def request_kill(
        self,
        run_id: str,
        *,
        reason: str = "operator CLI kill command",
        requested_by: str = "operator",
    ) -> ControlSignal:
        ts_utc = datetime.now(UTC).isoformat()
        clean_reason = reason.strip() or "operator CLI kill command"
        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO cli_control_signals (
                    run_id, signal, reason, requested_by, ts_utc, acknowledged
                ) VALUES (?, 'KILL', ?, ?, ?, 0)
                """,
                (run_id, clean_reason, requested_by, ts_utc),
            )
            sig_id = int(cur.lastrowid or 0)
        return ControlSignal(
            id=sig_id,
            run_id=run_id,
            signal="KILL",
            reason=clean_reason,
            requested_by=requested_by,
            ts_utc=ts_utc,
            acknowledged=False,
        )

    def pending_kill(self, run_id: str) -> ControlSignal | None:
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT id, run_id, signal, reason, requested_by, ts_utc, acknowledged
                FROM cli_control_signals
                WHERE run_id = ? AND signal = 'KILL' AND acknowledged = 0
                ORDER BY id ASC LIMIT 1
                """,
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return ControlSignal(
            id=int(row[0]),
            run_id=str(row[1]),
            signal=str(row[2]),
            reason=str(row[3]),
            requested_by=str(row[4]),
            ts_utc=str(row[5]),
            acknowledged=bool(row[6]),
        )

    def acknowledge(self, signal_id: int) -> None:
        with self._session() as conn:
            conn.execute(
                "UPDATE cli_control_signals SET acknowledged = 1 WHERE id = ?",
                (signal_id,),
            )


def apply_pending_kill_signal(
    db_path: Path,
    run_id: str,
    kill_switch: KillSwitch,
) -> bool:
    """Propagate any pending SQLite KILL signal into an in-process KillSwitch."""
    if not db_path.exists():
        return False
    store = ControlSignalStore(db_path)
    sig = store.pending_kill(run_id)
    if sig is None:
        return False
    kill_switch.trigger(reason=sig.reason, source="cli_kill")
    store.acknowledge(sig.id)
    return True


def format_run_status(db_path: Path, *, run_id: str | None = None) -> str:
    """Format checkpoint state, pending gates, and kill signals for `merlin status`."""
    audit = AuditStore(db_path)
    target_id = run_id
    if target_id is None:
        recent = audit.list_runs(limit=1)
        if not recent:
            return "No runs recorded in database."
        target_id = recent[0].run_id

    record = audit.get_run_record(target_id)
    ckpt = CheckpointStore(db_path).load(target_id)
    pending_gates = [g for g in GateQueue(db_path).list_pending() if g.request.run_id == target_id]
    pending_kill = ControlSignalStore(db_path).pending_kill(target_id)

    lines = [
        f"MERLIN Run Status: {record.run_id}",
        f"  Task            : {record.task_text}",
        f"  Audit Status    : {record.status}",
        f"  Steps Logged    : {len(record.steps)}",
        f"  Pending Gates   : {len(pending_gates)}",
    ]
    if ckpt is not None:
        lines.append(
            f"  Checkpoint      : state={ckpt.state} "
            f"last_verified={ckpt.last_verified_step_index} "
            f"completed={list(ckpt.completed_steps)}"
        )
    else:
        lines.append("  Checkpoint      : none")
    if pending_kill is not None:
        lines.append(f"  Kill Signal     : PENDING ({pending_kill.reason})")
    else:
        lines.append("  Kill Signal     : none")
    return "\n".join(lines)