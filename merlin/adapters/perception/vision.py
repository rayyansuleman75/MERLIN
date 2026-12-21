"""Tier-3 remote vision escalation via ModelRouter with INV-7 egress logging (OCRV-02)."""

from __future__ import annotations

import base64
import hashlib
import shutil
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from merlin.core.audit import ArtifactStore
from merlin.core.compact import ElementRecord
from merlin.pool.models import ChatMessage, ChatRequest, ImageAttachment, ImageMimeType
from merlin.pool.router import ModelRouter
from merlin.pool.structured import chat_structured

_MIME_BY_SUFFIX: dict[str, ImageMimeType] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

_EGRESS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS vision_egress_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    artifact_path TEXT NOT NULL,
    image_sha256 TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    element_count INTEGER NOT NULL CHECK (element_count >= 0)
);
CREATE INDEX IF NOT EXISTS idx_egress_run ON vision_egress_log (run_id, step_index);
"""


class VisionElement(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: str = Field(min_length=1)
    label: str = ""
    bounds: tuple[int, int, int, int]
    interactive: bool = True


class VisionResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    elements: tuple[VisionElement, ...] = ()


class EgressLogEntry(BaseModel):
    """Auditable record proving why a screenshot left the machine (INV-7)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: int
    ts_utc: str
    run_id: str
    step_index: int
    provider: str
    model: str
    artifact_path: str
    image_sha256: str
    reason: str
    element_count: int


class EgressAuditStore:
    """SQLite audit table enumerating every Tier-3 image egress call (INV-7)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_EGRESS_SCHEMA_SQL)

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def record(
        self,
        *,
        run_id: str,
        step_index: int,
        provider: str,
        model: str,
        artifact_path: Path,
        image_sha256: str,
        reason: str,
        element_count: int,
    ) -> int:
        if not reason.strip():
            raise ValueError("Egress reason must be non-empty (INV-7)")
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO vision_egress_log (
                    ts_utc, run_id, step_index, provider, model,
                    artifact_path, image_sha256, reason, element_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts_utc,
                    run_id,
                    step_index,
                    provider,
                    model,
                    str(artifact_path),
                    image_sha256,
                    reason.strip(),
                    element_count,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_entries(self, *, run_id: str | None = None) -> list[EgressLogEntry]:
        with self._session() as conn:
            if run_id is not None:
                rows = conn.execute(
                    """
                    SELECT id, ts_utc, run_id, step_index, provider, model,
                           artifact_path, image_sha256, reason, element_count
                    FROM vision_egress_log
                    WHERE run_id = ?
                    ORDER BY id ASC
                    """,
                    (run_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, ts_utc, run_id, step_index, provider, model,
                           artifact_path, image_sha256, reason, element_count
                    FROM vision_egress_log
                    ORDER BY id ASC
                    """
                ).fetchall()
        return [
            EgressLogEntry(
                id=int(r[0]),
                ts_utc=str(r[1]),
                run_id=str(r[2]),
                step_index=int(r[3]),
                provider=str(r[4]),
                model=str(r[5]),
                artifact_path=str(r[6]),
                image_sha256=str(r[7]),
                reason=str(r[8]),
                element_count=int(r[9]),
            )
            for r in rows
        ]

    def count_missing_reason(self) -> int:
        with self._session() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM vision_egress_log WHERE length(trim(reason)) = 0"
            ).fetchone()
        return int(row[0]) if row is not None else 0


class RemoteVisionEscalator:
    """Routes Tier-3 vision strictly through ModelRouter (EI-SW-1) with INV-7 logging."""

    def __init__(
        self,
        router: ModelRouter,
        artifact_store: ArtifactStore,
        egress_store: EgressAuditStore,
    ) -> None:
        self._router = router
        self._artifacts = artifact_store
        self._egress = egress_store

    async def analyze_image(
        self,
        image_path: Path,
        *,
        run_id: str,
        step_index: int,
        reason: str,
        task_hint: str = "",
        max_tokens: int = 1024,
    ) -> tuple[ElementRecord, ...]:
        """Inspect screenshot via vision role, archive copy, and write INV-7 egress row."""
        clean_reason = reason.strip()
        if not clean_reason:
            raise ValueError("Tier-3 vision call requires a non-empty reason (INV-7)")
        if not image_path.is_file():
            raise FileNotFoundError(f"Vision screenshot not found: {image_path}")

        mime = _MIME_BY_SUFFIX.get(image_path.suffix.lower())
        if mime is None:
            raise ValueError(f"Unsupported image suffix for vision call: {image_path.suffix!r}")

        raw_bytes = image_path.read_bytes()
        sha256 = hashlib.sha256(raw_bytes).hexdigest()

        archived = self._artifacts.allocate_screenshot_path(
            run_id=run_id,
            label=clean_reason,
            kind="tier3",
        )
        if archived.suffix.lower() != image_path.suffix.lower():
            archived = archived.with_suffix(image_path.suffix.lower())
        shutil.copy2(image_path, archived)

        b64 = base64.b64encode(raw_bytes).decode("ascii")
        prompt = (
            "List interactive UI elements visible in this screenshot as strict JSON matching "
            '{"elements": [{"role": "...", "label": "...", "bounds": [x1,y1,x2,y2], '
            '"interactive": true}]}.\n'
            f"Escalation reason: {clean_reason}"
        )
        if task_hint:
            prompt += f"\nTask context: {task_hint}"

        req = ChatRequest(
            messages=(
                ChatMessage(
                    role="system",
                    content="You extract structured UI elements from screenshots. JSON only.",
                ),
                ChatMessage(
                    role="user",
                    content=prompt,
                    images=(ImageAttachment(mime_type=mime, data_base64=b64),),
                ),
            ),
            role="vision",
            request_id=f"vision-{uuid.uuid4().hex[:10]}",
            json_mode=True,
            max_tokens=max_tokens,
        )
        parsed, raw_resp = await chat_structured(self._router, req, VisionResponse)

        records = tuple(
            ElementRecord(
                role=el.role,
                label=el.label,
                interactive=el.interactive,
                bounds=el.bounds,
                selector_hint=f"vision:id={idx}",
                attributes={"source": "vision", "reason": clean_reason},
            )
            for idx, el in enumerate(parsed.elements, start=1)
        )

        self._egress.record(
            run_id=run_id,
            step_index=step_index,
            provider=raw_resp.provider,
            model=raw_resp.model,
            artifact_path=archived,
            image_sha256=sha256,
            reason=clean_reason,
            element_count=len(records),
        )
        return records