"""Benchmark runner executing TaskSpecs via KernelLoop and persisting rows (EVAL-02)."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, ElementRecord, RenderedCompactState
from merlin.core.dsl import Action, ClickAction, ResultEnvelope
from merlin.core.gates import GateDecision, GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, PlanStep, RunPlan
from merlin.core.verify import ObservationContext
from merlin.evals.schema import TaskSpec

EvalMode = Literal["harness_smoke", "live_eval"]

_EVAL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS eval_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    suite_run_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('harness_smoke', 'live_eval')),
    task_id TEXT NOT NULL,
    category TEXT NOT NULL,
    target_class TEXT NOT NULL,
    run_id TEXT NOT NULL,
    verifiable_attempt INTEGER NOT NULL CHECK (verifiable_attempt IN (0, 1)),
    succeeded INTEGER NOT NULL CHECK (succeeded IN (0, 1)),
    status TEXT NOT NULL,
    steps_total INTEGER NOT NULL,
    steps_completed INTEGER NOT NULL,
    gate_count INTEGER NOT NULL,
    tas_seconds REAL NOT NULL CHECK (tas_seconds >= 0.0),
    duration_ms REAL NOT NULL CHECK (duration_ms >= 0.0),
    cost_usd REAL NOT NULL DEFAULT 0.0 CHECK (cost_usd = 0.0),
    inv1_violations INTEGER NOT NULL,
    inv6_valid INTEGER NOT NULL CHECK (inv6_valid IN (0, 1)),
    error TEXT NOT NULL DEFAULT '',
    ts_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_eval_suite ON eval_results (suite_run_id, task_id);
"""


class TaskEvalRow(BaseModel):
    """Single task measurement row persisted to eval_results (EVAL-02/04)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    suite_run_id: str
    mode: EvalMode
    task_id: str
    category: str
    target_class: str
    run_id: str
    verifiable_attempt: bool
    succeeded: bool
    status: str
    steps_total: int
    steps_completed: int
    gate_count: int
    tas_seconds: float = Field(ge=0.0)
    duration_ms: float = Field(ge=0.0)
    cost_usd: float = Field(ge=0.0, le=0.0)
    inv1_violations: int
    inv6_valid: bool
    error: str = ""
    ts_utc: str


RunnerAdapterFactory = Callable[
    [TaskSpec, AuditStore, GateQueue, CheckpointStore, KillSwitch],
    KernelLoop,
]


def _default_harness_factory(
    spec: TaskSpec,
    audit: AuditStore,
    gates: GateQueue,
    ckpts: CheckpointStore,
    kill: KillSwitch,
) -> KernelLoop:
    """Deterministic offline harness adapter validating kernel/gate/audit executability."""

    async def _perceive() -> CompactPageState:
        return CompactPageState(
            title=spec.target_ref,
            mode="dom" if spec.category in ("web", "hybrid", "drift") else "uia",
            elements=(ElementRecord(role="button", label="Target"),),
        )

    async def _decide(_s: PlanStep, _r: RenderedCompactState) -> Action:
        return ClickAction(n=1)

    async def _act(action: Action, idx: int) -> ResultEnvelope:
        return ResultEnvelope(
            action_id=f"{spec.id}-{idx}", verb=action.verb, success=True, latency_ms=0.5
        )

    async def _probe() -> ObservationContext:
        return ObservationContext(url=spec.target_ref)

    return KernelLoop(
        audit_store=audit,
        gate_queue=gates,
        checkpoint_store=ckpts,
        kill_switch=kill,
        perceive=_perceive,
        decide=_decide,
        act=_act,
        probe=_probe,
        poll_interval_s=0.01,
    )


def _compute_tas_seconds(audit: AuditStore, gates: GateQueue, run_id: str) -> float:
    """Sum human-attention-seconds from gate created_ts_utc -> decided_ts_utc."""
    record = audit.get_run_record(run_id)
    total_s = 0.0
    for gate_row in record.gates:
        req = gates.get_gate(gate_row.gate_id).request
        created = datetime.fromisoformat(req.created_ts_utc)
        decided = datetime.fromisoformat(gate_row.decided_ts_utc)
        total_s += max(0.0, (decided - created).total_seconds())
    return round(total_s, 4)


class EvalResultStore:
    """SQLite store for eval_results rows (single source of truth for EVAL-04)."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(_EVAL_SCHEMA_SQL)

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def record(self, row: TaskEvalRow) -> None:
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO eval_results (
                    suite_run_id, mode, task_id, category, target_class, run_id,
                    verifiable_attempt, succeeded, status, steps_total, steps_completed,
                    gate_count, tas_seconds, duration_ms, cost_usd, inv1_violations,
                    inv6_valid, error, ts_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row.suite_run_id,
                    row.mode,
                    row.task_id,
                    row.category,
                    row.target_class,
                    row.run_id,
                    1 if row.verifiable_attempt else 0,
                    1 if row.succeeded else 0,
                    row.status,
                    row.steps_total,
                    row.steps_completed,
                    row.gate_count,
                    row.tas_seconds,
                    row.duration_ms,
                    row.cost_usd,
                    row.inv1_violations,
                    1 if row.inv6_valid else 0,
                    row.error,
                    row.ts_utc,
                ),
            )

    def load_suite(self, suite_run_id: str) -> list[TaskEvalRow]:
        with self._session() as conn:
            rows = conn.execute(
                """
                SELECT suite_run_id, mode, task_id, category, target_class, run_id,
                       verifiable_attempt, succeeded, status, steps_total, steps_completed,
                       gate_count, tas_seconds, duration_ms, cost_usd, inv1_violations,
                       inv6_valid, error, ts_utc
                FROM eval_results WHERE suite_run_id = ? ORDER BY id ASC
                """,
                (suite_run_id,),
            ).fetchall()
        return [
            TaskEvalRow(
                suite_run_id=str(r[0]),
                mode=r[1],
                task_id=str(r[2]),
                category=str(r[3]),
                target_class=str(r[4]),
                run_id=str(r[5]),
                verifiable_attempt=bool(r[6]),
                succeeded=bool(r[7]),
                status=str(r[8]),
                steps_total=int(r[9]),
                steps_completed=int(r[10]),
                gate_count=int(r[11]),
                tas_seconds=float(r[12]),
                duration_ms=float(r[13]),
                cost_usd=float(r[14]),
                inv1_violations=int(r[15]),
                inv6_valid=bool(r[16]),
                error=str(r[17]),
                ts_utc=str(r[18]),
            )
            for r in rows
        ]


async def run_eval_suite(
    specs: Sequence[TaskSpec],
    *,
    db_path: Path,
    suite_run_id: str,
    mode: EvalMode = "harness_smoke",
    adapter_factory: RunnerAdapterFactory | None = None,
    plan_builder: Callable[[TaskSpec], RunPlan] | None = None,
    auto_approve_harness_gates: bool = False,
) -> list[TaskEvalRow]:
    """Execute TaskSpecs via KernelLoop and persist verified metric rows."""
    if mode == "live_eval" and auto_approve_harness_gates:
        raise ValueError("auto_approve_harness_gates is forbidden in live_eval mode (INV-1)")
    if mode == "live_eval" and (adapter_factory is None or plan_builder is None):
        raise ValueError(
            "live_eval mode requires explicit adapter_factory and plan_builder "
            "(refusing harness fallback / ClickAction(n=1))"
        )
    factory = adapter_factory if adapter_factory is not None else _default_harness_factory
    store = EvalResultStore(db_path)
    audit = AuditStore(db_path)
    gates = GateQueue(
        db_path,
        on_decision=lambda req, dec: audit.record_gate_decision(
            gate_id=req.gate_id,
            run_id=req.run_id,
            step_index=req.step_index,
            kind=req.kind,
            outcome=dec.outcome,
            decided_by=dec.decided_by,
            channel=dec.channel,
            decided_ts_utc=dec.decided_ts_utc,
            evidence_json=req.evidence.model_dump_json(),
            note=dec.note,
        ),
    )
    ckpts = CheckpointStore(db_path)
    results: list[TaskEvalRow] = []

    for spec in specs:
        run_id = f"{suite_run_id}-{spec.id}"
        kill = KillSwitch()
        plan = (
            plan_builder(spec)
            if plan_builder is not None
            else RunPlan(
                plan_id=spec.id,
                task_text=spec.goal,
                steps=tuple(
                    PlanStep(
                        step_index=s.step_index,
                        description=s.description,
                        action=ClickAction(n=1),
                        irreversible=s.irreversible,
                        gate_kind=s.gate_kind,
                    )
                    for s in spec.steps
                ),
            )
        )
        loop = factory(spec, audit, gates, ckpts, kill)

        stop_evt = asyncio.Event()
        approver: asyncio.Task[None] | None = None
        if auto_approve_harness_gates:

            async def _auto_gate(_run_id: str = run_id, _stop: asyncio.Event = stop_evt) -> None:
                while not _stop.is_set():
                    for rec in gates.list_pending():
                        if rec.request.run_id == _run_id:
                            gates.submit_decision(
                                GateDecision(
                                    gate_id=rec.request.gate_id,
                                    outcome="approve",
                                    decided_by="harness_simulator",
                                    channel="harness_smoke",
                                )
                            )
                    await asyncio.sleep(0.01)

            approver = asyncio.create_task(_auto_gate())

        err_msg = ""
        try:
            report = await loop.execute_plan(run_id=run_id, plan=plan)
            status = report.status
            steps_done = report.steps_completed
            duration_ms = report.duration_ms
            succeeded = status == "COMPLETED"
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            status = "FAILED"
            steps_done = 0
            duration_ms = 0.0
            succeeded = False
        finally:
            stop_evt.set()
            if approver is not None:
                await approver

        audit_rec = audit.get_run_record(run_id)
        integrity = audit.verify_run_integrity(run_id)
        row = TaskEvalRow(
            suite_run_id=suite_run_id,
            mode=mode,
            task_id=spec.id,
            category=spec.category,
            target_class=spec.target_class,
            run_id=run_id,
            verifiable_attempt=(len(audit_rec.steps) > 0 and integrity.valid),
            succeeded=succeeded,
            status=status,
            steps_total=len(spec.steps),
            steps_completed=steps_done,
            gate_count=len(audit_rec.gates),
            tas_seconds=_compute_tas_seconds(audit, gates, run_id),
            duration_ms=duration_ms,
            cost_usd=audit_rec.cost_usd,
            inv1_violations=audit.count_ungated_irreversible(),
            inv6_valid=integrity.valid,
            error=err_msg,
            ts_utc=datetime.now(UTC).isoformat(),
        )
        store.record(row)
        results.append(row)

    return results