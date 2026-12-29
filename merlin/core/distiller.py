"""Trajectory SQLite store and Phase-1 Playbook v1 distiller (DIST-01, DIST-02)."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from merlin.core.compact import CompactPageState, render_compact_state
from merlin.core.dsl import Action, FsAction, GateKind, TypeAction, parse_action
from merlin.core.loop import TrajectoryEntry
from merlin.core.playbook import (
    ElementFingerprint,
    PlaybookContext,
    PlaybookError,
    PlaybookGate,
    PlaybookProvenance,
    PlaybookStep,
    PlaybookStore,
    PlaybookV1,
)
from merlin.core.verify import FileExistsSpec, FileHashSpec, Postcondition, ValueMatchesSpec

_PARAM_REF_RE = re.compile(r"\$([a-zA-Z_][a-zA-Z0-9_.]*)")
_GATE_KIND_TOKEN_RE = re.compile(r"(?:^|[-_])(G[1-5])(?=$|[-_])")
_GATE_KIND_MAP: dict[str, GateKind] = {
    "G1": "G1",
    "G2": "G2",
    "G3": "G3",
    "G4": "G4",
    "G5": "G5",
}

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
    result_json TEXT,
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
            cols = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(run_trajectories)").fetchall()
            }
            if "result_json" not in cols:
                conn.execute("ALTER TABLE run_trajectories ADD COLUMN result_json TEXT")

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
                    verify_passed, verify_reason, gate_id, result_json, recorded_ts_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.run_id,
                    entry.step_index,
                    entry.compact_state,
                    entry.action_json,
                    1 if entry.verify_passed else 0,
                    entry.verify_reason,
                    entry.gate_id,
                    entry.result_json,
                    ts_utc,
                ),
            )
            return int(cur.lastrowid or 0)

    def load_run(self, run_id: str) -> tuple[TrajectoryEntry, ...]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT run_id, step_index, compact_state, action_json,
                       verify_passed, verify_reason, gate_id, result_json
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
                result_json=str(r[7]) if r[7] is not None else None,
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


def _extract_ask_user_answer(entry: TrajectoryEntry) -> str | None:
    """Return non-sensitive AskUserAction answer from entry.result_json, else None."""
    if not entry.result_json:
        return None
    try:
        payload = json.loads(entry.result_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("verb") != "ask_user":
        return None
    if payload.get("success") is not True:
        return None
    output = payload.get("output")
    if not isinstance(output, dict):
        return None
    if output.get("sensitive") is True or output.get("is_password") is True:
        return None
    answer = output.get("answer")
    if not isinstance(answer, str) or not answer.strip() or answer == "***":
        return None
    return answer


def _bind_exact_user_input(
    value: str,
    ask_bindings: dict[str, str],
    used_params: list[str],
) -> str:
    """Replace exact match of a prior non-sensitive ask_user answer with $param."""
    param_name = ask_bindings.get(value)
    if param_name is None:
        return value
    if param_name not in used_params:
        used_params.append(param_name)
    return f"${param_name}"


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
    """Extract canonical G1..G5 token by boundary match (FU-03; safe against UUID substrings)."""
    if not gate_id:
        return None
    matches = _GATE_KIND_TOKEN_RE.findall(gate_id)
    if matches:
        return _GATE_KIND_MAP[matches[-1]]
    return "G1"


def _collect_param_refs(value: Any) -> list[str]:
    refs: list[str] = []
    if isinstance(value, str):
        refs.extend(_PARAM_REF_RE.findall(value))
    elif isinstance(value, list):
        for item in value:
            refs.extend(_collect_param_refs(item))
    elif isinstance(value, dict):
        for item in value.values():
            refs.extend(_collect_param_refs(item))
    return refs


def audit_playbook_literals(playbook: PlaybookV1) -> list[str]:
    """Return INV-2 / FR-PB-03 violations for literal user data or undeclared $params."""
    violations: list[str] = []
    declared_params = set(playbook.params)

    for step in playbook.steps:
        act = step.action
        if isinstance(act, TypeAction) and act.text and not _PARAM_REF_RE.search(act.text):
            violations.append(
                f"step {step.id}: TypeAction.text must be parameterized (INV-2)"
            )
        elif isinstance(act, FsAction):
            for field_name in ("src", "dst", "path"):
                val = getattr(act, field_name)
                if val and not _PARAM_REF_RE.search(val):
                    violations.append(
                        f"step {step.id}: FsAction.{field_name} must be parameterized (INV-2)"
                    )

        ver = step.verify
        if isinstance(ver, ValueMatchesSpec):
            if ver.expected and not _PARAM_REF_RE.search(ver.expected):
                violations.append(
                    f"step {step.id}: ValueMatchesSpec.expected must be parameterized (INV-2)"
                )
        elif isinstance(ver, FileExistsSpec):
            if ver.path and not _PARAM_REF_RE.search(ver.path):
                violations.append(
                    f"step {step.id}: FileExistsSpec.path must be parameterized (INV-2)"
                )
        elif isinstance(ver, FileHashSpec):
            if ver.path and not _PARAM_REF_RE.search(ver.path):
                violations.append(
                    f"step {step.id}: FileHashSpec.path must be parameterized (INV-2)"
                )
            if ver.expected_hex and not _PARAM_REF_RE.search(ver.expected_hex):
                violations.append(
                    f"step {step.id}: FileHashSpec.expected_hex must be parameterized (INV-2)"
                )

        refs = _collect_param_refs(act.model_dump())
        if ver is not None:
            refs.extend(_collect_param_refs(ver.model_dump()))
        for ref in refs:
            root = ref.split(".", 1)[0]
            if root not in declared_params:
                violations.append(
                    f"step {step.id}: undeclared param '${ref}' (missing from playbook.params)"
                )

    return violations


def audit_playbooks_dir(root_dir: Path) -> dict[str, list[str]]:
    """Audit all *.json files in root_dir against PlaybookV1 schema and INV-2 (DIST-03)."""
    if not root_dir.exists():
        return {}
    store = PlaybookStore(root_dir)
    report: dict[str, list[str]] = {}
    for path in store.list_playbooks():
        try:
            pb = store.load(path)
            issues = audit_playbook_literals(pb)
        except PlaybookError as exc:
            issues = [str(exc)]
        if issues:
            report[path.name] = issues
    return report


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
    ignore_recovered_failures: bool = True,
    strict_parameterization: bool = False,
) -> PlaybookV1:
    """Compile a verified trajectory into PlaybookV1 preserving all gates (DIST-02)."""
    if not entries:
        raise DistillationError(f"Cannot distill empty trajectory for run {run_id!r}")

    if not any(e.verify_passed for e in entries) or not entries[-1].verify_passed:
        failed = next(e for e in reversed(entries) if not e.verify_passed)
        raise DistillationError(
            f"Cannot distill failed step {failed.step_index} ({failed.verify_reason})"
        )

    bindings = param_bindings or {}
    param_names: list[str] = []
    for ref in bindings.values():
        root = ref.removeprefix("$").split(".", 1)[0]
        if root and root not in param_names:
            param_names.append(root)

    steps: list[PlaybookStep] = []
    gates: list[PlaybookGate] = []
    ask_bindings: dict[str, str] = {}
    used_ask_params: list[str] = []

    for idx, entry in enumerate(entries):
        if not entry.verify_passed:
            if not ignore_recovered_failures:
                raise DistillationError(
                    f"Cannot distill failed step {entry.step_index} ({entry.verify_reason})"
                )
            continue

        raw_action = json.loads(entry.action_json)
        param_action_dict = _parameterize_value(raw_action, bindings)
        bound_action = parse_action(param_action_dict)

        # SEC-1 + INV-2: never keep redacted '***' sentinel as a literal inside a playbook.
        if isinstance(bound_action, TypeAction) and bound_action.text == "***":
            secret_param = f"secret_s{entry.step_index}"
            if secret_param not in param_names:
                param_names.append(secret_param)
            bound_action = bound_action.model_copy(update={"text": f"${secret_param}"})
        elif ask_bindings:
            if isinstance(bound_action, TypeAction) and bound_action.text:
                new_text = _bind_exact_user_input(
                    bound_action.text, ask_bindings, used_ask_params
                )
                if new_text != bound_action.text:
                    bound_action = bound_action.model_copy(update={"text": new_text})
            elif isinstance(bound_action, FsAction):
                fs_updates: dict[str, str] = {}
                for field_name in ("src", "dst", "path"):
                    val = getattr(bound_action, field_name)
                    if isinstance(val, str) and val:
                        new_val = _bind_exact_user_input(val, ask_bindings, used_ask_params)
                        if new_val != val:
                            fs_updates[field_name] = new_val
                if fs_updates:
                    bound_action = bound_action.model_copy(update=fs_updates)

        compact_page = compact_pages[idx] if idx < len(compact_pages) else None
        fingerprint = _extract_fingerprint(bound_action, compact_page)

        verify_spec: Postcondition | None = (
            verifications[idx] if idx < len(verifications) else None
        )
        if verify_spec is not None and bindings:
            raw_verify = _parameterize_value(verify_spec.model_dump(), bindings)
            verify_spec = type(verify_spec).model_validate(raw_verify)
        if verify_spec is not None and ask_bindings:
            if isinstance(verify_spec, ValueMatchesSpec) and verify_spec.expected:
                new_exp = _bind_exact_user_input(
                    verify_spec.expected, ask_bindings, used_ask_params
                )
                if new_exp != verify_spec.expected:
                    verify_spec = verify_spec.model_copy(update={"expected": new_exp})
            elif (
                isinstance(verify_spec, FileExistsSpec | FileHashSpec)
                and verify_spec.path
            ):
                new_path = _bind_exact_user_input(
                    verify_spec.path, ask_bindings, used_ask_params
                )
                if new_path != verify_spec.path:
                    verify_spec = verify_spec.model_copy(update={"path": new_path})

        ask_answer = _extract_ask_user_answer(entry)
        if ask_answer is not None:
            ask_bindings.setdefault(ask_answer, f"user_input_s{entry.step_index}")

        gate_kind = _infer_gate_kind(entry.gate_id)
        is_gated = gate_kind is not None
        step_num = len(steps) + 1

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

    for p in used_ask_params:
        if p not in param_names:
            param_names.append(p)

    playbook = PlaybookV1(
        name=name,
        params=tuple(param_names),
        context=PlaybookContext(target=target),
        steps=tuple(steps),
        gates=tuple(gates),
        provenance=PlaybookProvenance(run_id=run_id, confirmed_by=confirmed_by),
    )
    if strict_parameterization:
        violations = audit_playbook_literals(playbook)
        if violations:
            raise DistillationError(
                f"Playbook {name!r} failed INV-2 parameterization: {'; '.join(violations)}"
            )
    return playbook