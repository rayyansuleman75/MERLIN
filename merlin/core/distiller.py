"""Trajectory SQLite store and Phase-1 Playbook v1 distiller (DIST-01, DIST-02)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from merlin.core.compact import CompactPageState, render_compact_state
from merlin.core.dsl import Action, GateKind, parse_action
from merlin.core.loop import TrajectoryEntry
from merlin.core.playbook import (
    ElementFingerprint,
    PlaybookContext,
    PlaybookGate,
    PlaybookProvenance,
    PlaybookStep,
    PlaybookV1,
)
from merlin.core.verify import Postcondition

_TRAJECTORY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS run_trajectories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL CHECK (step_index >= 0),
    compact_state TEXT NOT NULL,
    action_json TEXT NOT NULL,
    verify_passed INTEGER NOT NULL CHECK (verify_passed IN (0, 1)),
    verify_reason TEXT NOT NULL,
    gate_id TEXT,
    recorded_ts_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_traj_run ON run_trajectories (run_id, step_index, id);
"""


class DistillationError(Exception):
    """Raised when a trajectory cannot be distilled into a safe PlaybookV1."""


class TrajectoryStore:
    """Persists ordered (compact, action, verify) triples bound to run_id (DIST-01)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_TRAJECTORY_SCHEMA_SQL)

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def record(self, entry: TrajectoryEntry) -> int:
        ts_utc = datetime.now(UTC).isoformat()
        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO run_trajectories (
                    run_id, step_index, compact_state, action_json,
                    verify_passed, verify_reason, gate_id, recorded_ts_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.run_id,
                    entry.step_index,
                    entry.compact_state,
                    entry.action_json,
                    1 if entry.verify_passed else 0,
                    entry.verify_reason,
                    entry.gate_id,
                    ts_utc,
                ),
            )
            return int(cur.lastrowid or 0)

    def load_run(self, run_id: str) -> tuple[TrajectoryEntry, ...]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT run_id, step_index, compact_state, action_json,
                       verify_passed, verify_reason, gate_id
                FROM run_trajectories
                WHERE run_id = ?
                ORDER BY step_index ASC, id ASC
                """,
                (run_id,),
            ).fetchall()
        return tuple(
            TrajectoryEntry(
                run_id=str(r[0]),
                step_index=int(r[1]),
                compact_state=str(r[2]),
                action_json=str(r[3]),
                verify_passed=bool(r[4]),
                verify_reason=str(r[5]),
                gate_id=str(r[6]) if r[6] is not None else None,
            )
            for r in rows
        )


def _parameterize_value(value: Any, bindings: dict[str, str]) -> Any:
    if isinstance(value, str):
        updated = value
        # Replace longest literal matches first to avoid partial collisions.
        for literal, param_ref in sorted(
            bindings.items(), key=lambda kv: len(kv[0]), reverse=True
        ):
            if literal and literal in updated:
                ref = param_ref if param_ref.startswith("$") else f"${param_ref}"
                updated = updated.replace(literal, ref)
        return updated
    if isinstance(value, list):
        return [_parameterize_value(item, bindings) for item in value]
    if isinstance(value, dict):
        return {k: _parameterize_value(v, bindings) for k, v in value.items()}
    return value


def _extract_fingerprint(
    action: Action,
    compact_page: CompactPageState | None,
) -> ElementFingerprint | None:
    if compact_page is None:
        return None
    elem_n = getattr(action, "n", None)
    if not isinstance(elem_n, int):
        return None
    rendered = render_compact_state(compact_page)
    rec = rendered.element_map.get(elem_n)
    if rec is None:
        return None
    return ElementFingerprint(
        role=rec.role,
        label=rec.label,
        automation_id=rec.automation_id,
        bounds=rec.bounds,
        selector_hint=rec.selector_hint,
    )


def _infer_gate_kind(gate_id: str | None) -> GateKind | None:
    if not gate_id:
        return None
    for candidate in ("G1", "G2", "G3", "G4", "G5"):
        if candidate in gate_id:
            return candidate
    return "G1"


def distill_trajectory(
    *,
    run_id: str,
    name: str,
    entries: Sequence[TrajectoryEntry],
    verifications: Sequence[Postcondition | None] = (),
    compact_pages: Sequence[CompactPageState | None] = (),
    param_bindings: dict[str, str] | None = None,
    target: str = "local",
    confirmed_by: str = "user",
) -> PlaybookV1:
    """Compile a successful run trajectory into a PlaybookV1 preserving all gates (DIST-02)."""
    if not entries:
        raise DistillationError(f"Cannot distill empty trajectory for run {run_id!r}")

    bindings = param_bindings or {}
    param_names: list[str] = []
    for ref in bindings.values():
        root = ref.removeprefix("$").split(".", 1)[0]
        if root and root not in param_names:
            param_names.append(root)

    steps: list[PlaybookStep] = []
    gates: list[PlaybookGate] = []

    for idx, entry in enumerate(entries):
        if not entry.verify_passed:
            raise DistillationError(
                f"Cannot distill failed step {entry.step_index} ({entry.verify_reason})"
            )

        raw_action = json.loads(entry.action_json)
        param_action_dict = _parameterize_value(raw_action, bindings)
        bound_action = parse_action(param_action_dict)

        compact_page = compact_pages[idx] if idx < len(compact_pages) else None
        fingerprint = _extract_fingerprint(bound_action, compact_page)

        verify_spec: Postcondition | None = (
            verifications[idx] if idx < len(verifications) else None
        )
        if verify_spec is not None and bindings:
            raw_verify = _parameterize_value(verify_spec.model_dump(), bindings)
            verify_spec = type(verify_spec).model_validate(raw_verify)

        gate_kind = _infer_gate_kind(entry.gate_id)
        is_gated = gate_kind is not None
        step_num = idx + 1

        if is_gated and gate_kind is not None:
            gates.append(
                PlaybookGate(
                    after_step=step_num,
                    kind=gate_kind,
                    manifest=f"Preserved gate from step {entry.step_index}",
                )
            )

        tool_name = f"dsl.{bound_action.verb}"
        steps.append(
            PlaybookStep(
                id=step_num,
                tool=tool_name,
                action=bound_action,
                fingerprint=fingerprint,
                verify=verify_spec,
                heal=True,
                irreversible=is_gated,
                gate_kind=gate_kind,
            )
        )

    return PlaybookV1(
        name=name,
        params=tuple(param_names),
        context=PlaybookContext(target=target),
        steps=tuple(steps),
        gates=tuple(gates),
        provenance=PlaybookProvenance(run_id=run_id, confirmed_by=confirmed_by),
    )