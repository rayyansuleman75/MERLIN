"""Blocking HITL gate interface and SQLite queue (GATE-01, Doc 1 §6.7, INV-4)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from merlin.core.dsl.models import GateKind

GateOutcome = Literal["approve", "edit", "abort"]
PromptPurpose = Literal["disambiguate", "clarify", "input", "draft_confirm"]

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
    sensitive: bool = False
    prompt_purpose: PromptPurpose | None = None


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
        self._ephemeral_secrets: dict[str, str] = {}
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

    def pop_ephemeral_secret(self, gate_id: str) -> str | None:
        """Retrieve and immediately discard an in-memory sensitive gate answer (SEC-1)."""
        return self._ephemeral_secrets.pop(gate_id, None)

    def submit_decision(self, decision: GateDecision) -> GateRecord:
        """Record an explicit operator decision and release any awaiting coroutine."""
        with self._session() as conn:
            existing = conn.execute(
                "SELECT status, evidence_json FROM gate_queue WHERE gate_id = ?",
                (decision.gate_id,),
            ).fetchone()
            if existing is None:
                raise GateNotFoundError(f"Gate not found: {decision.gate_id!r}")
            if str(existing[0]) != "GATE_WAIT":
                raise GateAlreadyDecidedError(f"Gate already decided: {decision.gate_id!r}")

            evidence = EvidencePack.model_validate_json(str(existing[1]))
            stored_note = decision.note
            stored_edited: dict[str, Any] | None = decision.edited_action
            if evidence.sensitive and decision.outcome != "abort":
                raw_secret: str | None = None
                if (
                    decision.outcome == "edit"
                    and isinstance(decision.edited_action, dict)
                    and isinstance(decision.edited_action.get("answer"), str)
                    and decision.edited_action["answer"]
                ):
                    raw_secret = decision.edited_action["answer"]
                    stored_edited = {**decision.edited_action, "answer": "***"}
                elif decision.note:
                    raw_secret = decision.note
                    stored_note = "***"
                if raw_secret is not None:
                    self._ephemeral_secrets[decision.gate_id] = raw_secret

            edited_json = (
                json.dumps(stored_edited, sort_keys=True) if stored_edited is not None else None
            )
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
                    stored_note,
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


class BatchItem(BaseModel):
    """Single row/item inside a G2 batch manifest (FR-GATE-02)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int = Field(ge=0)
    summary: str = Field(min_length=1)
    size_bytes: int = Field(default=0, ge=0)
    collision: bool = False
    anomaly: str | None = None


class BatchManifest(BaseModel):
    """Structured batch summary preserving per-item gates for anomalous rows (FR-GATE-02)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    diff_summary: str = Field(min_length=1)
    items: tuple[BatchItem, ...] = Field(min_length=1)

    @property
    def total_count(self) -> int:
        return len(self.items)

    @property
    def collision_count(self) -> int:
        return sum(1 for item in self.items if item.collision)

    @property
    def anomaly_count(self) -> int:
        return sum(1 for item in self.items if item.anomaly is not None or item.collision)

    @property
    def total_size_bytes(self) -> int:
        return sum(item.size_bytes for item in self.items)

    def anomalous_indices(self) -> tuple[int, ...]:
        return tuple(
            item.index for item in self.items if item.anomaly is not None or item.collision
        )

    def to_evidence_dict(self) -> dict[str, Any]:
        return {
            "total_count": self.total_count,
            "collision_count": self.collision_count,
            "anomaly_count": self.anomaly_count,
            "total_size_bytes": self.total_size_bytes,
            "anomalous_indices": list(self.anomalous_indices()),
            "diff_summary": self.diff_summary,
            "items": [item.model_dump() for item in self.items],
        }


def build_g1_request(
    *,
    gate_id: str,
    run_id: str,
    step_index: int,
    intended_action: str,
    diff_summary: str,
    compact_state: str = "",
    screenshot_path: str | None = None,
    reason: str = "Irreversible action requires human approval (G1)",
) -> GateRequest:
    """Build a G1 irreversible-action gate request (FR-GATE-01)."""
    return GateRequest(
        gate_id=gate_id,
        run_id=run_id,
        step_index=step_index,
        kind="G1",
        evidence=EvidencePack(
            compact_state=compact_state,
            intended_action=intended_action,
            diff_summary=diff_summary,
            screenshot_path=screenshot_path,
            reason=reason,
        ),
    )


def build_g2_request(
    *,
    gate_id: str,
    run_id: str,
    step_index: int,
    intended_action: str,
    manifest: BatchManifest,
    compact_state: str = "",
    screenshot_path: str | None = None,
) -> GateRequest:
    """Build a G2 batch-release gate request containing full manifest diff (FR-GATE-02)."""
    return GateRequest(
        gate_id=gate_id,
        run_id=run_id,
        step_index=step_index,
        kind="G2",
        evidence=EvidencePack(
            compact_state=compact_state,
            intended_action=intended_action,
            diff_summary=manifest.diff_summary,
            screenshot_path=screenshot_path,
            manifest=manifest.to_evidence_dict(),
            reason=f"Batch release ({manifest.total_count} items, "
            f"{manifest.anomaly_count} anomalous)",
        ),
    )


def resolve_g2_release(
    decision: GateDecision,
    manifest: BatchManifest,
) -> tuple[list[int], list[int]]:
    """Split a G2 decision into (approved_indices, per_item_gate_indices).

    Anomalous or colliding rows ALWAYS remain in per_item_gate_indices even under approve.
    """
    if decision.outcome == "abort":
        return ([], [])

    all_indices = [item.index for item in manifest.items]
    anomalous = set(manifest.anomalous_indices())

    if decision.outcome == "edit" and decision.edited_action is not None:
        raw_subset = decision.edited_action.get("approved_indices")
        if not isinstance(raw_subset, list):
            raise ValueError("G2 edit decision must include list field 'approved_indices'")
        valid_set = set(all_indices)
        chosen = [int(i) for i in raw_subset if int(i) in valid_set]
        approved = [i for i in chosen if i not in anomalous]
        per_item = [i for i in chosen if i in anomalous]
        return (approved, per_item)

    approved = [i for i in all_indices if i not in anomalous]
    per_item = [i for i in all_indices if i in anomalous]
    return (approved, per_item)


def build_g3_request(
    *,
    gate_id: str,
    run_id: str,
    step_index: int,
    intended_action: str,
    candidates: Sequence[dict[str, Any]] = (),
    question: str | None = None,
    options: Sequence[str] = (),
    compact_state: str = "",
    screenshot_path: str | None = None,
    sensitive: bool = False,
    prompt_purpose: PromptPurpose | None = None,
    reason: str = "Multiple candidate targets require disambiguation (G3)",
) -> GateRequest:
    """Build a G3 ambiguity-disambiguation or ask_user inquiry gate request (FR-GATE-03)."""
    clean_question = question.strip() if question is not None else ""
    if not candidates and not clean_question:
        raise ValueError("G3 gate request requires at least one candidate or a question")
    resolved_candidates = (
        tuple(dict(c) for c in candidates)
        if candidates
        else tuple({"label": opt} for opt in options)
    )
    if prompt_purpose is not None:
        eff_purpose: PromptPurpose = prompt_purpose
    elif any("path" in c for c in resolved_candidates):
        eff_purpose = "disambiguate"
    elif any("question" in c for c in resolved_candidates):
        eff_purpose = "clarify"
    elif clean_question:
        eff_purpose = "input"
    else:
        eff_purpose = "disambiguate"
    return GateRequest(
        gate_id=gate_id,
        run_id=run_id,
        step_index=step_index,
        kind="G3",
        evidence=EvidencePack(
            compact_state=compact_state,
            intended_action=intended_action,
            diff_summary=clean_question,
            screenshot_path=screenshot_path,
            candidates=resolved_candidates,
            reason=reason,
            sensitive=sensitive,
            prompt_purpose=eff_purpose,
        ),
    )


def build_g5_captcha_request(
    *,
    gate_id: str,
    run_id: str,
    step_index: int,
    screenshot_path: str,
    compact_state: str = "",
    challenge_note: str = "CAPTCHA challenge detected; human answer required (no auto-solving)",
) -> GateRequest:
    """Build a G5 CAPTCHA human-handoff gate request (FR-GATE-05)."""
    if not screenshot_path.strip():
        raise ValueError("G5 CAPTCHA handoff requires a non-empty screenshot_path")
    return GateRequest(
        gate_id=gate_id,
        run_id=run_id,
        step_index=step_index,
        kind="G5",
        evidence=EvidencePack(
            compact_state=compact_state,
            intended_action="captcha_handoff(human_answer)",
            screenshot_path=screenshot_path.strip(),
            reason=challenge_note,
        ),
    )


def extract_g5_human_answer(decision: GateDecision) -> str | None:
    """Extract operator-supplied CAPTCHA answer from a G5 decision (None on abort)."""
    if decision.outcome == "abort":
        return None
    if decision.edited_action is not None:
        raw = decision.edited_action.get("captcha_answer")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    if decision.note.strip():
        return decision.note.strip()
    raise ValueError("G5 CAPTCHA decision requires a non-empty human answer")