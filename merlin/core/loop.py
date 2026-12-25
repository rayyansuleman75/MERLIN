"""Target-blind kernel state machine, checkpoint store, and 9-line step loop (KRN-02/04)."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, RenderedCompactState, render_compact_state
from merlin.core.dsl import Action, GateKind, ResultEnvelope, parse_action
from merlin.core.gates import EvidencePack, GateQueue, GateRequest
from merlin.core.kill_switch import KillSwitch
from merlin.core.verify import (
    ObservationContext,
    Postcondition,
    VerificationResult,
    poll_postcondition,
    requires_unverifiable_confirmation,
)

KernelState = Literal[
    "IDLE",
    "PLANNING",
    "VALIDATING",
    "EXECUTING",
    "GATE_WAIT",
    "VERIFYING",
    "REPLANNING",
    "DISTILLING",
    "REPORTING",
    "HALTED",
]

RunStatus = Literal["COMPLETED", "ABORTED", "HALTED", "FAILED"]

# Exact transition graph per Doc 1 §6.1 (any non-HALTED state may enter HALTED via kill switch).
LEGAL_TRANSITIONS: dict[KernelState, frozenset[KernelState]] = {
    "IDLE": frozenset({"PLANNING", "HALTED"}),
    "PLANNING": frozenset({"VALIDATING", "REPORTING", "HALTED"}),
    "VALIDATING": frozenset({"EXECUTING", "PLANNING", "REPORTING", "HALTED"}),
    "EXECUTING": frozenset({"GATE_WAIT", "VERIFYING", "REPORTING", "HALTED"}),
    "GATE_WAIT": frozenset({"EXECUTING", "REPORTING", "HALTED"}),
    "VERIFYING": frozenset({"EXECUTING", "REPLANNING", "DISTILLING", "REPORTING", "HALTED"}),
    "REPLANNING": frozenset({"PLANNING", "VALIDATING", "REPORTING", "HALTED"}),
    "DISTILLING": frozenset({"REPORTING", "HALTED"}),
    "REPORTING": frozenset({"IDLE", "HALTED"}),
    "HALTED": frozenset({"IDLE"}),
}

_CHECKPOINT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS run_checkpoints (
    run_id TEXT PRIMARY KEY,
    last_verified_step_index INTEGER,
    completed_steps_json TEXT NOT NULL,
    state TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated_ts_utc TEXT NOT NULL
);
"""


class IllegalStateTransitionError(Exception):
    """Raised when attempting a transition outside Doc 1 §6.1."""


class KernelStateMachine:
    """Enforces Doc 1 §6.1 legal kernel state transitions."""

    def __init__(self, initial: KernelState = "IDLE") -> None:
        self._state: KernelState = initial
        self.history: list[tuple[KernelState, KernelState]] = []

    @property
    def state(self) -> KernelState:
        return self._state

    def transition(self, next_state: KernelState) -> KernelState:
        allowed = LEGAL_TRANSITIONS[self._state]
        if next_state not in allowed:
            raise IllegalStateTransitionError(
                f"Illegal kernel transition: {self._state} -> {next_state}"
            )
        self.history.append((self._state, next_state))
        self._state = next_state
        return self._state


class PlanStep(BaseModel):
    """Single executable step inside a validated RunPlan."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_index: int = Field(ge=0)
    description: str = Field(min_length=1)
    action: Action | None = None
    expect: Postcondition | None = None
    irreversible: bool = False
    gate_kind: GateKind | None = None
    max_retries: int = Field(default=2, ge=0, le=5)


class RunPlan(BaseModel):
    """Target-blind ordered execution plan handed to KernelLoop."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plan_id: str = Field(min_length=1)
    task_text: str = Field(min_length=1)
    steps: tuple[PlanStep, ...] = ()


class CheckpointRecord(BaseModel):
    """Persisted checkpoint snapshot enabling clean halt & future KRN-03 resume."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    last_verified_step_index: int | None
    completed_steps: tuple[int, ...]
    state: KernelState
    reason: str
    updated_ts_utc: str


class TrajectoryEntry(BaseModel):
    """(compact, action, verify) triple recorded for downstream distillation (DIST-01)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    step_index: int
    compact_state: str
    action_json: str
    verify_passed: bool
    verify_reason: str
    gate_id: str | None = None


class RunReport(BaseModel):
    """Final structured execution summary emitted at REPORTING."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    task_text: str
    status: RunStatus
    steps_total: int
    steps_completed: int
    steps_failed: int
    last_verified_step_index: int | None
    checkpoint_saved: bool
    summary: str
    trajectory_count: int
    duration_ms: float


class CheckpointStore:
    """SQLite store persisting latest verified step checkpoint per run_id."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_CHECKPOINT_SCHEMA_SQL)

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def save(
        self,
        *,
        run_id: str,
        last_verified_step_index: int | None,
        completed_steps: tuple[int, ...],
        state: KernelState,
        reason: str,
    ) -> CheckpointRecord:
        ts_utc = datetime.now(UTC).isoformat()
        completed_json = json.dumps(list(completed_steps))
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO run_checkpoints (
                    run_id, last_verified_step_index, completed_steps_json,
                    state, reason, updated_ts_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    last_verified_step_index = excluded.last_verified_step_index,
                    completed_steps_json = excluded.completed_steps_json,
                    state = excluded.state,
                    reason = excluded.reason,
                    updated_ts_utc = excluded.updated_ts_utc
                """,
                (run_id, last_verified_step_index, completed_json, state, reason, ts_utc),
            )
        return CheckpointRecord(
            run_id=run_id,
            last_verified_step_index=last_verified_step_index,
            completed_steps=completed_steps,
            state=state,
            reason=reason,
            updated_ts_utc=ts_utc,
        )

    def load(self, run_id: str) -> CheckpointRecord | None:
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT run_id, last_verified_step_index, completed_steps_json,
                       state, reason, updated_ts_utc
                FROM run_checkpoints WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        raw_steps = json.loads(str(row[2]))
        completed = tuple(int(s) for s in raw_steps)
        last_idx = int(row[1]) if row[1] is not None else None
        return CheckpointRecord(
            run_id=str(row[0]),
            last_verified_step_index=last_idx,
            completed_steps=completed,
            state=row[3],
            reason=str(row[4]),
            updated_ts_utc=str(row[5]),
        )


PerceiveFn = Callable[[], Awaitable[CompactPageState]]
DecideFn = Callable[[PlanStep, RenderedCompactState], Awaitable[Action]]
ActFn = Callable[[Action, int], Awaitable[ResultEnvelope]]
ProbeFn = Callable[[], Awaitable[ObservationContext]]
TrajectoryHook = Callable[[TrajectoryEntry], Any]
EventHook = Callable[[str, dict[str, Any]], None]
GateScreenshotHook = Callable[[str, int, GateKind], Awaitable[str | None]]


class KernelLoop:
    """Executes plan -> [observe -> compact -> gate -> decide -> act -> verify -> record]."""

    def __init__(
        self,
        *,
        audit_store: AuditStore,
        gate_queue: GateQueue,
        checkpoint_store: CheckpointStore,
        kill_switch: KillSwitch,
        perceive: PerceiveFn,
        decide: DecideFn,
        act: ActFn,
        probe: ProbeFn,
        on_trajectory: TrajectoryHook | None = None,
        on_event: EventHook | None = None,
        screenshot_on_gate: GateScreenshotHook | None = None,
        poll_interval_s: float = 0.25,
        poll_timeout_s: float = 10.0,
        require_postcondition: bool = False,
    ) -> None:
        self._audit = audit_store
        self._gates = gate_queue
        self._checkpoints = checkpoint_store
        self._kill = kill_switch
        self._perceive = perceive
        self._decide = decide
        self._act = act
        self._probe = probe
        self._on_trajectory = on_trajectory
        self._on_event = on_event
        self._screenshot_on_gate = screenshot_on_gate
        self._poll_interval_s = poll_interval_s
        self._poll_timeout_s = poll_timeout_s
        self._require_postcondition = require_postcondition
        self.machine = KernelStateMachine("IDLE")

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(event_type, payload)

    def _halt_and_report(
        self,
        *,
        run_id: str,
        plan: RunPlan,
        completed: list[int],
        failed_count: int,
        last_verified: int | None,
        trajectory_count: int,
        t0: float,
    ) -> RunReport:
        reason = self._kill.info.reason if self._kill.info is not None else "halted"
        if self.machine.state != "HALTED":
            self.machine.transition("HALTED")
        self._checkpoints.save(
            run_id=run_id,
            last_verified_step_index=last_verified,
            completed_steps=tuple(completed),
            state="HALTED",
            reason=reason,
        )
        report = RunReport(
            run_id=run_id,
            task_text=plan.task_text,
            status="HALTED",
            steps_total=len(plan.steps),
            steps_completed=len(completed),
            steps_failed=failed_count,
            last_verified_step_index=last_verified,
            checkpoint_saved=True,
            summary=f"Halted cleanly: {reason}",
            trajectory_count=trajectory_count,
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
        self._audit.finish_run(
            run_id=run_id,
            status="HALTED",
            report_json=report.model_dump_json(),
        )
        self.machine.transition("IDLE")
        self._emit("run_halted", {"run_id": run_id, "reason": reason})
        return report

    def _finish(
        self,
        *,
        run_id: str,
        plan: RunPlan,
        status: RunStatus,
        completed: list[int],
        failed_count: int,
        last_verified: int | None,
        trajectory_count: int,
        summary: str,
        t0: float,
    ) -> RunReport:
        if self.machine.state != "REPORTING":
            self.machine.transition("REPORTING")
        self._checkpoints.save(
            run_id=run_id,
            last_verified_step_index=last_verified,
            completed_steps=tuple(completed),
            state="REPORTING",
            reason=summary,
        )
        report = RunReport(
            run_id=run_id,
            task_text=plan.task_text,
            status=status,
            steps_total=len(plan.steps),
            steps_completed=len(completed),
            steps_failed=failed_count,
            last_verified_step_index=last_verified,
            checkpoint_saved=True,
            summary=summary,
            trajectory_count=trajectory_count,
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
        self._audit.finish_run(
            run_id=run_id,
            status=status,
            report_json=report.model_dump_json(),
        )
        self.machine.transition("IDLE")
        self._emit("run_finished", {"run_id": run_id, "status": status})
        return report

    async def resume_plan(self, *, run_id: str, plan: RunPlan) -> RunReport:
        """Resume a halted/interrupted run idempotently from its last checkpoint (KRN-03, R13)."""
        ckpt = self._checkpoints.load(run_id)
        if ckpt is None:
            raise KeyError(f"No checkpoint found for run_id: {run_id!r}")
        return await self._run_steps(
            run_id=run_id,
            plan=plan,
            initial_completed=list(ckpt.completed_steps),
            initial_last_verified=ckpt.last_verified_step_index,
            is_resume=True,
        )

    async def execute_plan(self, *, run_id: str, plan: RunPlan) -> RunReport:
        """Run a validated plan end-to-end with blocking gates, verification, and audit trail."""
        return await self._run_steps(
            run_id=run_id,
            plan=plan,
            initial_completed=[],
            initial_last_verified=None,
            is_resume=False,
        )

    async def _run_steps(
        self,
        *,
        run_id: str,
        plan: RunPlan,
        initial_completed: list[int],
        initial_last_verified: int | None,
        is_resume: bool,
    ) -> RunReport:
        t0 = time.perf_counter()
        completed: list[int] = list(initial_completed)
        completed_set: set[int] = set(completed)
        failed_count = 0
        last_verified: int | None = initial_last_verified
        trajectory_count = 0

        if not is_resume:
            self._audit.start_run(
                run_id=run_id,
                task_text=plan.task_text,
                plan_json=plan.model_dump_json(),
            )
        else:
            self._emit(
                "run_resumed",
                {"run_id": run_id, "skipped_steps": sorted(completed_set)},
            )
        self.machine.transition("PLANNING")
        if self._kill.is_triggered():
            return self._halt_and_report(
                run_id=run_id,
                plan=plan,
                completed=completed,
                failed_count=failed_count,
                last_verified=last_verified,
                trajectory_count=trajectory_count,
                t0=t0,
            )

        self.machine.transition("VALIDATING")
        if not plan.steps:
            return self._finish(
                run_id=run_id,
                plan=plan,
                status="COMPLETED",
                completed=completed,
                failed_count=0,
                last_verified=None,
                trajectory_count=0,
                summary="Plan contained zero executable steps.",
                t0=t0,
            )

        self.machine.transition("EXECUTING")

        for step in plan.steps:
            if step.step_index in completed_set:
                continue
            if self._kill.is_triggered():
                return self._halt_and_report(
                    run_id=run_id,
                    plan=plan,
                    completed=completed,
                    failed_count=failed_count,
                    last_verified=last_verified,
                    trajectory_count=trajectory_count,
                    t0=t0,
                )

            raw_state = await self._perceive()
            rendered = render_compact_state(raw_state)
            action = (
                step.action
                if step.action is not None
                else await self._decide(step, rendered)
            )
            gate_id: str | None = None

            needs_unverified_gate = self._require_postcondition and (
                requires_unverifiable_confirmation(step.expect, irreversible=step.irreversible)
            )
            if step.irreversible or step.gate_kind is not None or needs_unverified_gate:
                gate_kind: GateKind = step.gate_kind or "G1"
                gate_reason = (
                    "Unverifiable action requires ask_user confirmation (FR-VER-04)"
                    if needs_unverified_gate and not step.irreversible and step.gate_kind is None
                    else "Required safety gate before step execution"
                )
                gate_id = f"{run_id}-s{step.step_index}-{gate_kind}"
                shot_path = (
                    await self._screenshot_on_gate(run_id, step.step_index, gate_kind)
                    if self._screenshot_on_gate is not None
                    else None
                )
                self.machine.transition("GATE_WAIT")
                self._gates.open_gate(
                    GateRequest(
                        gate_id=gate_id,
                        run_id=run_id,
                        step_index=step.step_index,
                        kind=gate_kind,
                        evidence=EvidencePack(
                            compact_state=rendered.text,
                            intended_action=action.model_dump_json(),
                            screenshot_path=shot_path,
                            diff_summary=step.description,
                            reason=gate_reason,
                        ),
                    )
                )
                self._emit("gate_wait", {"run_id": run_id, "gate_id": gate_id, "kind": gate_kind})
                decision = await self._gates.wait_for_decision(gate_id)
                if decision.outcome == "abort":
                    return self._finish(
                        run_id=run_id,
                        plan=plan,
                        status="ABORTED",
                        completed=completed,
                        failed_count=failed_count,
                        last_verified=last_verified,
                        trajectory_count=trajectory_count,
                        summary=f"Operator aborted gate {gate_id}.",
                        t0=t0,
                    )
                if decision.outcome == "edit" and decision.edited_action is not None:
                    action = parse_action(decision.edited_action)
                if self._kill.is_triggered():
                    return self._halt_and_report(
                        run_id=run_id,
                        plan=plan,
                        completed=completed,
                        failed_count=failed_count,
                        last_verified=last_verified,
                        trajectory_count=trajectory_count,
                        t0=t0,
                    )
                self.machine.transition("EXECUTING")

            step_ok = False
            last_result = ResultEnvelope(
                action_id=f"{run_id}-s{step.step_index}",
                verb=action.verb,
                success=False,
                error="not executed",
                latency_ms=0.0,
            )
            last_verify = VerificationResult(
                passed=False,
                kind=step.expect.kind if step.expect is not None else "none",
                reason="not evaluated",
            )

            for attempt in range(step.max_retries + 1):
                if self._kill.is_triggered():
                    return self._halt_and_report(
                        run_id=run_id,
                        plan=plan,
                        completed=completed,
                        failed_count=failed_count,
                        last_verified=last_verified,
                        trajectory_count=trajectory_count,
                        t0=t0,
                    )
                last_result = await self._act(action, step.step_index)
                self.machine.transition("VERIFYING")
                if not last_result.success:
                    last_verify = VerificationResult(
                        passed=False,
                        kind="action_result",
                        reason=last_result.error or "action failed",
                    )
                elif step.expect is None:
                    last_verify = VerificationResult(
                        passed=True,
                        kind="none",
                        reason="no postcondition specified",
                    )
                else:
                    last_verify = await poll_postcondition(
                        step.expect,
                        self._probe,
                        poll_interval_s=self._poll_interval_s,
                        timeout_s=self._poll_timeout_s,
                    )

                if last_verify.passed:
                    step_ok = True
                    break
                if attempt < step.max_retries:
                    self.machine.transition("EXECUTING")

            self._audit.append_step(
                run_id=run_id,
                step_index=step.step_index,
                compact_state=rendered.text,
                action_json=action.model_dump_json(),
                result_json=last_result.model_dump_json(),
                verify_json=last_verify.model_dump_json(),
                irreversible=step.irreversible,
                gate_id=gate_id,
            )

            if self._on_trajectory is not None:
                self._on_trajectory(
                    TrajectoryEntry(
                        run_id=run_id,
                        step_index=step.step_index,
                        compact_state=rendered.text,
                        action_json=action.model_dump_json(),
                        verify_passed=last_verify.passed,
                        verify_reason=last_verify.reason,
                        gate_id=gate_id,
                    )
                )
            trajectory_count += 1

            if not step_ok:
                failed_count += 1
                return self._finish(
                    run_id=run_id,
                    plan=plan,
                    status="FAILED",
                    completed=completed,
                    failed_count=failed_count,
                    last_verified=last_verified,
                    trajectory_count=trajectory_count,
                    summary=f"Step {step.step_index} failed verification: {last_verify.reason}",
                    t0=t0,
                )

            completed.append(step.step_index)
            last_verified = step.step_index
            self._checkpoints.save(
                run_id=run_id,
                last_verified_step_index=last_verified,
                completed_steps=tuple(completed),
                state="VERIFYING",
                reason=f"step {step.step_index} verified",
            )
            self._emit("step_verified", {"run_id": run_id, "step_index": step.step_index})

            if step != plan.steps[-1]:
                self.machine.transition("EXECUTING")

        return self._finish(
            run_id=run_id,
            plan=plan,
            status="COMPLETED",
            completed=completed,
            failed_count=0,
            last_verified=last_verified,
            trajectory_count=trajectory_count,
            summary=f"Completed {len(completed)}/{len(plan.steps)} verified steps.",
            t0=t0,
        )