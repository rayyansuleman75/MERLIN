"""Contract tests for CT-DIST (FS-11/§6.6.1-2) and CT-RPLY (FS-12/NFR-2)."""

from __future__ import annotations

from pathlib import Path

from merlin.core import (
    CompactPageState,
    DistillationError,
    ElementRecord,
    PlaybookStore,
    ReplayExecutor,
    TrajectoryStore,
    distill_trajectory,
)
from merlin.core.audit import AuditStore
from merlin.core.dsl import ClickAction, ResultEnvelope, TypeAction
from merlin.core.gates import GateDecision, GateQueue
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop, PlanStep, RunPlan
from merlin.core.verify import ObservationContext, ValueMatchesSpec
from merlin.pool import CallLedger


async def test_ct_dist_and_ct_rply_preserve_gates_rebind_rows_with_zero_llm_calls(
    tmp_path: Path,
) -> None:
    """CT-DIST + CT-RPLY: record -> distill (preserve gate) -> replay x3 rows with 0 LLM rows."""
    db_path = tmp_path / "dist_rply.db"
    audit = AuditStore(db_path)
    llm_ledger = CallLedger(db_path)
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
    typed_values: list[str] = []
    field_value = [""]

    page_snapshot = CompactPageState(
        title="Form",
        url="app://form",
        mode="dom",
        elements=(
            ElementRecord(role="input", label="Account", value="", automation_id="acct"),
            ElementRecord(role="button", label="Submit"),
        ),
    )

    async def perceive() -> CompactPageState:
        return page_snapshot

    async def decide(_s: PlanStep, _r: object) -> ClickAction:
        return ClickAction(n=2)

    async def act(action: object, idx: int) -> ResultEnvelope:
        if isinstance(action, TypeAction):
            field_value[0] = action.text
            typed_values.append(action.text)
            return ResultEnvelope(action_id=f"a-{idx}", verb="type", success=True, latency_ms=1.0)
        return ResultEnvelope(action_id=f"a-{idx}", verb="click", success=True, latency_ms=1.0)

    async def probe() -> ObservationContext:
        return ObservationContext(url="app://form", last_value=field_value[0])

    def auto_approve(event_type: str, payload: dict[str, object]) -> None:
        if event_type == "gate_wait":
            gates.submit_decision(
                GateDecision(
                    gate_id=str(payload["gate_id"]),
                    outcome="approve",
                    decided_by="op",
                    channel="cli",
                )
            )

    verifications = (
        ValueMatchesSpec(expected="ALICE-001"),
        None,
    )
    loop = KernelLoop(
        audit_store=audit,
        gate_queue=gates,
        checkpoint_store=ckpts,
        kill_switch=kill,
        perceive=perceive,
        decide=decide,
        act=act,
        probe=probe,
        on_trajectory=traj_store.record,
        on_event=auto_approve,
        poll_interval_s=0.01,
        poll_timeout_s=0.5,
    )
    pilot_plan = RunPlan(
        plan_id="pilot-1",
        task_text="fill and gated submit",
        steps=(
            PlanStep(
                step_index=0,
                description="type account",
                action=TypeAction(n=1, text="ALICE-001"),
                expect=verifications[0],
            ),
            PlanStep(
                step_index=1,
                description="submit form",
                action=ClickAction(n=2),
                irreversible=True,
                gate_kind="G1",
            ),
        ),
    )
    run_report = await loop.execute_plan(run_id="src-run-1", plan=pilot_plan)
    assert run_report.status == "COMPLETED"

    # Distill with parameterization + 1:1 gate preservation
    entries = traj_store.load_run("src-run-1")
    pb = distill_trajectory(
        run_id="src-run-1",
        name="form_entry",
        entries=entries,
        verifications=verifications,
        compact_pages=(page_snapshot, page_snapshot),
        param_bindings={"ALICE-001": "row.account"},
    )
    assert pb.schema_version == 1
    assert pb.dsl_version == 1
    assert "ALICE-001" not in pb.model_dump_json()  # Literal parameterized
    assert len(pb.gates) == 1 and pb.gates[0].kind == "G1"
    assert pb.steps[1].irreversible is True  # Safety gate preserved verbatim
    assert pb.steps[0].fingerprint is not None and pb.steps[0].fingerprint.automation_id == "acct"

    pb_store = PlaybookStore(tmp_path / "playbooks")
    pb_store.save(pb)
    loaded_pb = pb_store.load("form_entry")

    # Replay across 3 different row inputs with ZERO LLM calls
    ledger_count_before = len(llm_ledger.list_entries())
    executor = ReplayExecutor(
        audit_store=audit,
        gate_queue=gates,
        kill_switch=kill,
        act=act,
        probe=probe,
        on_event=auto_approve,
        poll_interval_s=0.01,
        poll_timeout_s=0.5,
    )
    for row_idx, acct in enumerate(("BOB-101", "CARA-202", "DAN-303")):
        rep = await executor.replay(
            run_id=f"rply-{row_idx}",
            playbook=loaded_pb,
            params={"row": {"account": acct}},
        )
        assert rep.status == "COMPLETED"
        assert rep.llm_calls == 0
        pb_store.update_stats("form_entry", ran=True, failed=False)

    assert len(llm_ledger.list_entries()) == ledger_count_before
    assert typed_values[-3:] == ["BOB-101", "CARA-202", "DAN-303"]
    assert audit.count_ungated_irreversible() == 0
    assert pb_store.load("form_entry").provenance.stats.runs == 3


async def test_ct_rply_verification_remains_active_and_failed_distill_rejected(
    tmp_path: Path,
) -> None:
    """CT-RPLY #1 & CT-DIST: Replay fails when postcondition fails; failed runs do not distill."""
    import pytest

    db_path = tmp_path / "fail_check.db"
    audit = AuditStore(db_path)
    gates = GateQueue(db_path)
    kill = KillSwitch()
    traj = TrajectoryStore(db_path)

    from merlin.core.loop import TrajectoryEntry

    failed_entry = TrajectoryEntry(
        run_id="bad-run",
        step_index=0,
        compact_state="[PAGE]",
        action_json=ClickAction(n=1).model_dump_json(),
        verify_passed=False,
        verify_reason="timeout",
    )
    traj.record(failed_entry)
    with pytest.raises(DistillationError, match="failed step"):
        distill_trajectory(run_id="bad-run", name="bad_pb", entries=traj.load_run("bad-run"))

    # Active verification catches broken postcondition during replay
    ok_entry = failed_entry.model_copy(update={"verify_passed": True, "verify_reason": "ok"})
    pb = distill_trajectory(
        run_id="ok-run",
        name="verify_pb",
        entries=(ok_entry,),
        verifications=(ValueMatchesSpec(expected="NEVER_MATCHES"),),
    )

    async def act(_a: object, idx: int) -> ResultEnvelope:
        return ResultEnvelope(action_id=f"a-{idx}", verb="click", success=True, latency_ms=1.0)

    async def probe() -> ObservationContext:
        return ObservationContext(last_value="SOMETHING_ELSE")

    executor = ReplayExecutor(
        audit_store=audit,
        gate_queue=gates,
        kill_switch=kill,
        act=act,
        probe=probe,
        poll_interval_s=0.01,
        poll_timeout_s=0.05,
    )
    rep = await executor.replay(run_id="rply-fail", playbook=pb)
    assert rep.status == "FAILED"
    assert rep.llm_calls == 0


async def test_ct_dist_m31_hardening_recovered_runs_fu03_redacted_pw_and_inv2_audit(
    tmp_path: Path,
) -> None:
    """M3.1 (DIST-02..04, FU-03): recovered runs, gate IDs, *** secrets, and INV-2 audit."""
    import subprocess
    import sys

    import pytest

    from merlin.core.distiller import audit_playbook_literals, audit_playbooks_dir
    from merlin.core.dsl import FsAction
    from merlin.core.dsl.interpolate import MissingParamError
    from merlin.core.loop import TrajectoryEntry

    repo_root = Path(__file__).resolve().parents[2]
    audit_script = repo_root / "scripts" / "audit_playbooks_inv2.py"

    # FU-03: ignore G2/G3 substrings inside run_id UUIDs
    entries = (
        TrajectoryEntry(
            run_id="run-G3abc-1",
            step_index=0,
            compact_state="[PAGE]",
            action_json=TypeAction(n=1, text="USER-1").model_dump_json(),
            verify_passed=True,
            verify_reason="ok",
        ),
        TrajectoryEntry(
            run_id="run-G3abc-1",
            step_index=1,
            compact_state="[PAGE]",
            action_json=ClickAction(n=2).model_dump_json(),
            verify_passed=False,
            verify_reason="transient fail replaced by replan",
        ),
        TrajectoryEntry(
            run_id="run-G3abc-1",
            step_index=2,
            compact_state="[PAGE]",
            action_json=TypeAction(n=3, text="***").model_dump_json(),
            verify_passed=True,
            verify_reason="read-back matched",
            gate_id="run-G3abc-s2-G2",
        ),
    )

    # Strict failure mode still rejects recovered runs when requested
    with pytest.raises(DistillationError, match="failed step 1"):
        distill_trajectory(
            run_id="run-G3abc-1",
            name="strict_fail",
            entries=entries,
            ignore_recovered_failures=False,
        )

    # Trailing failed step is always rejected even when prior steps passed
    with pytest.raises(DistillationError, match="failed step 1"):
        distill_trajectory(
            run_id="run-incomplete",
            name="incomplete",
            entries=entries[:2],
        )

    # Default DIST-02 mode distills the winning steps, fixes gate kind (G2), & parameterizes ***
    pb = distill_trajectory(
        run_id="run-G3abc-1",
        name="recovered_login",
        entries=entries,
        param_bindings={"USER-1": "row.user"},
        strict_parameterization=True,
    )
    assert [s.id for s in pb.steps] == [1, 2]
    assert pb.gates[0].after_step == 2
    assert pb.gates[0].kind == "G2"
    assert pb.steps[1].gate_kind == "G2"
    assert pb.steps[1].action == TypeAction(n=3, text="$secret_s2")
    assert set(pb.params) == {"row", "secret_s2"}
    assert "***" not in pb.model_dump_json()
    assert audit_playbook_literals(pb) == []

    # Save / list / reload round-trip (DIST-04) + INV-2 CLI audit clean
    pb_dir = tmp_path / "playbooks"
    store = PlaybookStore(pb_dir)
    store.save(pb)
    assert len(store.list_playbooks()) == 1
    assert audit_playbooks_dir(pb_dir) == {}
    ok_proc = subprocess.run(
        [sys.executable, str(audit_script), "--dir", str(pb_dir)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0

    # Replay requires explicit secret_s2 param (never hardcodes credentials)
    db_path = tmp_path / "rply_sec.db"
    audit = AuditStore(db_path)
    gates = GateQueue(db_path)
    kill = KillSwitch()
    replayed_texts: list[str] = []

    async def act(action: object, idx: int) -> ResultEnvelope:
        assert isinstance(action, TypeAction)
        replayed_texts.append(action.text)
        return ResultEnvelope(action_id=f"r-{idx}", verb="type", success=True, latency_ms=1.0)

    async def probe() -> ObservationContext:
        return ObservationContext()

    def _approve_gate(ev: str, payload: dict[str, object]) -> None:
        if ev == "gate_wait":
            gates.submit_decision(
                GateDecision(
                    gate_id=str(payload["gate_id"]),
                    outcome="approve",
                    decided_by="op",
                    channel="cli",
                )
            )

    executor = ReplayExecutor(
        audit_store=audit,
        gate_queue=gates,
        kill_switch=kill,
        act=act,
        probe=probe,
        on_event=_approve_gate,
    )
    with pytest.raises(MissingParamError):
        await executor.replay(run_id="r-missing", playbook=pb, params={"row": {"user": "bob"}})
    assert replayed_texts == ["bob"]
    replayed_texts.clear()

    rep = await executor.replay(
        run_id="r-ok",
        playbook=pb,
        params={"row": {"user": "bob"}, "secret_s2": "runtime-pw"},
    )
    assert rep.status == "COMPLETED"
    assert rep.llm_calls == 0
    assert replayed_texts == ["bob", "runtime-pw"]

    # INV-2 violations caught by strict distiller and CLI audit (DIST-03)
    with pytest.raises(DistillationError, match="INV-2"):
        distill_trajectory(
            run_id="unparam",
            name="bad_unparam",
            entries=(entries[0],),
            strict_parameterization=True,
        )

    bad_pb = pb.model_copy(
        update={
            "name": "bad_literal_pb",
            "steps": (
                pb.steps[0].model_copy(update={"action": TypeAction(n=1, text="RAW_SECRET")}),
                pb.steps[1].model_copy(
                    update={"action": FsAction(op="copy", src="C:\\raw.txt", dst="$undeclared")}
                ),
            ),
        }
    )
    store.save(bad_pb)
    issues = audit_playbooks_dir(pb_dir)
    assert "bad_literal_pb.json" in issues
    bad_proc = subprocess.run(
        [sys.executable, str(audit_script), "--dir", str(pb_dir)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_proc.returncode == 1
    assert "bad_literal_pb.json" in bad_proc.stdout