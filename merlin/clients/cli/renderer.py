"""ANSI-free streaming progress renderer for MERLIN terminal runs (CLI-02, EI-UI-2)."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from typing import Any, TextIO

from merlin.core.loop import RunReport
from merlin.core.planning import BlockedPlan, DagPlan


class CliProgressRenderer:
    """Renders steps, actions, verification results, LLM calls, gates, and elapsed time."""

    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._stream: TextIO = stream if stream is not None else sys.stdout
        self._clock = clock
        self._start = clock()

    def _prefix(self) -> str:
        elapsed = max(0.0, self._clock() - self._start)
        return f"[+{elapsed:6.2f}s]"

    def _write(self, line: str) -> None:
        self._stream.write(f"{self._prefix()} {line}\n")
        self._stream.flush()

    def reset_timer(self) -> None:
        self._start = self._clock()

    def render_task_header(self, task_text: str, *, row_index: int | None = None) -> None:
        row_tag = f" [row {row_index}]" if row_index is not None else ""
        self._write(f"TASK{row_tag}: {task_text}")

    def render_plan(self, plan: DagPlan | BlockedPlan) -> None:
        if isinstance(plan, BlockedPlan):
            missing = ", ".join(plan.missing_capabilities) or "unspecified"
            self._write(f"PLAN BLOCKED: {plan.reason} (missing: {missing})")
            return
        self._write(f"PLAN OK: {len(plan.nodes)} DAG node(s)")
        for node in plan.nodes:
            deps = f" after={list(node.after)}" if node.after else ""
            out = f" -> ${node.output}" if node.output else ""
            self._write(f"  - [{node.id}] {node.tool}{deps}{out}")

    def render_step(self, step_index: int, description: str, action_repr: str) -> None:
        self._write(f"STEP {step_index}: {description} | action={action_repr}")

    def render_verify(
        self,
        step_index: int,
        *,
        passed: bool,
        reason: str,
        elapsed_ms: float,
    ) -> None:
        verdict = "PASS" if passed else "FAIL"
        self._write(f"VERIFY {step_index}: {verdict} ({elapsed_ms:.1f} ms) — {reason}")

    def render_llm_call(
        self,
        *,
        provider: str,
        model: str,
        role: str,
        total_tokens: int,
        latency_ms: float,
    ) -> None:
        self._write(
            f"LLM [{role}] {provider}/{model} | {total_tokens} tok | {latency_ms:.0f} ms"
        )

    def render_gate_wait(self, *, gate_id: str, kind: str) -> None:
        self._write(f"GATE_WAIT [{kind}] id={gate_id} — awaiting operator decision")

    def render_report(self, report: RunReport) -> None:
        self._write(
            f"REPORT [{report.status}] run_id={report.run_id} | "
            f"steps={report.steps_completed}/{report.steps_total} "
            f"failed={report.steps_failed} | last_verified={report.last_verified_step_index} | "
            f"duration={report.duration_ms:.1f} ms | {report.summary}"
        )

    def handle_event(self, event_type: str, payload: dict[str, Any]) -> None:
        """KernelLoop EventHook adapter for live streaming updates."""
        if event_type == "step_verified":
            self._write(f"STEP {payload.get('step_index')}: VERIFIED")
        elif event_type == "gate_wait":
            self.render_gate_wait(
                gate_id=str(payload.get("gate_id", "")),
                kind=str(payload.get("kind", "")),
            )
        elif event_type == "llm_call":
            self.render_llm_call(
                provider=str(payload.get("provider", "")),
                model=str(payload.get("model", "")),
                role=str(payload.get("role", "")),
                total_tokens=int(payload.get("total_tokens", 0)),
                latency_ms=float(payload.get("latency_ms", 0.0)),
            )
        elif event_type == "run_halted":
            self._write(f"HALTED: {payload.get('reason', 'kill switch triggered')}")
        elif event_type == "run_finished":
            self._write(f"FINISHED: status={payload.get('status', '')}")
        else:
            self._write(f"EVENT {event_type}: {payload}")