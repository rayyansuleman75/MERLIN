"""SQLite append-only call ledger enforcing the $0.00 cost invariant (POOL-04, INV-3)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from merlin.pool.models import ChatResponse, Role

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS llm_call_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    request_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    role TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL CHECK (prompt_tokens >= 0),
    completion_tokens INTEGER NOT NULL CHECK (completion_tokens >= 0),
    total_tokens INTEGER NOT NULL CHECK (total_tokens >= 0),
    latency_ms REAL NOT NULL CHECK (latency_ms >= 0.0),
    status TEXT NOT NULL CHECK (status IN ('ok', 'error')),
    error_type TEXT,
    cost_usd REAL NOT NULL DEFAULT 0.0 CHECK (cost_usd = 0.0)
);
CREATE INDEX IF NOT EXISTS idx_ledger_provider_ts
    ON llm_call_ledger (provider, ts_utc);
"""


@dataclass(frozen=True)
class LedgerEntry:
    """Single row stored in llm_call_ledger."""

    id: int
    ts_utc: str
    request_id: str
    provider: str
    model: str
    role: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    latency_ms: float
    status: str
    error_type: str | None
    cost_usd: float


@dataclass(frozen=True)
class ProviderStats:
    """Aggregate usage per provider (feeds POOL-09 CLI stats)."""

    provider: str
    calls: int
    ok_calls: int
    error_calls: int
    total_tokens: int
    total_cost_usd: float


class CallLedger:
    """Records every model pool call (success or failure) in SQLite."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_SCHEMA_SQL)

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def record_success(self, response: ChatResponse, *, role: Role) -> int:
        if response.cost_usd != 0.0:
            raise ValueError(f"Non-zero cost rejected by INV-3: {response.cost_usd}")
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO llm_call_ledger (
                    ts_utc, request_id, provider, model, role,
                    prompt_tokens, completion_tokens, total_tokens,
                    latency_ms, status, error_type, cost_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ok', NULL, 0.0)
                """,
                (
                    ts_utc,
                    response.request_id,
                    response.provider,
                    response.model,
                    role,
                    response.usage.prompt_tokens,
                    response.usage.completion_tokens,
                    response.usage.total_tokens,
                    response.latency_ms,
                ),
            )
            return int(cur.lastrowid or 0)

    def record_error(
        self,
        *,
        request_id: str,
        provider: str,
        model: str,
        role: Role,
        latency_ms: float,
        error_type: str,
    ) -> int:
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO llm_call_ledger (
                    ts_utc, request_id, provider, model, role,
                    prompt_tokens, completion_tokens, total_tokens,
                    latency_ms, status, error_type, cost_usd
                ) VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?, 'error', ?, 0.0)
                """,
                (ts_utc, request_id, provider, model, role, max(0.0, latency_ms), error_type),
            )
            return int(cur.lastrowid or 0)

    def list_entries(self) -> list[LedgerEntry]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT id, ts_utc, request_id, provider, model, role,
                       prompt_tokens, completion_tokens, total_tokens,
                       latency_ms, status, error_type, cost_usd
                FROM llm_call_ledger ORDER BY id ASC
                """
            ).fetchall()
        return [
            LedgerEntry(
                id=int(r[0]),
                ts_utc=str(r[1]),
                request_id=str(r[2]),
                provider=str(r[3]),
                model=str(r[4]),
                role=str(r[5]),
                prompt_tokens=int(r[6]),
                completion_tokens=int(r[7]),
                total_tokens=int(r[8]),
                latency_ms=float(r[9]),
                status=str(r[10]),
                error_type=str(r[11]) if r[11] is not None else None,
                cost_usd=float(r[12]),
            )
            for r in rows
        ]

    def summary_by_provider(self) -> list[ProviderStats]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT provider,
                       COUNT(*),
                       SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END),
                       SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END),
                       SUM(total_tokens),
                       SUM(cost_usd)
                FROM llm_call_ledger
                GROUP BY provider
                ORDER BY provider ASC
                """
            ).fetchall()
        return [
            ProviderStats(
                provider=str(r[0]),
                calls=int(r[1]),
                ok_calls=int(r[2] or 0),
                error_calls=int(r[3] or 0),
                total_tokens=int(r[4] or 0),
                total_cost_usd=float(r[5] or 0.0),
            )
            for r in rows
        ]

    def total_cost_usd(self) -> float:
        with self._session() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM llm_call_ledger"
            ).fetchone()
        return float(row[0]) if row is not None else 0.0