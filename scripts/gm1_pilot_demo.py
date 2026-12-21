"""GM-1 Walking Skeleton live pilot: web + desktop -> verify -> distill -> 0-LLM replay."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import sys
import tempfile
from pathlib import Path

from merlin.clients.cli.renderer import CliProgressRenderer
from merlin.core import (
    PlaybookStore,
    ReplayExecutor,
    TrajectoryStore,
    distill_trajectory,
)
from merlin.core.audit import AuditStore
from merlin.core.dsl import LaunchAction, NavigateAction, TypeAction
from merlin.core.gates import GateDecision, GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, PlanStep, RunPlan
from merlin.core.verify import UrlContainsSpec, ValueMatchesSpec
from merlin.pool import CallLedger
from merlin.runtime import MultiBodyRuntime

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_URL = (REPO_ROOT / "tests" / "fixtures" / "web" / "simple_form.html").as_uri()
EVIDENCE_PATH = REPO_ROOT / "docs" / "evidence" / "GM1" / "gm1_pilot_capture.txt"


class _TeeStream:
    """Mirrors output to stdout and captures an evidence transcript."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def write(self, text: str) -> int:
        sys.stdout.write(text)
        self.lines.append(text)
        return len(text)

    def flush(self) -> None:
        sys.stdout.flush()


async def run_pilot() -> int:
    if sys.platform != "win32":
        print("GM-1 live pilot requires Windows UIA.")
        return 1

    tee = _TeeStream()
    renderer = CliProgressRenderer(stream=tee)  # type: ignore[arg-type]

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        db_path = tmp_dir / "gm1_pilot.db"
        audit = AuditStore(db_path)
        ledger = CallLedger(db_path)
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
        kill = KillSwitch()
        traj_store = TrajectoryStore(db_path)
        runtime = MultiBodyRuntime(headless=True)

        def on_kernel_event(event_type: str, payload: dict[str, object]) -> None:
            renderer.handle_event(event_type, payload)
            if event_type == "gate_wait":
                gid = str(payload["gate_id"])
                gates.submit_decision(
                    GateDecision(
                        gate_id=gid,
                        outcome="approve",
                        decided_by="operator",
                        channel="cli",
                        note="GM-1 pilot approved",
                    )
                )

        loop = KernelLoop(
            audit_store=audit,
            gate_queue=gates,
            checkpoint_store=ckpts,
            kill_switch=kill,
            perceive=runtime.perceive,
            decide=runtime.decide,
            act=runtime.act,
            probe=runtime.probe,
            on_trajectory=traj_store.record,
            on_event=on_kernel_event,
            poll_interval_s=0.1,
            poll_timeout_s=5.0,
        )

        # Locate Windows 11 Notepad's Document/Input element dynamically on first desktop step
        pilot_value = "MERLIN-GM1-PILOT"
        plan = RunPlan(
            plan_id="gm1-pilot-plan",
            task_text="Fill web form field then write verified value to Windows Notepad",
            steps=(
                PlanStep(
                    step_index=0,
                    description="Open local W1 test portal",
                    action=NavigateAction(url=FIXTURE_URL),
                    expect=UrlContainsSpec(substring="simple_form.html"),
                ),
                PlanStep(
                    step_index=1,
                    description="Type pilot value into web Account field [1]",
                    action=TypeAction(n=1, text=pilot_value),
                    expect=ValueMatchesSpec(element_n=1, expected=pilot_value),
                ),
                PlanStep(
                    step_index=2,
                    description="Launch Windows Notepad (D1)",
                    action=LaunchAction(app="notepad.exe"),
                ),
            ),
        )

        try:
            renderer.render_task_header(plan.task_text)
            report = await loop.execute_plan(run_id="gm1-run-1", plan=plan)
            renderer.render_report(report)
            if report.status != "COMPLETED":
                return 1

            # Inspect live Notepad tree dynamically to find writable Document/Edit element index
            desk_state = await runtime.perceive()
            doc_idx = next(
                (
                    i
                    for i, elem in enumerate(desk_state.elements, start=1)
                    if elem.role in ("document", "input") and "ValuePattern" in elem.patterns
                ),
                None,
            )
            if doc_idx is None:
                renderer._write("ERROR: Notepad writable Document/Edit element not found")
                return 1

            # Execute gated desktop write step via a second tracked step run
            desk_plan = RunPlan(
                plan_id="gm1-desktop-step",
                task_text="Write verified value into Notepad via ValuePattern",
                steps=(
                    PlanStep(
                        step_index=0,
                        description=f"Type into Notepad element [{doc_idx}] (G1 gated)",
                        action=TypeAction(n=doc_idx, text=pilot_value),
                        expect=ValueMatchesSpec(
                            element_n=doc_idx,
                            expected=pilot_value,
                            exact=False,
                        ),
                        irreversible=True,
                        gate_kind="G1",
                    ),
                ),
            )
            # Reset machine cleanly & execute gated desktop step
            desk_report = await loop.execute_plan(run_id="gm1-run-2", plan=desk_plan)
            renderer.render_report(desk_report)
            if desk_report.status != "COMPLETED":
                return 1

            # Distill both trajectories into one unified PlaybookV1
            combined_entries = (
                *traj_store.load_run("gm1-run-1"),
                *traj_store.load_run("gm1-run-2"),
            )
            pb = distill_trajectory(
                run_id="gm1-run-1+2",
                name="gm1_pilot_web_desktop",
                entries=combined_entries,
                verifications=(
                    UrlContainsSpec(substring="simple_form.html"),
                    ValueMatchesSpec(element_n=1, expected=pilot_value),
                    None,
                    ValueMatchesSpec(element_n=doc_idx, expected=pilot_value, exact=False),
                ),
                param_bindings={pilot_value: "row.value"},
            )
            pb_store = PlaybookStore(tmp_dir / "playbooks")
            pb_path = pb_store.save(pb)
            renderer._write(
                f"DISTILLED: {pb.name} (schema={pb.schema_version}, dsl={pb.dsl_version}, "
                f"steps={len(pb.steps)}, gates={len(pb.gates)}) -> {pb_path.name}"
            )

            # Close first Notepad and prove clean zero-LLM deterministic replay
            with contextlib.suppress(Exception):
                subprocess.run(
                    ["taskkill", "/F", "/IM", "Notepad.exe"],
                    check=False,
                    capture_output=True,
                )
            await asyncio.sleep(0.4)

            llm_before = len(ledger.list_entries())
            executor = ReplayExecutor(
                audit_store=audit,
                gate_queue=gates,
                kill_switch=kill,
                act=runtime.act,
                probe=runtime.probe,
                on_event=on_kernel_event,
                poll_interval_s=0.1,
                poll_timeout_s=5.0,
            )
            replay_rep = await executor.replay(
                run_id="gm1-replay-1",
                playbook=pb_store.load("gm1_pilot_web_desktop"),
                params={"row": {"value": "MERLIN-GM1-REPLAY"}},
            )
            llm_after = len(ledger.list_entries())
            renderer._write(
                f"REPLAY [{replay_rep.status}] llm_calls={replay_rep.llm_calls} "
                f"ledger_delta={llm_after - llm_before} | "
                f"INV1_ungated={audit.count_ungated_irreversible()} | "
                f"INV6_valid={audit.verify_run_integrity('gm1-replay-1').valid}"
            )
            if replay_rep.status != "COMPLETED" or (llm_after - llm_before) != 0:
                return 1
        finally:
            await runtime.close()
            with contextlib.suppress(Exception):
                subprocess.run(
                    ["taskkill", "/F", "/IM", "Notepad.exe"],
                    check=False,
                    capture_output=True,
                )

    EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE_PATH.write_text("".join(tee.lines), encoding="utf-8")
    print(f"Evidence capture written: {EVIDENCE_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_pilot()))