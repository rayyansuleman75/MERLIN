"""Deterministic zero-LLM playbook replay executor with active verification (RPLY-01)."""

from __future__ import annotations

import statistics
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from merlin.core.audit import AuditStore
from merlin.core.compact import render_compact_state
from merlin.core.dsl import interpolate_action, interpolate_value, parse_action
from merlin.core.gates import EvidencePack, GateQueue, GateRequest
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import ActFn, EventHook, PerceiveFn, ProbeFn, RunStatus
from merlin.core.playbook import PlaybookV1
from merlin.core.verify import (
    DEFAULT_POLL_INTERVAL_S,
    DEFAULT_POLL_TIMEOUT_S,
    VerificationResult,
    poll_postcondition,
)

ReplayPerceiveMode = Literal["lazy", "always", "never"]


class ReplayReport(BaseModel):
    """Structured summary emitted by a deterministic zero-LLM replay run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    playbook_name: str
    status: RunStatus
    steps_total: int
    steps_completed: int
    llm_calls: int = 0
    duration_ms: float
    step_latencies_ms: tuple[float, ...] = ()
    p50_step_ms: float = 0.0
    summary: str

    @property
    def nfr2_ok(self) -> bool:
        """Doc 1 NFR-2: deterministic replay p50 step latency <= 150 ms."""
        return self.p50_step_ms <= 150.0


class ReplayExecutor:
    """Executes PlaybookV1 deterministically with ZERO ModelRouter / LLM calls (RPLY-01)."""

    def __init__(
        self,
        *,
        audit_store: AuditStore,
        gate_queue: GateQueue,
        kill_switch: KillSwitch,
        act: ActFn,
        probe: ProbeFn,
        perceive: PerceiveFn | None = None,
        perceive_mode: ReplayPerceiveMode = "lazy",
        on_event: EventHook | None = None,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    ) -> None:
        self._audit = audit_store
        self._gates = gate_queue
        self._kill = kill_switch
        self._act = act
        self._probe = probe
        self._perceive = perceive
        self._perceive_mode = perceive_mode
        self._on_event = on_event
        self._poll_interval_s = poll_interval_s
        self._poll_timeout_s = poll_timeout_s

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(event_type, payload)

    async def replay(
        self,
        *,
        run_id: str,
        playbook: PlaybookV1,
        params: dict[str, Any] | None = None,
    ) -> ReplayReport:
        """Replay playbook deterministically with parameter binding, gates, and verification."""
        t0 = time.perf_counter()
        ctx = params or {}
        completed = 0
        step_latencies: list[float] = []

        def _p50_ms() -> float:
            return round(statistics.median(step_latencies), 2) if step_latencies else 0.0

        self._audit.start_run(
            run_id=run_id,
            task_text=f"replay:{playbook.name}",
            plan_json=playbook.model_dump_json(by_alias=True),
        )

        for idx, step in enumerate(playbook.steps):
            if self._kill.is_triggered():
                reason = self._kill.info.reason if self._kill.info else "halted"
                report = ReplayReport(
                    run_id=run_id,
                    playbook_name=playbook.name,
                    status="HALTED",
                    steps_total=len(playbook.steps),
                    steps_completed=completed,
                    llm_calls=0,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    step_latencies_ms=tuple(step_latencies),
                    p50_step_ms=_p50_ms(),
                    summary=f"Replay halted: {reason}",
                )
                self._audit.finish_run(
                    run_id=run_id, status="HALTED", report_json=report.model_dump_json()
                )
                self._emit("run_halted", {"run_id": run_id, "reason": reason})
                return report

            step_t0 = time.perf_counter()
            is_gated = step.irreversible or step.gate_kind is not None
            should_perceive = (
                self._perceive is not None
                and (
                    self._perceive_mode == "always"
                    or (self._perceive_mode == "lazy" and is_gated)
                )
            )
            current_compact = f"[REPLAY] playbook={playbook.name} step={step.id}"
            if should_perceive and self._perceive is not None:
                try:
                    raw_state = await self._perceive()
                    rendered = render_compact_state(raw_state)
                    current_compact = rendered.text
                except Exception as exc:
                    err_detail = f"{type(exc).__name__}: {exc}"
                    current_compact = f"[PERCEIVE FAILED] {err_detail}"
                    self._emit(
                        "replay_perceive_failed",
                        {"run_id": run_id, "step_id": step.id, "error": err_detail},
                    )

            bound_action = interpolate_action(step.action, ctx)
            gate_id: str | None = None

            if is_gated:
                kind = step.gate_kind or "G1"
                gate_id = f"{run_id}-pb{step.id}-{kind}"
                self._gates.open_gate(
                    GateRequest(
                        gate_id=gate_id,
                        run_id=run_id,
                        step_index=idx,
                        kind=kind,
                        evidence=EvidencePack(
                            compact_state=current_compact,
                            intended_action=bound_action.model_dump_json(),
                            diff_summary=f"Playbook {playbook.name} step {step.id}",
                            reason="Preserved gate from distilled playbook",
                        ),
                    )
                )
                self._emit("gate_wait", {"run_id": run_id, "gate_id": gate_id, "kind": kind})
                decision = await self._gates.wait_for_decision(gate_id)
                if decision.outcome == "abort":
                    report = ReplayReport(
                        run_id=run_id,
                        playbook_name=playbook.name,
                        status="ABORTED",
                        steps_total=len(playbook.steps),
                        steps_completed=completed,
                        llm_calls=0,
                        duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        step_latencies_ms=tuple(step_latencies),
                        p50_step_ms=_p50_ms(),
                        summary=f"Operator aborted preserved gate {gate_id}.",
                    )
                    self._audit.finish_run(
                        run_id=run_id, status="ABORTED", report_json=report.model_dump_json()
                    )
                    return report
                if decision.outcome == "edit" and decision.edited_action is not None:
                    bound_action = parse_action(decision.edited_action)

            result = await self._act(bound_action, idx)
            if not result.success:
                verify_res = VerificationResult(
                    passed=False,
                    kind="action_result",
                    reason=result.error or "replay action failed",
                )
            elif step.verify is None:
                verify_res = VerificationResult(
                    passed=True,
                    kind="none",
                    reason="no postcondition specified",
                )
            else:
                bound_verify_dict = interpolate_value(step.verify.model_dump(), ctx)
                bound_verify = type(step.verify).model_validate(bound_verify_dict)
                verify_res = await poll_postcondition(
                    bound_verify,
                    self._probe,
                    poll_interval_s=self._poll_interval_s,
                    timeout_s=self._poll_timeout_s,
                )

            self._audit.append_step(
                run_id=run_id,
                step_index=idx,
                compact_state=current_compact,
                action_json=bound_action.model_dump_json(),
                result_json=result.model_dump_json(),
                verify_json=verify_res.model_dump_json(),
                irreversible=step.irreversible,
                gate_id=gate_id,
            )
            step_latencies.append(round((time.perf_counter() - step_t0) * 1000.0, 2))

            if not verify_res.passed:
                report = ReplayReport(
                    run_id=run_id,
                    playbook_name=playbook.name,
                    status="FAILED",
                    steps_total=len(playbook.steps),
                    steps_completed=completed,
                    llm_calls=0,
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    step_latencies_ms=tuple(step_latencies),
                    p50_step_ms=_p50_ms(),
                    summary=f"Replay step {step.id} failed verification: {verify_res.reason}",
                )
                self._audit.finish_run(
                    run_id=run_id, status="FAILED", report_json=report.model_dump_json()
                )
                self._emit("run_finished", {"run_id": run_id, "status": "FAILED"})
                return report

            completed += 1
            self._emit("step_verified", {"run_id": run_id, "step_index": idx})

        report = ReplayReport(
            run_id=run_id,
            playbook_name=playbook.name,
            status="COMPLETED",
            steps_total=len(playbook.steps),
            steps_completed=completed,
            llm_calls=0,
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            step_latencies_ms=tuple(step_latencies),
            p50_step_ms=_p50_ms(),
            summary=f"Replayed {completed}/{len(playbook.steps)} steps with 0 LLM calls.",
        )
        self._audit.finish_run(
            run_id=run_id, status="COMPLETED", report_json=report.model_dump_json()
        )
        self._emit("run_finished", {"run_id": run_id, "status": "COMPLETED"})
        return report