"""SQLite stores for temporal target memory, resolution metrics, and profiles (MEM-03..05)."""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field

from merlin.adapters.perception.profiles import AppProfile, PerceptionMode, TreeQuality
from merlin.memory.migrations import MigrationRunner

ResolutionLayer = Literal["L0", "L1", "L2", "L3", "MISS"]


def _normalize_key(semantic_key: str) -> str:
    cleaned = semantic_key.strip().casefold()
    if not cleaned:
        raise ValueError("semantic_key must be non-empty")
    return cleaned


class _SqliteStoreBase:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        MigrationRunner(db_path).upgrade()

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()


class TargetMemoryFact(BaseModel):
    """Single temporal target-resolution record (stale rows expire, never deleted)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    semantic_key: str
    resolved_path: str
    confirmed_by: str
    valid_from_utc: str
    valid_until_utc: str | None = None
    hit_count: int = Field(ge=0)
    last_used_utc: str | None = None


class TargetMemoryStore(_SqliteStoreBase):
    """Manages temporal semantic-key -> path facts (Doc 1 §6.8, FR-MEM-03)."""

    def write_fact(
        self,
        semantic_key: str,
        resolved_path: str,
        *,
        confirmed_by: str = "user",
        valid_from_utc: str | None = None,
    ) -> TargetMemoryFact:
        """Expire any currently active fact for semantic_key and insert a fresh active row."""
        key = _normalize_key(semantic_key)
        clean_path = resolved_path.strip()
        if not clean_path:
            raise ValueError("resolved_path must be non-empty")
        now_utc = valid_from_utc if valid_from_utc is not None else datetime.now(UTC).isoformat()

        with self._session() as conn:
            conn.execute(
                """
                UPDATE target_memory
                SET valid_until_utc = ?
                WHERE semantic_key = ? AND valid_until_utc IS NULL
                """,
                (now_utc, key),
            )
            cur = conn.execute(
                """
                INSERT INTO target_memory (
                    semantic_key, resolved_path, confirmed_by,
                    valid_from_utc, valid_until_utc, hit_count, last_used_utc
                ) VALUES (?, ?, ?, ?, NULL, 0, NULL)
                """,
                (key, clean_path, confirmed_by, now_utc),
            )
            row_id = int(cur.lastrowid or 0)
        return TargetMemoryFact(
            id=row_id,
            semantic_key=key,
            resolved_path=clean_path,
            confirmed_by=confirmed_by,
            valid_from_utc=now_utc,
            valid_until_utc=None,
            hit_count=0,
            last_used_utc=None,
        )

    def expire_fact(self, fact_id: int, *, expired_ts_utc: str | None = None) -> None:
        """Mark a stale fact expired without deleting history (temporal semantics)."""
        ts_utc = expired_ts_utc if expired_ts_utc is not None else datetime.now(UTC).isoformat()
        with self._session() as conn:
            conn.execute(
                """
                UPDATE target_memory
                SET valid_until_utc = ?
                WHERE id = ? AND valid_until_utc IS NULL
                """,
                (ts_utc, fact_id),
            )

    def record_hit(self, fact_id: int) -> None:
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            conn.execute(
                """
                UPDATE target_memory
                SET hit_count = hit_count + 1, last_used_utc = ?
                WHERE id = ?
                """,
                (ts_utc, fact_id),
            )

    def get_active(self, semantic_key: str) -> TargetMemoryFact | None:
        key = _normalize_key(semantic_key)
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT id, semantic_key, resolved_path, confirmed_by,
                       valid_from_utc, valid_until_utc, hit_count, last_used_utc
                FROM target_memory
                WHERE semantic_key = ? AND valid_until_utc IS NULL
                ORDER BY valid_from_utc DESC, id DESC
                LIMIT 1
                """,
                (key,),
            ).fetchone()
        if row is None:
            return None
        return TargetMemoryFact(
            id=int(row[0]),
            semantic_key=str(row[1]),
            resolved_path=str(row[2]),
            confirmed_by=str(row[3]),
            valid_from_utc=str(row[4]),
            valid_until_utc=None,
            hit_count=int(row[6]),
            last_used_utc=str(row[7]) if row[7] is not None else None,
        )

    def list_history(self, semantic_key: str) -> list[TargetMemoryFact]:
        """Return all rows (active and expired) oldest-first to audit temporal history."""
        key = _normalize_key(semantic_key)
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT id, semantic_key, resolved_path, confirmed_by,
                       valid_from_utc, valid_until_utc, hit_count, last_used_utc
                FROM target_memory
                WHERE semantic_key = ?
                ORDER BY id ASC
                """,
                (key,),
            ).fetchall()
        return [
            TargetMemoryFact(
                id=int(r[0]),
                semantic_key=str(r[1]),
                resolved_path=str(r[2]),
                confirmed_by=str(r[3]),
                valid_from_utc=str(r[4]),
                valid_until_utc=str(r[5]) if r[5] is not None else None,
                hit_count=int(r[6]),
                last_used_utc=str(r[7]) if r[7] is not None else None,
            )
            for r in rows
        ]


class LayerMetricSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    layer: ResolutionLayer
    count: int
    hit_rate: float
    median_latency_ms: float


class ResolutionMetricsStore(_SqliteStoreBase):
    """Logs per-layer hit rates and median TTR for target resolution (MEM-04, FR-MEM-05)."""

    def record(
        self,
        *,
        query_key: str,
        resolved_layer: ResolutionLayer,
        resolved_path: str | None,
        latency_ms: float,
    ) -> int:
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO resolution_metrics (
                    query_key, resolved_layer, resolved_path, latency_ms, ts_utc
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    _normalize_key(query_key),
                    resolved_layer,
                    resolved_path,
                    max(0.0, latency_ms),
                    ts_utc,
                ),
            )
            return int(cur.lastrowid or 0)

    def summary(self) -> dict[ResolutionLayer, LayerMetricSummary]:
        with self._session() as conn:
            rows = conn.execute(
                "SELECT resolved_layer, latency_ms FROM resolution_metrics ORDER BY id ASC"
            ).fetchall()
        total = len(rows)
        by_layer: dict[ResolutionLayer, list[float]] = defaultdict(list)
        for raw_layer, raw_ms in rows:
            by_layer[raw_layer].append(float(raw_ms))

        result: dict[ResolutionLayer, LayerMetricSummary] = {}
        for layer in ("L0", "L1", "L2", "L3", "MISS"):
            samples = by_layer.get(layer, [])
            result[layer] = LayerMetricSummary(
                layer=layer,
                count=len(samples),
                hit_rate=round(len(samples) / total, 4) if total > 0 else 0.0,
                median_latency_ms=round(statistics.median(samples), 3) if samples else 0.0,
            )
        return result


class ProfileRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    display_name: str
    kind: Literal["desktop", "web"]
    match_patterns: tuple[str, ...]
    tree_quality: TreeQuality
    preferred_perception: PerceptionMode
    quirks: tuple[str, ...]
    traps: tuple[str, ...]
    captcha_count: int
    demoted: bool


class ProfileMemoryStore(_SqliteStoreBase):
    """SQLite-backed app profile store supporting CAPTCHA demotion (MEM-05, FR-GATE-05)."""

    def sync_from_profiles(self, profiles: Sequence[AppProfile]) -> int:
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            for p in profiles:
                conn.execute(
                    """
                    INSERT INTO app_profiles (
                        id, display_name, kind, match_patterns_json,
                        tree_quality, preferred_perception, quirks_json,
                        traps_json, captcha_count, demoted, updated_ts_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        display_name = excluded.display_name,
                        kind = excluded.kind,
                        match_patterns_json = excluded.match_patterns_json,
                        tree_quality = excluded.tree_quality,
                        preferred_perception = excluded.preferred_perception,
                        quirks_json = excluded.quirks_json,
                        traps_json = excluded.traps_json,
                        updated_ts_utc = excluded.updated_ts_utc
                    """,
                    (
                        p.id,
                        p.display_name,
                        p.kind,
                        json.dumps(list(p.match_patterns)),
                        p.tree_quality,
                        p.preferred_perception,
                        json.dumps(list(p.quirks)),
                        json.dumps(list(p.traps)),
                        p.captcha_count,
                        1 if p.demoted else 0,
                        ts_utc,
                    ),
                )
        return len(profiles)

    def _row_to_model(self, row: tuple[object, ...]) -> ProfileRow:
        return ProfileRow(
            id=str(row[0]),
            display_name=str(row[1]),
            kind="web" if str(row[2]) == "web" else "desktop",
            match_patterns=tuple(json.loads(str(row[3]))),
            tree_quality=row[4],  # type: ignore[arg-type]
            preferred_perception=row[5],  # type: ignore[arg-type]
            quirks=tuple(json.loads(str(row[6]))),
            traps=tuple(json.loads(str(row[7]))),
            captcha_count=int(str(row[8])),
            demoted=bool(row[9]),
        )

    def get(self, profile_id: str) -> ProfileRow:
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT id, display_name, kind, match_patterns_json,
                       tree_quality, preferred_perception, quirks_json,
                       traps_json, captcha_count, demoted
                FROM app_profiles WHERE id = ?
                """,
                (profile_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown app profile in memory DB: {profile_id!r}")
        return self._row_to_model(row)

    def list_all(self) -> list[ProfileRow]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT id, display_name, kind, match_patterns_json,
                       tree_quality, preferred_perception, quirks_json,
                       traps_json, captcha_count, demoted
                FROM app_profiles ORDER BY id ASC
                """
            ).fetchall()
        return [self._row_to_model(r) for r in rows]

    def record_captcha(self, profile_id: str, *, demote_threshold: int = 3) -> ProfileRow:
        """Increment CAPTCHA counter and demote target once threshold is reached (FR-GATE-05)."""
        if demote_threshold < 1:
            raise ValueError("demote_threshold must be >= 1")
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            cur = conn.execute(
                """
                UPDATE app_profiles
                SET captcha_count = captcha_count + 1,
                    demoted = CASE WHEN captcha_count + 1 >= ? THEN 1 ELSE demoted END,
                    updated_ts_utc = ?
                WHERE id = ?
                """,
                (demote_threshold, ts_utc, profile_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Unknown app profile in memory DB: {profile_id!r}")
        return self.get(profile_id)

    def select_perception_mode(
        self,
        *,
        window_title: str | None = None,
        url: str | None = None,
    ) -> tuple[PerceptionMode, ProfileRow | None]:
        """Consult persisted profiles and block demoted CAPTCHA-heavy targets (MEM-05)."""
        profiles = self.list_all()
        matched: ProfileRow | None = None
        if url is not None:
            default_mode: PerceptionMode = "dom"
            host = urlparse(url).netloc.lower().split(":", 1)[0]
            for prof in profiles:
                if prof.kind != "web":
                    continue
                if any(
                    host == pat.lower() or host.endswith(f".{pat.lower()}")
                    for pat in prof.match_patterns
                ):
                    matched = prof
                    break
        elif window_title is not None:
            default_mode = "uia"
            for prof in profiles:
                if prof.kind != "desktop":
                    continue
                if any(re.search(pat, window_title, re.IGNORECASE) for pat in prof.match_patterns):
                    matched = prof
                    break
        else:
            raise ValueError("Provide either window_title or url")

        if matched is None:
            return default_mode, None
        if matched.demoted:
            raise PermissionError(
                f"Target {matched.id!r} demoted after {matched.captcha_count} CAPTCHA events"
            )
        if matched.tree_quality == "none":
            return "ocr", matched
        return matched.preferred_perception, matched