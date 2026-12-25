"""Generic prompt-driven multi-page web browser, extractor, and summarizer CLI."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
import uuid
from pathlib import Path

from dotenv import load_dotenv

from merlin.clients.cli import prompt_for_task
from merlin.clients.cli.gates_prompt import run_gate_prompt_loop
from merlin.clients.cli.renderer import CliProgressRenderer
from merlin.clients.cli.reports import format_pool_stats, format_run_report
from merlin.core.audit import ArtifactStore, AuditStore
from merlin.core.gates import GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore
from merlin.core.planning import BlockedPlan, load_tool_registry, plan_task
from merlin.core.planning.planner import clarify_if_ambiguous
from merlin.pool import CallLedger, ModelRouter, load_pool_config
from merlin.runtime import MultiBodyRuntime, execute_live_dag


async def _run_async(args: argparse.Namespace) -> int:
    load_dotenv()
    task_text = (args.task or "").strip() or prompt_for_task()
    db_path: Path = args.db
    renderer = CliProgressRenderer()
    registry = load_tool_registry()
    ledger = CallLedger(db_path)
    router = ModelRouter(load_pool_config(), ledger)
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
    run_id = f"web-{uuid.uuid4().hex[:10]}"

    stop_gate = asyncio.Event()
    gate_task = asyncio.create_task(run_gate_prompt_loop(gates, stop_event=stop_gate))
    runtime = MultiBodyRuntime(
        headless=not args.headed,
        router=router,
        artifact_store=ArtifactStore(args.artifacts_dir),
        run_id=run_id,
    )

    try:
        ok, clarified = await clarify_if_ambiguous(task_text, gate_queue=gates, run_id=run_id)
        if not ok:
            renderer._write("ABORTED during pre-execution clarification.")
            return 1
        effective_task = f"{task_text} (Clarification: {clarified})" if clarified else task_text

        renderer.render_task_header(effective_task)
        planned = await plan_task(router, registry, effective_task, request_id=f"plan-{run_id}")
        renderer.render_plan(planned)
        if isinstance(planned, BlockedPlan):
            return 2

        report = await execute_live_dag(
            planned,
            registry,
            runtime,
            audit_store=audit,
            gate_queue=gates,
            checkpoint_store=checkpoints,
            kill_switch=kill_switch,
            run_id=run_id,
            on_event=renderer.handle_event,
        )
    finally:
        stop_gate.set()
        await gate_task
        await runtime.close()

    print("\n" + "=" * 64)
    print(f"STATUS       : {report.status} ({report.steps_completed}/{report.steps_total})")
    print(f"DURATION     : {report.duration_ms:.1f} ms")
    print(f"INVARIANTS   : INV-1={report.inv1_violations} INV-6={report.inv6_valid}")
    print(f"COST         : ${report.cost_usd:.2f}")
    print("--- DELIVERABLES ---")
    if report.outputs:
        for key, val in report.outputs.items():
            if isinstance(val, dict) and isinstance(val.get("text"), str):
                preview = val["text"][:600] + ("..." if len(val["text"]) > 600 else "")
                print(f"[{key}] ({val.get('url', '')}):\n{preview}\n")
            elif isinstance(val, (dict, list)):
                print(f"[{key}]: {json.dumps(val, indent=2, ensure_ascii=False)}")
            else:
                print(f"[{key}]: {val}")
    else:
        print(str(report.final_output))
    print("=" * 64)
    print(format_pool_stats(ledger, load_pool_config()))
    print(format_run_report(audit, run_id=run_id))

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(report.model_dump(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return 0 if report.status == "COMPLETED" else 1


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="MERLIN dynamic real-web browse & extract runner.")
    parser.add_argument("--task", default=None, help="Natural-language web task prompt.")
    parser.add_argument("--headed", action="store_true", help="Show Chromium window live.")
    parser.add_argument("--db", type=Path, default=Path("artifacts/live_web.db"))
    parser.add_argument("--artifacts-dir", type=Path, default=Path("artifacts/audit"))
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON report path.")
    return asyncio.run(_run_async(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())