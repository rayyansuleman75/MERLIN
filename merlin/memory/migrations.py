"""Versioned SQLite schema and tested up/down migrations-as-code (MEM-01, FS-13)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_MIGRATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_ts_utc TEXT NOT NULL
);
"""

_V1_UP_SQL = """
CREATE TABLE IF NOT EXISTS playbooks (
    id TEXT PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    schema_version INTEGER NOT NULL,
    dsl_version INTEGER NOT NULL,
    target TEXT NOT NULL,
    json_payload TEXT NOT NULL,
    runs INTEGER NOT NULL DEFAULT 0 CHECK (runs >= 0),
    heals INTEGER NOT NULL DEFAULT 0 CHECK (heals >= 0),
    fails INTEGER NOT NULL DEFAULT 0 CHECK (fails >= 0),
    updated_ts_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fingerprints (
    id TEXT PRIMARY KEY,
    playbook_id TEXT NOT NULL,
    step_id INTEGER NOT NULL CHECK (step_id >= 1),
    role TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    automation_id TEXT,
    bounds_json TEXT,
    selector_hint TEXT,
    attributes_json TEXT NOT NULL DEFAULT '{}',
    updated_ts_utc TEXT NOT NULL,
    FOREIGN KEY (playbook_id) REFERENCES playbooks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_fp_playbook ON fingerprints (playbook_id, step_id);

CREATE TABLE IF NOT EXISTS target_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    semantic_key TEXT NOT NULL,
    resolved_path TEXT NOT NULL,
    confirmed_by TEXT NOT NULL,
    valid_from_utc TEXT NOT NULL,
    valid_until_utc TEXT,
    hit_count INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
    last_used_utc TEXT
);
CREATE INDEX IF NOT EXISTS idx_target_mem_key
    ON target_memory (semantic_key, valid_until_utc, id);

CREATE TABLE IF NOT EXISTS app_profiles (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('desktop', 'web')),
    match_patterns_json TEXT NOT NULL,
    tree_quality TEXT NOT NULL CHECK (tree_quality IN ('rich', 'partial', 'none')),
    preferred_perception TEXT NOT NULL
        CHECK (preferred_perception IN ('dom', 'uia', 'ocr', 'vision')),
    quirks_json TEXT NOT NULL DEFAULT '[]',
    traps_json TEXT NOT NULL DEFAULT '[]',
    captcha_count INTEGER NOT NULL DEFAULT 0 CHECK (captcha_count >= 0),
    demoted INTEGER NOT NULL DEFAULT 0 CHECK (demoted IN (0, 1)),
    updated_ts_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_log (
    run_id TEXT PRIMARY KEY,
    task_text TEXT NOT NULL,
    status TEXT NOT NULL,
    started_ts_utc TEXT NOT NULL,
    finished_ts_utc TEXT,
    cost_usd REAL NOT NULL DEFAULT 0.0 CHECK (cost_usd = 0.0)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    ts_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mem_audit_run ON audit_log (run_id, id);

CREATE TABLE IF NOT EXISTS resolution_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query_key TEXT NOT NULL,
    resolved_layer TEXT NOT NULL CHECK (resolved_layer IN ('L0', 'L1', 'L2', 'L3', 'MISS')),
    resolved_path TEXT,
    latency_ms REAL NOT NULL CHECK (latency_ms >= 0.0),
    ts_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_res_metrics_layer ON resolution_metrics (resolved_layer, ts_utc);
"""

_V1_DOWN_SQL = """
DROP TABLE IF EXISTS resolution_metrics;
DROP TABLE IF EXISTS audit_log;
DROP TABLE IF EXISTS run_log;
DROP TABLE IF EXISTS app_profiles;
DROP TABLE IF EXISTS target_memory;
DROP TABLE IF EXISTS fingerprints;
DROP TABLE IF EXISTS playbooks;
"""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    up: Callable[[sqlite3.Connection], None]
    down: Callable[[sqlite3.Connection], None]


def _v1_up(conn: sqlite3.Connection) -> None:
    conn.executescript(_V1_UP_SQL)


def _v1_down(conn: sqlite3.Connection) -> None:
    conn.executescript(_V1_DOWN_SQL)


MIGRATIONS: tuple[Migration, ...] = (
    Migration(version=1, name="initial_memory_schema", up=_v1_up, down=_v1_down),
)


class MigrationRunner:
    """Applies and rolls back versioned SQLite migrations atomically (MEM-01)."""

    def __init__(
        self,
        db_path: Path,
        migrations: tuple[Migration, ...] = MIGRATIONS,
    ) -> None:
        versions = [m.version for m in migrations]
        if versions != sorted(versions) or len(versions) != len(set(versions)):
            raise ValueError(
                f"Migrations must have strictly increasing unique versions: {versions}"
            )
        if any(v < 1 for v in versions):
            raise ValueError("Migration versions must be >= 1")
        self._db_path = db_path
        self._migrations = migrations
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_MIGRATIONS_TABLE_SQL)

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()

    def applied_versions(self) -> list[int]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version ASC"
            ).fetchall()
        return [int(r[0]) for r in rows]

    def current_version(self) -> int:
        applied = self.applied_versions()
        return applied[-1] if applied else 0

    def upgrade(self, target_version: int | None = None) -> list[int]:
        """Apply pending migrations up to target_version (all if None)."""
        max_ver = target_version if target_version is not None else (
            self._migrations[-1].version if self._migrations else 0
        )
        applied_now = set(self.applied_versions())
        newly_applied: list[int] = []
        for mig in self._migrations:
            if mig.version <= max_ver and mig.version not in applied_now:
                ts_utc = datetime.now(UTC).isoformat()
                with self._session() as conn:
                    mig.up(conn)
                    conn.execute(
                        "INSERT INTO schema_migrations (version, name, applied_ts_utc) "
                        "VALUES (?, ?, ?)",
                        (mig.version, mig.name, ts_utc),
                    )
                newly_applied.append(mig.version)
        return newly_applied

    def downgrade(self, target_version: int) -> list[int]:
        """Roll back applied migrations strictly above target_version (0 = empty schema)."""
        if target_version < 0:
            raise ValueError("target_version must be >= 0")
        applied_now = set(self.applied_versions())
        rolled_back: list[int] = []
        for mig in reversed(self._migrations):
            if mig.version > target_version and mig.version in applied_now:
                with self._session() as conn:
                    mig.down(conn)
                    conn.execute(
                        "DELETE FROM schema_migrations WHERE version = ?",
                        (mig.version,),
                    )
                rolled_back.append(mig.version)
        return rolled_back