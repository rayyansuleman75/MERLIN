"""MERLIN terminal operator CLI (CLI-01, CLI-02, EI-UI-1/2)."""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO

from dotenv import load_dotenv
from pydantic import ValidationError

from merlin.clients.cli.params import (
    CliInputError,
    load_rows_file,
    merge_row_context,
    parse_param_pairs,
)
from merlin.clients.cli.renderer import CliProgressRenderer
from merlin.core.audit import AuditStore
from merlin.core.gates import GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, RunPlan, RunReport
from merlin.core.planning import (
    BlockedPlan,
    DagPlan,
    ToolRegistry,
    load_tool_registry,
    plan_task,
)
from merlin.core.playbook import PlaybookError, PlaybookStore, PlaybookV1
from merlin.core.replay import ReplayExecutor, ReplayReport
from merlin.pool import CallLedger, ModelRouter, load_pool_config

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
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="SQLite database path.",
    )
    return parser


async def submit_replay(
    playbook: PlaybookV1,
    *,
    db_path: Path,
    renderer: CliProgressRenderer,
    replay_factory: ReplayFactory,
    params: dict[str, Any] | None = None,
    run_id: str | None = None,
    row_index: int | None = None,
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
    executor = replay_factory(audit, gates, kill_switch, renderer)
    active_run_id = run_id or f"replay-{uuid.uuid4().hex[:12]}"
    renderer.render_task_header(f"replay:{playbook.name}", row_index=row_index)
    report = await executor.replay(run_id=active_run_id, playbook=playbook, params=params)
    renderer._write(
        f"REPLAY [{report.status}] playbook={report.playbook_name} | "
        f"steps={report.steps_completed}/{report.steps_total} | llm_calls={report.llm_calls} | "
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

    if args.command == "replay":
        try:
            replay_params = parse_param_pairs(args.param)
            replay_rows: list[dict[str, Any]] | None = (
                load_rows_file(args.rows_file) if args.rows_file is not None else None
            )
            pb_store = PlaybookStore()
            playbook = pb_store.load(args.playbook)
        except (CliInputError, PlaybookError) as exc:
            renderer._write(f"INPUT ERROR: {exc}")
            return 1
        if replay_factory is None:
            renderer._write("No runtime replay factory wired; supply replay_factory in driver.")
            return 1
        replay_contexts = (
            [merge_row_context(replay_params, r) for r in replay_rows]
            if replay_rows
            else [replay_params]
        )
        replay_ok = True
        for replay_idx, ctx in enumerate(replay_contexts, start=1):
            replay_tag = replay_idx if replay_rows is not None else None
            rep = asyncio.run(
                submit_replay(
                    playbook,
                    db_path=args.db,
                    renderer=renderer,
                    replay_factory=replay_factory,
                    params=ctx,
                    row_index=replay_tag,
                )
            )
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

    renderer._write(
        "Use --dry-plan to generate a validated DAG plan, or --plan-file with a runtime runner "
        "(live end-to-end pilot lands in PR #14)."
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))