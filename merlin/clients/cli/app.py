"""MERLIN terminal operator CLI (CLI-01, CLI-02, EI-UI-1/2)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO

from dotenv import load_dotenv
from pydantic import ValidationError

from merlin.clients.cli.control import ControlSignalStore, format_run_status
from merlin.clients.cli.gates_prompt import run_gate_prompt_loop
from merlin.clients.cli.params import (
    CliInputError,
    load_rows_file,
    merge_row_context,
    parse_param_pairs,
)
from merlin.clients.cli.renderer import CliProgressRenderer
from merlin.clients.cli.reports import (
    format_playbook_stats,
    format_pool_stats,
    format_run_report,
)
from merlin.core import PlaybookStore, PlaybookV1, TrajectoryStore, distill_trajectory
from merlin.core.audit import AuditStore
from merlin.core.dsl import TypeAction, parse_action
from merlin.core.dsl.interpolate import InterpolationError
from merlin.core.gates import GateQueue

GATE_SHUTDOWN_TIMEOUT_S = 0.5


async def _stop_gate_loop(
    stop_gate: asyncio.Event,
    gate_task: asyncio.Task[None],
) -> None:
    stop_gate.set()
    done, _pending = await asyncio.wait({gate_task}, timeout=GATE_SHUTDOWN_TIMEOUT_S)
    if not done:
        gate_task.cancel()
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, RunPlan, RunReport
from merlin.core.planning import (
    BlockedPlan,
    DagPlan,
    PlanValidationError,
    ToolRegistry,
    load_tool_registry,
    plan_task,
)
from merlin.core.planning.planner import clarify_if_ambiguous
from merlin.core.playbook import PlaybookError
from merlin.core.replay import ReplayExecutor, ReplayReport
from merlin.evals.live_adapter import build_live_runtime
from merlin.pool import CallLedger, ModelRouter, PoolError, load_pool_config
from merlin.runtime import (
    MultiBodyRuntime,
    UnsupportedLiveToolError,
    dag_to_run_plan,
    execute_live_dag,
)

DEFAULT_DB_PATH = Path("merlin_local.db")

KernelFactory = Callable[
    [AuditStore, GateQueue, CheckpointStore, KillSwitch, CliProgressRenderer],
    KernelLoop,
]
ReplayFactory = Callable[
    [AuditStore, GateQueue, KillSwitch, CliProgressRenderer],
    ReplayExecutor,
]


def prompt_for_task(input_fn: Callable[[str], str] = input) -> str:
    """Read a non-empty natural-language task from terminal stdin."""
    while True:
        raw = input_fn("MERLIN task> ").strip()
        if raw:
            return raw


def load_run_plan_file(path: Path) -> RunPlan:
    """Load and validate a serialized RunPlan JSON file."""
    if not path.is_file():
        raise CliInputError(f"Plan file not found: {path}")
    try:
        return RunPlan.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except ValidationError as exc:
        raise CliInputError(f"Invalid RunPlan schema in {path}: {exc}") from exc


async def run_dry_plan(
    task_text: str,
    *,
    db_path: Path,
    renderer: CliProgressRenderer,
    router: ModelRouter | None = None,
    registry: ToolRegistry | None = None,
) -> int:
    """Generate and validate a DAG plan without executing any tool (exit 0 OK, 2 BLOCKED)."""
    active_router = (
        router
        if router is not None
        else ModelRouter(load_pool_config(), CallLedger(db_path))
    )
    active_registry = registry if registry is not None else load_tool_registry()
    req_id = f"dry-{uuid.uuid4().hex[:10]}"

    renderer.render_task_header(task_text)
    result: DagPlan | BlockedPlan = await plan_task(
        active_router,
        active_registry,
        task_text,
        request_id=req_id,
    )

    for entry in active_router.ledger.list_entries():
        if entry.status == "ok" and entry.request_id.startswith(req_id):
            renderer.render_llm_call(
                provider=entry.provider,
                model=entry.model,
                role=entry.role,
                total_tokens=entry.total_tokens,
                latency_ms=entry.latency_ms,
            )

    renderer.render_plan(result)
    return 0 if isinstance(result, DagPlan) else 2


async def submit_plan_to_kernel(
    plan: RunPlan,
    *,
    db_path: Path,
    renderer: CliProgressRenderer,
    kernel_factory: KernelFactory,
    run_id: str | None = None,
    row_index: int | None = None,
) -> RunReport:
    """Initialize SQLite stores and submit one RunPlan to KernelLoop with live streaming."""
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
    checkpoints = CheckpointStore(db_path)
    kill_switch = KillSwitch()
    loop = kernel_factory(audit, gates, checkpoints, kill_switch, renderer)

    active_run_id = run_id or f"run-{uuid.uuid4().hex[:12]}"
    renderer.render_task_header(plan.task_text, row_index=row_index)
    report = await loop.execute_plan(run_id=active_run_id, plan=plan)
    renderer.render_report(report)
    return report


def _render_live_deliverables(
    outputs: dict[str, Any],
    final_output: Any,
    renderer: CliProgressRenderer,
) -> None:
    renderer._write("--- DELIVERABLES ---")
    if outputs:
        for key, val in outputs.items():
            if isinstance(val, dict) and isinstance(val.get("text"), str):
                preview = val["text"][:600] + ("..." if len(val["text"]) > 600 else "")
                renderer._write(f"[{key}] ({val.get('url', '')}):\n{preview}")
            elif isinstance(val, (dict, list)):
                renderer._write(f"[{key}]: {json.dumps(val, indent=2, ensure_ascii=False)}")
            else:
                renderer._write(f"[{key}]: {val}")
    elif isinstance(final_output, (dict, list)):
        renderer._write(json.dumps(final_output, indent=2, ensure_ascii=False))
    elif final_output is not None:
        renderer._write(str(final_output))


async def run_live_task(
    task_text: str,
    *,
    db_path: Path,
    renderer: CliProgressRenderer,
    headed: bool = False,
    artifacts_dir: Path = Path("artifacts/audit"),
    router: ModelRouter | None = None,
    registry: ToolRegistry | None = None,
    input_fn: Callable[[str], str] = input,
    stream: TextIO | None = None,
    kernel_factory: KernelFactory | None = None,
) -> int:
    """Clarify -> plan full DAG -> execute Web/Desktop/FS/Tools + HITL -> deliverables."""
    active_router = (
        router
        if router is not None
        else ModelRouter(load_pool_config(), CallLedger(db_path))
    )
    active_registry = registry if registry is not None else load_tool_registry()
    req_id = f"live-{uuid.uuid4().hex[:10]}"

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
    checkpoints = CheckpointStore(db_path)
    kill_switch = KillSwitch()
    traj_store = TrajectoryStore(db_path)
    run_id = f"run-{uuid.uuid4().hex[:12]}"

    # Test/custom kernel_factory path stays strictly backward-compatible with Phase 1 tests.
    if kernel_factory is not None:
        renderer.render_task_header(task_text)
        planned = await plan_task(active_router, active_registry, task_text, request_id=req_id)
        renderer.render_plan(planned)
        if isinstance(planned, BlockedPlan):
            return 2
        try:
            run_plan = dag_to_run_plan(planned, active_registry)
        except UnsupportedLiveToolError as exc:
            renderer._write(f"UNSUPPORTED LIVE TOOL: {exc}")
            return 1
        loop = kernel_factory(audit, gates, checkpoints, kill_switch, renderer)
        stop_gate = asyncio.Event()
        gate_task = asyncio.create_task(
            run_gate_prompt_loop(gates, stop_event=stop_gate, stream=stream, input_fn=input_fn)
        )
        try:
            kernel_report = await loop.execute_plan(run_id=run_id, plan=run_plan)
        finally:
            await _stop_gate_loop(stop_gate, gate_task)
        renderer.render_report(kernel_report)
        if kernel_report.status == "COMPLETED":
            entries = traj_store.load_run(run_id)
            if entries:
                has_unparam_literal = any(
                    isinstance(act := parse_action(e.action_json), TypeAction)
                    and bool(act.text)
                    and not act.text.startswith("$")
                    for e in entries
                )
                if has_unparam_literal:
                    renderer._write(
                        "SKIPPED PLAYBOOK SAVE (INV-2): unparameterized literal text "
                        "detected in trajectory."
                    )
                else:
                    pb_name = f"live_{run_id}"
                    pb = distill_trajectory(run_id=run_id, name=pb_name, entries=entries)
                    pb_path = PlaybookStore().save(pb)
                    renderer._write(f"DISTILLED PLAYBOOK: {pb_path}")
        return 0 if kernel_report.status == "COMPLETED" else 1

    # Production operator CLI path: clarify -> plan full 24-tool DAG -> execute_live_dag.
    # Start audit run here only so pre-execution G3 gates satisfy audit_gates FK constraints
    # without colliding with KernelLoop.execute_plan()'s own start_run() in the factory path.
    audit.start_run(run_id=run_id, task_text=task_text, plan_json="{}")
    stop_gate = asyncio.Event()
    gate_task = asyncio.create_task(
        run_gate_prompt_loop(gates, stop_event=stop_gate, stream=stream, input_fn=input_fn)
    )
    runtime: MultiBodyRuntime | None = None
    try:
        from merlin.core.gates import build_g3_request
        from merlin.core.planning.validator import ClarifyPlan

        renderer.render_task_header(task_text)
        try:
            first_plan = await plan_task(
                active_router,
                active_registry,
                task_text,
                request_id=req_id,
                allow_clarify=True,
            )
            if isinstance(first_plan, ClarifyPlan):
                clarify_gid = f"{run_id}-clarify"
                cands = [
                    {"label": f"Q{i + 1}", "question": q}
                    for i, q in enumerate(first_plan.questions)
                ]
                summary = (
                    first_plan.questions[0]
                    if len(first_plan.questions) == 1
                    else "\n".join(
                        f"{i + 1}. {q}" for i, q in enumerate(first_plan.questions)
                    )
                )
                gates.open_gate(
                    build_g3_request(
                        gate_id=clarify_gid,
                        run_id=run_id,
                        step_index=0,
                        intended_action=f"ask_user({first_plan.questions[0]!r})",
                        candidates=cands,
                        question=summary,
                        prompt_purpose="clarify",
                        reason="Clarify goal before execution (FR-INT-05)",
                    )
                )
                c_dec = await gates.wait_for_decision(clarify_gid)
                if c_dec.outcome == "abort":
                    for entry in active_router.ledger.list_entries():
                        if entry.request_id.startswith(req_id):
                            audit.record_llm_call(
                                run_id=run_id,
                                step_index=0,
                                request_id=entry.request_id,
                                provider=entry.provider,
                                model=entry.model,
                                role=entry.role,
                                total_tokens=entry.total_tokens,
                                latency_ms=entry.latency_ms,
                            )
                    audit.finish_run(
                        run_id=run_id,
                        status="ABORTED",
                        report_json=json.dumps({"reason": "aborted_at_clarification"}),
                    )
                    renderer._write("ABORTED during pre-execution clarification.")
                    return 1
                clarified = c_dec.note.strip()
                if c_dec.edited_action is not None:
                    raw_ans = c_dec.edited_action.get("answer")
                    if isinstance(raw_ans, str) and raw_ans.strip():
                        clarified = raw_ans.strip()
                effective_task = (
                    f"{task_text} (Clarification: {clarified})" if clarified else task_text
                )
                if clarified:
                    renderer.render_task_header(effective_task)
                planned = await plan_task(
                    active_router,
                    active_registry,
                    effective_task,
                    request_id=f"{req_id}:clarify-plan",
                    allow_clarify=False,
                )
            else:
                planned = first_plan
        except PlanValidationError as exc:
            audit.finish_run(
                run_id=run_id,
                status="FAILED",
                report_json=json.dumps({"error": str(exc)}),
            )
            renderer._write(f"PLAN VALIDATION FAILED: {exc}")
            return 1
        except PoolError as exc:
            audit.finish_run(
                run_id=run_id,
                status="FAILED",
                report_json=json.dumps({"error": f"{type(exc).__name__}: {exc}"}),
            )
            renderer._write(f"MODEL POOL ERROR: {exc}")
            return 1
        renderer.render_plan(planned)
        if isinstance(planned, BlockedPlan):
            for entry in active_router.ledger.list_entries():
                if entry.request_id.startswith(req_id):
                    audit.record_llm_call(
                        run_id=run_id,
                        step_index=0,
                        request_id=entry.request_id,
                        provider=entry.provider,
                        model=entry.model,
                        role=entry.role,
                        total_tokens=entry.total_tokens,
                        latency_ms=entry.latency_ms,
                    )
            audit.finish_run(
                run_id=run_id,
                status="BLOCKED",
                report_json=planned.model_dump_json(),
            )
            return 2

        stack = build_live_runtime(
            db_path=db_path,
            artifacts_dir=artifacts_dir,
            router=active_router,
            gate_queue=gates,
            headless=not headed,
            run_id=run_id,
        )
        runtime = stack.runtime
        try:
            live_report = await execute_live_dag(
                planned,
                active_registry,
                runtime,
                audit_store=audit,
                gate_queue=gates,
                checkpoint_store=checkpoints,
                kill_switch=kill_switch,
                run_id=run_id,
                pre_run_request_ids=(req_id,),
                on_event=renderer.handle_event,
                trajectory_store=traj_store,
            )
        except PoolError as exc:
            if audit.get_run_record(run_id).status == "RUNNING":
                audit.finish_run(
                    run_id=run_id,
                    status="FAILED",
                    report_json=json.dumps({"error": f"{type(exc).__name__}: {exc}"}),
                )
            renderer._write(f"MODEL POOL ERROR: {exc}")
            return 1
    except BaseException as exc:
        if audit.get_run_record(run_id).status == "RUNNING":
            terminal = (
                "HALTED"
                if isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError))
                else "FAILED"
            )
            audit.finish_run(
                run_id=run_id,
                status=terminal,
                report_json=json.dumps({"error": f"{type(exc).__name__}: {exc}"}),
            )
        raise
    finally:
        await _stop_gate_loop(stop_gate, gate_task)
        if runtime is not None:
            await runtime.close()

    renderer._write(
        f"LIVE [{live_report.status}] run_id={live_report.run_id} | "
        f"steps={live_report.steps_completed}/{live_report.steps_total} | "
        f"duration={live_report.duration_ms:.1f} ms | "
        f"INV-1={live_report.inv1_violations} | INV-6={live_report.inv6_valid} | "
        f"cost=${live_report.cost_usd:.2f}"
    )
    _render_live_deliverables(live_report.outputs, live_report.final_output, renderer)
    return 0 if live_report.status == "COMPLETED" else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="merlin",
        description="MERLIN supervised automation agent CLI (CLI-01/02).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="Submit a task or validated RunPlan to MERLIN.")
    run_cmd.add_argument("--task", default=None, help="Natural-language task text.")
    run_cmd.add_argument(
        "--param",
        action="append",
        default=[],
        help="Key=value parameter (repeatable).",
    )
    run_cmd.add_argument(
        "--rows-file",
        type=Path,
        default=None,
        help="Optional .csv or .json batch parameter rows file.",
    )
    run_cmd.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="SQLite database path for audit, gate queue, checkpoints, and ledger.",
    )
    run_cmd.add_argument(
        "--dry-plan",
        action="store_true",
        help="Generate and validate a JSON DAG plan without executing any tool.",
    )
    run_cmd.add_argument(
        "--live",
        action="store_true",
        help="Plan and execute live across Web/Desktop bodies with terminal gate prompts.",
    )
    run_cmd.add_argument(
        "--headed",
        action="store_true",
        help="Launch visible Chromium browser during --live / replay runs.",
    )
    run_cmd.add_argument(
        "--artifacts-dir",
        type=Path,
        default=Path("artifacts/audit"),
        help="Directory for run-scoped AUD-02 screenshots and artifacts.",
    )
    run_cmd.add_argument(
        "--plan-file",
        type=Path,
        default=None,
        help="Execute a validated RunPlan JSON file through the kernel loop.",
    )

    rep_cmd = sub.add_parser("replay", help="Replay a distilled PlaybookV1 with 0 LLM calls.")
    rep_cmd.add_argument("--playbook", required=True, help="Playbook name or JSON path.")
    rep_cmd.add_argument(
        "--param",
        action="append",
        default=[],
        help="Key=value parameter (repeatable).",
    )
    rep_cmd.add_argument(
        "--rows-file",
        type=Path,
        default=None,
        help="Optional .csv or .json batch parameter rows file.",
    )
    rep_cmd.add_argument(
        "--headed",
        action="store_true",
        help="Launch visible Chromium browser during replay.",
    )
    rep_cmd.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="SQLite database path.",
    )

    stats_cmd = sub.add_parser(
        "pool-stats",
        help="Display per-provider ledger calls, tokens, remaining RPD est., and $0.00 total.",
    )
    stats_cmd.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite ledger DB.")

    report_cmd = sub.add_parser(
        "run-report",
        help="Display complete audit report for a run (latest run if --run-id omitted).",
    )
    report_cmd.add_argument("--run-id", default=None, help="Run ID to inspect.")
    report_cmd.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite audit DB.")

    status_cmd = sub.add_parser(
        "status",
        help="Display run checkpoint, pending gates, and kill-signal status (CLI-04).",
    )
    status_cmd.add_argument("--run-id", default=None, help="Run ID (latest if omitted).")
    status_cmd.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite DB path.")

    kill_cmd = sub.add_parser(
        "kill",
        help="Queue a cross-process kill signal for an active run (CLI-04).",
    )
    kill_cmd.add_argument("--run-id", default=None, help="Run ID (latest if omitted).")
    kill_cmd.add_argument(
        "--reason",
        default="operator CLI kill command",
        help="Reason recorded on the kill signal.",
    )
    kill_cmd.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite DB path.")

    resume_cmd = sub.add_parser(
        "resume",
        help="Resume a halted run idempotently from its last checkpoint (CLI-04, KRN-03).",
    )
    resume_cmd.add_argument("--run-id", required=True, help="Run ID to resume.")
    resume_cmd.add_argument(
        "--plan-file",
        type=Path,
        required=True,
        help="Serialized RunPlan JSON matching the original run.",
    )
    resume_cmd.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite DB path.")

    pb_stats_cmd = sub.add_parser(
        "playbook-stats",
        help="Display per-playbook replay statistics (runs, heals, fails) (FR-PB-08, RPLY-03).",
    )
    pb_stats_cmd.add_argument(
        "--playbook",
        default=None,
        help="Optional playbook name or JSON path (lists all stored playbooks if omitted).",
    )
    pb_stats_cmd.add_argument(
        "--dir",
        type=Path,
        default=Path("playbooks"),
        help="Directory containing stored PlaybookV1 JSON files (default: playbooks).",
    )
    return parser


async def submit_replay(
    playbook: PlaybookV1,
    *,
    db_path: Path,
    renderer: CliProgressRenderer,
    replay_factory: ReplayFactory | None = None,
    headed: bool = False,
    input_fn: Callable[[str], str] = input,
    stream: TextIO | None = None,
    params: dict[str, Any] | None = None,
    run_id: str | None = None,
    row_index: int | None = None,
    playbook_store: PlaybookStore | None = None,
    playbook_ref: str | Path | None = None,
) -> ReplayReport:
    """Execute a PlaybookV1 deterministically with 0 LLM calls and live progress output."""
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
    kill_switch = KillSwitch()
    runtime: MultiBodyRuntime | None = None

    if replay_factory is not None:
        executor = replay_factory(audit, gates, kill_switch, renderer)
    else:
        runtime = MultiBodyRuntime(headless=not headed)
        executor = ReplayExecutor(
            audit_store=audit,
            gate_queue=gates,
            kill_switch=kill_switch,
            act=runtime.act,
            probe=runtime.probe,
            perceive=runtime.perceive,
            on_event=renderer.handle_event,
        )

    stop_gate = asyncio.Event()
    gate_task = asyncio.create_task(
        run_gate_prompt_loop(
            gates,
            stop_event=stop_gate,
            stream=stream,
            input_fn=input_fn,
        )
    )

    active_run_id = run_id or f"replay-{uuid.uuid4().hex[:12]}"
    renderer.render_task_header(f"replay:{playbook.name}", row_index=row_index)
    try:
        report = await executor.replay(run_id=active_run_id, playbook=playbook, params=params)
    finally:
        await _stop_gate_loop(stop_gate, gate_task)
        if runtime is not None:
            await runtime.close()

    updated_pb = (
        playbook_store.update_stats(
            playbook_ref if playbook_ref is not None else playbook.name,
            ran=True,
            failed=(report.status != "COMPLETED"),
        )
        if playbook_store is not None
        else None
    )
    st = updated_pb.provenance.stats if updated_pb is not None else playbook.provenance.stats
    renderer._write(
        f"REPLAY [{report.status}] playbook={report.playbook_name} | "
        f"steps={report.steps_completed}/{report.steps_total} | llm_calls={report.llm_calls} | "
        f"p50={report.p50_step_ms:.1f} ms | "
        f"stats=runs:{st.runs}/heals:{st.heals}/fails:{st.fails} | "
        f"duration={report.duration_ms:.1f} ms | {report.summary}"
    )
    return report


def main(
    argv: Sequence[str] | None = None,
    *,
    stream: TextIO | None = None,
    input_fn: Callable[[str], str] = input,
    router: ModelRouter | None = None,
    registry: ToolRegistry | None = None,
    kernel_factory: KernelFactory | None = None,
    replay_factory: ReplayFactory | None = None,
) -> int:
    """CLI entrypoint returning POSIX exit code (0 OK, 1 error/fail, 2 BLOCKED)."""
    load_dotenv()
    args = _build_parser().parse_args(argv)
    renderer = CliProgressRenderer(stream=stream)

    out_stream = stream if stream is not None else sys.stdout

    if args.command == "playbook-stats":
        pb_dir = Path(args.playbook).parent if (
            args.playbook is not None and Path(args.playbook).is_file()
        ) else args.dir
        try:
            text = format_playbook_stats(PlaybookStore(pb_dir), name_or_path=args.playbook)
        except PlaybookError as exc:
            out_stream.write(f"ERROR: {exc}\n")
            out_stream.flush()
            return 1
        out_stream.write(text + "\n")
        out_stream.flush()
        return 0

    if args.command == "pool-stats":
        if not args.db.exists():
            out_stream.write(f"ERROR: Database not found: {args.db}\n")
            out_stream.flush()
            return 1
        summary = format_pool_stats(CallLedger(args.db), load_pool_config())
        out_stream.write(summary + "\n")
        out_stream.flush()
        return 0

    if args.command == "run-report":
        if not args.db.exists():
            out_stream.write(f"ERROR: Database not found: {args.db}\n")
            out_stream.flush()
            return 1
        try:
            text = format_run_report(AuditStore(args.db), run_id=args.run_id)
        except KeyError as exc:
            out_stream.write(f"ERROR: {exc}\n")
            out_stream.flush()
            return 1
        out_stream.write(text + "\n")
        out_stream.flush()
        return 0

    if args.command == "status":
        if not args.db.exists():
            out_stream.write(f"ERROR: Database not found: {args.db}\n")
            out_stream.flush()
            return 1
        try:
            text = format_run_status(args.db, run_id=args.run_id)
        except KeyError as exc:
            out_stream.write(f"ERROR: {exc}\n")
            out_stream.flush()
            return 1
        out_stream.write(text + "\n")
        out_stream.flush()
        return 0

    if args.command == "kill":
        if not args.db.exists():
            out_stream.write(f"ERROR: Database not found: {args.db}\n")
            out_stream.flush()
            return 1
        target_id = args.run_id
        if target_id is None:
            recent = AuditStore(args.db).list_runs(limit=1)
            if not recent:
                out_stream.write("ERROR: No runs recorded in database.\n")
                out_stream.flush()
                return 1
            target_id = recent[0].run_id
        sig = ControlSignalStore(args.db).request_kill(target_id, reason=args.reason)
        out_stream.write(
            f"KILL SIGNAL QUEUED: run_id={sig.run_id} id={sig.id} reason={sig.reason}\n"
        )
        out_stream.flush()
        return 0

    if args.command == "resume":
        if not args.db.exists():
            out_stream.write(f"ERROR: Database not found: {args.db}\n")
            out_stream.flush()
            return 1
        try:
            plan = load_run_plan_file(args.plan_file)
        except CliInputError as exc:
            renderer._write(f"INPUT ERROR: {exc}")
            return 1

        async def _do_resume() -> RunReport:
            audit = AuditStore(args.db)
            gates = GateQueue(
                args.db,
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
            checkpoints = CheckpointStore(args.db)
            kill_switch = KillSwitch()
            if kernel_factory is not None:
                loop = kernel_factory(audit, gates, checkpoints, kill_switch, renderer)
                report = await loop.resume_plan(run_id=args.run_id, plan=plan)
                renderer.render_report(report)
                return report

            active_router = (
                router
                if router is not None
                else ModelRouter(load_pool_config(), CallLedger(args.db))
            )
            stack = build_live_runtime(
                db_path=args.db,
                router=active_router,
                gate_queue=gates,
                headless=True,
                run_id=args.run_id,
            )
            runtime = stack.runtime
            loop = KernelLoop(
                audit_store=audit,
                gate_queue=gates,
                checkpoint_store=checkpoints,
                kill_switch=kill_switch,
                perceive=runtime.perceive,
                decide=runtime.decide,
                act=runtime.act,
                probe=runtime.probe,
                on_event=renderer.handle_event,
                screenshot_on_gate=runtime.capture_gate_screenshot,
            )
            stop_gate = asyncio.Event()
            gate_task = asyncio.create_task(
                run_gate_prompt_loop(
                    gates,
                    stop_event=stop_gate,
                    stream=stream,
                    input_fn=input_fn,
                )
            )
            try:
                report = await loop.resume_plan(run_id=args.run_id, plan=plan)
            finally:
                await _stop_gate_loop(stop_gate, gate_task)
                await runtime.close()
            renderer.render_report(report)
            return report

        try:
            resume_report = asyncio.run(_do_resume())
        except KeyError as exc:
            out_stream.write(f"ERROR: {exc}\n")
            out_stream.flush()
            return 1
        except PoolError as exc:
            renderer._write(f"MODEL POOL ERROR: {exc}")
            return 1
        return 0 if resume_report.status == "COMPLETED" else 1

    if args.command == "replay":
        try:
            replay_params = parse_param_pairs(args.param)
            replay_rows: list[dict[str, Any]] | None = (
                load_rows_file(args.rows_file) if args.rows_file is not None else None
            )
            pb_candidate = Path(args.playbook)
            pb_store = PlaybookStore(
                pb_candidate.parent if pb_candidate.is_file() else Path("playbooks")
            )
            playbook = pb_store.load(args.playbook)
        except (CliInputError, PlaybookError) as exc:
            renderer._write(f"INPUT ERROR: {exc}")
            return 1
        replay_contexts = (
            [merge_row_context(replay_params, r) for r in replay_rows]
            if replay_rows
            else [replay_params]
        )
        replay_ok = True
        for replay_idx, ctx in enumerate(replay_contexts, start=1):
            replay_tag = replay_idx if replay_rows is not None else None
            try:
                rep = asyncio.run(
                    submit_replay(
                        playbook,
                        db_path=args.db,
                        renderer=renderer,
                        replay_factory=replay_factory,
                        headed=bool(args.headed),
                        input_fn=input_fn,
                        stream=out_stream,
                        params=ctx,
                        row_index=replay_tag,
                        playbook_store=pb_store,
                        playbook_ref=args.playbook,
                    )
                )
            except InterpolationError as exc:
                pb_store.update_stats(args.playbook, ran=True, failed=True)
                renderer._write(f"INPUT ERROR: {exc}")
                return 1
            if rep.status != "COMPLETED":
                replay_ok = False
        return 0 if replay_ok else 1

    if args.command != "run":
        return 1

    try:
        params = parse_param_pairs(args.param)
        rows: list[dict[str, Any]] | None = (
            load_rows_file(args.rows_file) if args.rows_file is not None else None
        )
    except CliInputError as exc:
        renderer._write(f"INPUT ERROR: {exc}")
        return 1

    if args.plan_file is not None:
        try:
            plan = load_run_plan_file(args.plan_file)
        except CliInputError as exc:
            renderer._write(f"INPUT ERROR: {exc}")
            return 1
        if kernel_factory is None:
            renderer._write(
                "No runtime adapter factory wired yet; "
                "use --dry-plan or pilot runner (PR #14)."
            )
            return 1
        contexts = [merge_row_context(params, r) for r in rows] if rows else [params]
        all_ok = True
        for idx, _ctx in enumerate(contexts, start=1):
            row_tag = idx if rows is not None else None
            report = asyncio.run(
                submit_plan_to_kernel(
                    plan,
                    db_path=args.db,
                    renderer=renderer,
                    kernel_factory=kernel_factory,
                    row_index=row_tag,
                )
            )
            if report.status != "COMPLETED":
                all_ok = False
        return 0 if all_ok else 1

    task_text = (args.task or "").strip() or prompt_for_task(input_fn=input_fn)
    if args.dry_plan:
        return asyncio.run(
            run_dry_plan(
                task_text,
                db_path=args.db,
                renderer=renderer,
                router=router,
                registry=registry,
            )
        )

    if args.live:
        return asyncio.run(
            run_live_task(
                task_text,
                db_path=args.db,
                renderer=renderer,
                headed=bool(args.headed),
                artifacts_dir=args.artifacts_dir,
                router=router,
                registry=registry,
                input_fn=input_fn,
                stream=out_stream,
                kernel_factory=kernel_factory,
            )
        )

    renderer._write(
        "Specify --live (execute prompt), --dry-plan (preview DAG), or --plan-file <path>."
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))