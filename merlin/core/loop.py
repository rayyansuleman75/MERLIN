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
from merlin.core.dsl import (
    Action,
    AskUserAction,
    GateKind,
    ResultEnvelope,
    TypeAction,
    parse_action,
)
from merlin.core.gates import (
    EvidencePack,
    GateQueue,
    GateRequest,
    PromptPurpose,
    build_g3_request,
)
from merlin.core.kill_switch import KillSwitch
from merlin.core.verify import (
    DEFAULT_POLL_INTERVAL_S,
    DEFAULT_POLL_TIMEOUT_S,
    LadderHop,
    ObservationContext,
    Postcondition,
    VerificationResult,
    poll_postcondition,
    requires_unverifiable_confirmation,
    run_failure_ladder,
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
    max_retries: int = Field(default=2, ge=0, le=2)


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
    result_json: str | None = None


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


class StepOutcome(BaseModel):
    """Result of executing one step through KernelLoop's canonical lifecycle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["VERIFIED", "FAILED", "REPLAN", "ABORTED", "HALTED"]
    action: Action | None = None
    result: ResultEnvelope | None = None
    verify: VerificationResult | None = None
    gate_id: str | None = None
    hops: tuple[LadderHop, ...] = ()
    error: str | None = None


PerceiveFn = Callable[[], Awaitable[CompactPageState]]
DecideFn = Callable[[PlanStep, RenderedCompactState], Awaitable[Action]]
ActFn = Callable[[Action, int], Awaitable[ResultEnvelope]]
ProbeFn = Callable[[], Awaitable[ObservationContext]]
TrajectoryHook = Callable[[TrajectoryEntry], Any]
EventHook = Callable[[str, dict[str, Any]], None]
GateScreenshotHook = Callable[[str, int, GateKind], Awaitable[str | None]]
StepGateEditValidator = Callable[[Action], str | None]
StepPreVerifyFn = Callable[[Action | None, ResultEnvelope], VerificationResult | None]
StepVerifyFn = Callable[[Action | None, ResultEnvelope], VerificationResult]
StepEscalateFn = Callable[[VerificationResult], Awaitable[VerificationResult | None]]
StepReplanFn = Callable[[VerificationResult, tuple[LadderHop, ...]], Awaitable[bool]]
StepSensitiveFn = Callable[[Action], bool]


def redact_type_action_json(action_json: str) -> str:
    """Replace TypeAction.text with '***' so credentials never hit audit/traj (SEC-1)."""
    try:
        payload = json.loads(action_json)
    except json.JSONDecodeError:
        return action_json
    if isinstance(payload, dict) and payload.get("verb") == "type" and "text" in payload:
        payload["text"] = "***"
        return json.dumps(payload, ensure_ascii=False)
    return action_json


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
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
        require_postcondition: bool = False,
        compact_max_tokens: int | None = None,
        backoff_base_s: float = 0.2,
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
        self._compact_max_tokens = compact_max_tokens
        self._backoff_base_s = backoff_base_s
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
            if self.machine.state == "VERIFYING":
                self.machine.transition("EXECUTING")

            raw_state = await self._perceive()
            rendered = (
                render_compact_state(raw_state)
                if self._compact_max_tokens is None
                else render_compact_state(raw_state, max_tokens=self._compact_max_tokens)
            )
            step_action = (
                step.action
                if step.action is not None
                else await self._decide(step, rendered)
            )

            async def _act_step(
                act_obj: Action | None,
                _default: Action = step_action,
                _si: int = step.step_index,
            ) -> ResultEnvelope:
                return await self._act(act_obj if act_obj is not None else _default, _si)

            def _is_sensitive_step(
                act_obj: Action,
                _r: RenderedCompactState = rendered,
            ) -> bool:
                if not isinstance(act_obj, TypeAction):
                    return False
                elem = _r.element_map.get(act_obj.n)
                return elem.is_password if elem is not None else False

            outcome = await self.execute_step(
                run_id=run_id,
                step_index=step.step_index,
                description=step.description,
                compact_state=rendered.text,
                action=step_action,
                intended_action_json=step_action.model_dump_json(),
                act_fn=_act_step,
                expect=step.expect,
                irreversible=step.irreversible,
                gate_kind=step.gate_kind,
                max_retries=step.max_retries,
                prior_completed=tuple(completed),
                is_sensitive_action=_is_sensitive_step,
            )
            if outcome.status == "HALTED":
                return self._halt_and_report(
                    run_id=run_id,
                    plan=plan,
                    completed=completed,
                    failed_count=failed_count,
                    last_verified=last_verified,
                    trajectory_count=trajectory_count,
                    t0=t0,
                )
            if outcome.status == "ABORTED":
                return self._finish(
                    run_id=run_id,
                    plan=plan,
                    status="ABORTED",
                    completed=completed,
                    failed_count=failed_count,
                    last_verified=last_verified,
                    trajectory_count=trajectory_count,
                    summary=outcome.error or f"Operator aborted gate {outcome.gate_id}.",
                    t0=t0,
                )
            trajectory_count += 1
            if outcome.status != "VERIFIED":
                failed_count += 1
                reason = (
                    outcome.verify.reason
                    if outcome.verify is not None
                    else (outcome.error or "verification failed")
                )
                return self._finish(
                    run_id=run_id,
                    plan=plan,
                    status="FAILED",
                    completed=completed,
                    failed_count=failed_count,
                    last_verified=last_verified,
                    trajectory_count=trajectory_count,
                    summary=f"Step {step.step_index} failed verification: {reason}",
                    t0=t0,
                )
            completed.append(step.step_index)
            last_verified = step.step_index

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

    async def execute_step(
        self,
        *,
        run_id: str,
        step_index: int,
        description: str,
        compact_state: str,
        action: Action | None,
        intended_action_json: str,
        act_fn: Callable[[Action | None], Awaitable[ResultEnvelope]],
        expect: Postcondition | None = None,
        irreversible: bool = False,
        gate_kind: GateKind | None = None,
        gate_reason_override: str | None = None,
        max_retries: int = 2,
        prior_completed: tuple[int, ...] = (),
        pre_verify: StepPreVerifyFn | None = None,
        verify_fallback: StepVerifyFn | None = None,
        escalate_fn: StepEscalateFn | None = None,
        replan_fn: StepReplanFn | None = None,
        validate_gate_edit: StepGateEditValidator | None = None,
        is_gui_or_fs: bool = True,
        on_after_attempt: Callable[[Action | None, ResultEnvelope], None] | None = None,
        is_sensitive_action: StepSensitiveFn | None = None,
        gate_sensitive: bool = False,
        gate_prompt_purpose: PromptPurpose | None = None,
    ) -> StepOutcome:
        """Execute one step via the canonical gate -> VER-03 ladder -> audit/traj/ckpt path."""
        if self._kill.is_triggered():
            reason = self._kill.info.reason if self._kill.info is not None else "halted"
            return StepOutcome(status="HALTED", action=action, error=reason)

        is_sensitive = gate_sensitive or (
            is_sensitive_action(action)
            if (action is not None and is_sensitive_action is not None)
            else False
        )
        gate_id: str | None = None
        if isinstance(action, AskUserAction):
            gate_id = f"{run_id}-s{step_index}-G3"
            shot_path = (
                await self._screenshot_on_gate(run_id, step_index, "G3")
                if self._screenshot_on_gate is not None
                else None
            )
            eff_reason = gate_reason_override or "Operator input required to continue (G3)"
            self.machine.transition("GATE_WAIT")
            self._gates.open_gate(
                build_g3_request(
                    gate_id=gate_id,
                    run_id=run_id,
                    step_index=step_index,
                    intended_action=intended_action_json,
                    question=action.question,
                    options=action.options,
                    compact_state=compact_state,
                    screenshot_path=shot_path,
                    sensitive=is_sensitive,
                    prompt_purpose=gate_prompt_purpose,
                    reason=eff_reason,
                )
            )
            self._emit("gate_wait", {"run_id": run_id, "gate_id": gate_id, "kind": "G3"})
            decision = await self._gates.wait_for_decision(gate_id)
            if decision.outcome == "abort":
                return StepOutcome(
                    status="ABORTED",
                    action=action,
                    gate_id=gate_id,
                    error=f"Operator aborted gate {gate_id}.",
                )
            if self._kill.is_triggered():
                reason = self._kill.info.reason if self._kill.info is not None else "halted"
                return StepOutcome(
                    status="HALTED",
                    action=action,
                    gate_id=gate_id,
                    error=reason,
                )
            self.machine.transition("EXECUTING")
            self.machine.transition("VERIFYING")

            if is_sensitive:
                persisted_answer = "***"
            else:
                persisted_answer = decision.note
                if (
                    decision.outcome == "edit"
                    and isinstance(decision.edited_action, dict)
                    and isinstance(decision.edited_action.get("answer"), str)
                ):
                    persisted_answer = decision.edited_action["answer"]

            ask_result = ResultEnvelope(
                action_id=f"{run_id}-s{step_index}",
                verb="ask_user",
                success=True,
                output={
                    "answer": persisted_answer,
                    "is_password": is_sensitive,
                    "sensitive": is_sensitive,
                },
                latency_ms=0.0,
            )
            if on_after_attempt is not None:
                on_after_attempt(action, ask_result)
            ask_verify = VerificationResult(
                passed=True,
                kind="ask_user",
                reason="operator provided G3 clarification",
            )
            self._audit.append_step(
                run_id=run_id,
                step_index=step_index,
                compact_state=compact_state,
                action_json=intended_action_json,
                result_json=ask_result.model_dump_json(),
                verify_json=ask_verify.model_dump_json(),
                irreversible=False,
                gate_id=gate_id,
            )
            if self._on_trajectory is not None:
                self._on_trajectory(
                    TrajectoryEntry(
                        run_id=run_id,
                        step_index=step_index,
                        compact_state=compact_state,
                        action_json=intended_action_json,
                        verify_passed=True,
                        verify_reason=ask_verify.reason,
                        gate_id=gate_id,
                        result_json=ask_result.model_dump_json(),
                    )
                )
            self._checkpoints.save(
                run_id=run_id,
                last_verified_step_index=step_index,
                completed_steps=(*prior_completed, step_index),
                state="VERIFYING",
                reason=f"step {step_index} verified",
            )
            self._emit("step_verified", {"run_id": run_id, "step_index": step_index})
            return StepOutcome(
                status="VERIFIED",
                action=action,
                result=ask_result,
                verify=ask_verify,
                gate_id=gate_id,
            )

        needs_unverified_gate = (
            self._require_postcondition
            and is_gui_or_fs
            and requires_unverifiable_confirmation(expect, irreversible=irreversible)
        )
        if irreversible or gate_kind is not None or needs_unverified_gate:
            eff_kind: GateKind = gate_kind or "G1"
            eff_reason = gate_reason_override or (
                "Unverifiable action requires ask_user confirmation (FR-VER-04)"
                if needs_unverified_gate and not irreversible and gate_kind is None
                else "Required safety gate before step execution"
            )
            gate_id = f"{run_id}-s{step_index}-{eff_kind}"
            shot_path = (
                await self._screenshot_on_gate(run_id, step_index, eff_kind)
                if self._screenshot_on_gate is not None
                else None
            )
            evidence_action_json = (
                redact_type_action_json(intended_action_json)
                if is_sensitive
                else intended_action_json
            )
            self.machine.transition("GATE_WAIT")
            self._gates.open_gate(
                GateRequest(
                    gate_id=gate_id,
                    run_id=run_id,
                    step_index=step_index,
                    kind=eff_kind,
                    evidence=EvidencePack(
                        compact_state=compact_state,
                        intended_action=evidence_action_json,
                        screenshot_path=shot_path,
                        diff_summary=description,
                        reason=eff_reason,
                    ),
                )
            )
            self._emit("gate_wait", {"run_id": run_id, "gate_id": gate_id, "kind": eff_kind})
            decision = await self._gates.wait_for_decision(gate_id)
            if decision.outcome == "abort":
                return StepOutcome(
                    status="ABORTED",
                    action=action,
                    gate_id=gate_id,
                    error=f"Operator aborted gate {gate_id}.",
                )
            if self._kill.is_triggered():
                reason = self._kill.info.reason if self._kill.info is not None else "halted"
                return StepOutcome(status="HALTED", action=action, gate_id=gate_id, error=reason)
            self.machine.transition("EXECUTING")
            if decision.outcome == "edit" and decision.edited_action is not None:
                if not is_gui_or_fs:
                    return StepOutcome(
                        status="FAILED",
                        action=action,
                        gate_id=gate_id,
                        error=(
                            f"Gate {gate_id} returned edit for non-GUI step; "
                            "refusing to run unedited action."
                        ),
                    )
                edited_obj = parse_action(decision.edited_action)
                if validate_gate_edit is not None:
                    edit_err = validate_gate_edit(edited_obj)
                    if edit_err is not None:
                        return StepOutcome(
                            status="FAILED",
                            action=action,
                            gate_id=gate_id,
                            error=edit_err,
                        )
                original_json = (
                    redact_type_action_json(intended_action_json)
                    if is_sensitive
                    else intended_action_json
                )
                action = edited_obj
                intended_action_json = action.model_dump_json()
                is_sensitive = (
                    is_sensitive_action(action) if is_sensitive_action is not None else False
                )
                emitted_edited_json = (
                    redact_type_action_json(intended_action_json)
                    if is_sensitive
                    else intended_action_json
                )
                self._emit(
                    "gate_edited",
                    {
                        "run_id": run_id,
                        "gate_id": gate_id,
                        "original_action": original_json,
                        "edited_action": emitted_edited_json,
                    },
                )

        # Never auto-re-actuate irreversible actions without fresh human approval (INV-1).
        effective_retries = 0 if irreversible else max_retries
        halted_during_step = False
        last_result = ResultEnvelope(
            action_id=f"{run_id}-s{step_index}",
            verb=action.verb if action is not None else "tool",
            success=False,
            error="not executed",
            latency_ms=0.0,
        )
        last_verify = VerificationResult(
            passed=False,
            kind=expect.kind if expect is not None else "none",
            reason="not evaluated",
        )

        async def _attempt(attempt_idx: int) -> VerificationResult:
            nonlocal halted_during_step, last_result, last_verify
            if self._kill.is_triggered():
                halted_during_step = True
                return VerificationResult(passed=True, kind="halted", reason="kill switch")
            if attempt_idx > 0 and self.machine.state == "VERIFYING":
                self.machine.transition("EXECUTING")
            res = await act_fn(action)
            last_result = res
            if on_after_attempt is not None:
                on_after_attempt(action, res)
            self.machine.transition("VERIFYING")
            if not res.success:
                ver = VerificationResult(
                    passed=False,
                    kind="action_result",
                    reason=res.error or "action failed",
                )
            elif pre_verify is not None and (pre_res := pre_verify(action, res)) is not None:
                ver = pre_res
            elif expect is not None:
                ver = await poll_postcondition(
                    expect,
                    self._probe,
                    poll_interval_s=self._poll_interval_s,
                    timeout_s=self._poll_timeout_s,
                )
            elif verify_fallback is not None:
                ver = verify_fallback(action, res)
            else:
                ver = VerificationResult(
                    passed=True,
                    kind="none",
                    reason="no postcondition specified",
                )
            last_verify = ver
            return ver

        ladder_out = await run_failure_ladder(
            _attempt,
            max_retries=effective_retries,
            backoff_base_s=self._backoff_base_s,
            escalate_fn=escalate_fn,
            replan_fn=replan_fn,
        )
        if halted_during_step:
            reason = self._kill.info.reason if self._kill.info is not None else "halted"
            return StepOutcome(status="HALTED", action=action, gate_id=gate_id, error=reason)

        for hop in ladder_out.hops:
            self._emit(
                "ladder_hop",
                {
                    "run_id": run_id,
                    "step_index": step_index,
                    "stage": hop.stage,
                    "attempt": hop.attempt,
                    "backoff_s": hop.backoff_s,
                    "detail": hop.detail,
                },
            )
        last_verify = ladder_out.last_result

        final_sensitive = is_sensitive or (
            isinstance(last_result.output, dict)
            and last_result.output.get("is_password") is True
        )
        persisted_action_json = (
            redact_type_action_json(intended_action_json)
            if final_sensitive
            else intended_action_json
        )
        self._audit.append_step(
            run_id=run_id,
            step_index=step_index,
            compact_state=compact_state,
            action_json=persisted_action_json,
            result_json=last_result.model_dump_json(),
            verify_json=last_verify.model_dump_json(),
            irreversible=irreversible,
            gate_id=gate_id,
        )
        if self._on_trajectory is not None:
            self._on_trajectory(
                TrajectoryEntry(
                    run_id=run_id,
                    step_index=step_index,
                    compact_state=compact_state,
                    action_json=persisted_action_json,
                    verify_passed=last_verify.passed,
                    verify_reason=last_verify.reason,
                    gate_id=gate_id,
                )
            )

        if ladder_out.final_stage == "replan":
            return StepOutcome(
                status="REPLAN",
                action=action,
                result=last_result,
                verify=last_verify,
                gate_id=gate_id,
                hops=ladder_out.hops,
                error=last_verify.reason,
            )
        if not ladder_out.passed:
            return StepOutcome(
                status="FAILED",
                action=action,
                result=last_result,
                verify=last_verify,
                gate_id=gate_id,
                hops=ladder_out.hops,
                error=last_verify.reason,
            )

        self._checkpoints.save(
            run_id=run_id,
            last_verified_step_index=step_index,
            completed_steps=(*prior_completed, step_index),
            state="VERIFYING",
            reason=f"step {step_index} verified",
        )
        self._emit("step_verified", {"run_id": run_id, "step_index": step_index})
        return StepOutcome(
            status="VERIFIED",
            action=action,
            result=last_result,
            verify=last_verify,
            gate_id=gate_id,
            hops=ladder_out.hops,
        )