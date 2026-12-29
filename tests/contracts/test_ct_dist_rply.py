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


def test_ct_rply_m32_rebind_3_row_files_and_stats_cli_surface(tmp_path: Path) -> None:
    """M3.2 (RPLY-02, RPLY-03): 3 row-files (.csv/.json) + stats persistence & playbook-stats."""
    import io
    import json

    from merlin.clients.cli import main as cli_main
    from merlin.core.loop import TrajectoryEntry
    from merlin.core.replay import ReplayExecutor

    pb = distill_trajectory(
        run_id="rply-m32-src",
        name="m32_multi_row_pb",
        entries=(
            TrajectoryEntry(
                run_id="rply-m32-src",
                step_index=0,
                compact_state="[PAGE]",
                action_json=TypeAction(n=1, text="SEED_ACCT").model_dump_json(),
                verify_passed=True,
                verify_reason="ok",
            ),
            TrajectoryEntry(
                run_id="rply-m32-src",
                step_index=1,
                compact_state="[PAGE]",
                action_json=ClickAction(n=2).model_dump_json(),
                verify_passed=True,
                verify_reason="ok",
                gate_id="rply-m32-src-s1-G1",
            ),
        ),
        verifications=(ValueMatchesSpec(expected="SEED_ACCT"), None),
        param_bindings={"SEED_ACCT": "row.acct"},
        strict_parameterization=True,
    )

    pb_dir = tmp_path / "pbs"
    pb_path = PlaybookStore(pb_dir).save(pb)

    f1 = tmp_path / "batch1.csv"
    f1.write_text("acct\nACC-01\nACC-02\n", encoding="utf-8")
    f2 = tmp_path / "batch2.json"
    f2.write_text(json.dumps([{"acct": "ACC-03"}, {"acct": "ACC-04"}]), encoding="utf-8")
    f3 = tmp_path / "batch3.csv"
    f3.write_text("acct\nACC-05\n", encoding="utf-8")

    db_path = tmp_path / "m32.db"
    ledger = CallLedger(db_path)
    seen_accts: list[str] = []
    cur_val = [""]

    def replay_factory(
        audit: AuditStore,
        gates: GateQueue,
        kill: KillSwitch,
        _renderer: object,
    ) -> ReplayExecutor:
        async def act(action: object, idx: int) -> ResultEnvelope:
            if isinstance(action, TypeAction):
                cur_val[0] = action.text
                seen_accts.append(action.text)
                return ResultEnvelope(
                    action_id=f"a-{idx}", verb="type", success=True, latency_ms=0.5
                )
            return ResultEnvelope(
                action_id=f"a-{idx}", verb="click", success=True, latency_ms=0.5
            )

        async def probe() -> ObservationContext:
            return ObservationContext(last_value=cur_val[0])

        def _approve(ev: str, p: dict[str, object]) -> None:
            if ev == "gate_wait":
                gates.submit_decision(
                    GateDecision(
                        gate_id=str(p["gate_id"]),
                        outcome="approve",
                        decided_by="op",
                        channel="cli",
                    )
                )

        return ReplayExecutor(
            audit_store=audit,
            gate_queue=gates,
            kill_switch=kill,
            act=act,
            probe=probe,
            on_event=_approve,
            poll_interval_s=0.01,
            poll_timeout_s=0.2,
        )

    ledger_before = len(ledger.list_entries())
    for row_file in (f1, f2, f3):
        out = io.StringIO()
        code = cli_main(
            [
                "replay",
                "--playbook",
                str(pb_path),
                "--rows-file",
                str(row_file),
                "--db",
                str(db_path),
            ],
            stream=out,
            replay_factory=replay_factory,
        )
        assert code == 0
        text = out.getvalue()
        assert "llm_calls=0" in text
        assert "stats=runs:" in text

    assert seen_accts == ["ACC-01", "ACC-02", "ACC-03", "ACC-04", "ACC-05"]
    assert len(ledger.list_entries()) == ledger_before

    reloaded = PlaybookStore(pb_dir).load(pb_path)
    assert reloaded.provenance.stats.runs == 5
    assert reloaded.provenance.stats.fails == 0
    stats_out = io.StringIO()
    assert cli_main(["playbook-stats", "--playbook", str(pb_path)], stream=stats_out) == 0
    assert "m32_multi_row_pb" in stats_out.getvalue()

    bad_f = tmp_path / "bad.csv"
    bad_f.write_text("wrong_col\nX\n", encoding="utf-8")
    err_out = io.StringIO()
    assert (
        cli_main(
            [
                "replay",
                "--playbook",
                str(pb_path),
                "--rows-file",
                str(bad_f),
                "--db",
                str(db_path),
            ],
            stream=err_out,
            replay_factory=replay_factory,
        )
        == 1
    )
    assert "INPUT ERROR" in err_out.getvalue()
    assert PlaybookStore(pb_dir).load(pb_path).provenance.stats.fails == 1


async def test_ct_rply_m32_lazy_vs_always_perceive_and_p50_latency(tmp_path: Path) -> None:
    """M3.2 (RPLY-04, FU-04): lazy perceive gates only; always perceives all; p50 tracked."""
    from merlin.core.loop import TrajectoryEntry
    from merlin.core.replay import ReplayExecutor

    pb = distill_trajectory(
        run_id="rply-m32-lat",
        name="m32_latency_pb",
        entries=(
            TrajectoryEntry(
                run_id="rply-m32-lat",
                step_index=0,
                compact_state="[PAGE]",
                action_json=TypeAction(n=1, text="SEED_ACCT").model_dump_json(),
                verify_passed=True,
                verify_reason="ok",
            ),
            TrajectoryEntry(
                run_id="rply-m32-lat",
                step_index=1,
                compact_state="[PAGE]",
                action_json=ClickAction(n=2).model_dump_json(),
                verify_passed=True,
                verify_reason="ok",
                gate_id="rply-m32-lat-s1-G1",
            ),
        ),
        verifications=(ValueMatchesSpec(expected="SEED_ACCT"), None),
        param_bindings={"SEED_ACCT": "row.acct"},
        strict_parameterization=True,
    )

    cur_val = [""]
    perceive_calls = 0

    async def counting_perceive() -> CompactPageState:
        nonlocal perceive_calls
        perceive_calls += 1
        return CompactPageState(
            title="Form",
            mode="dom",
            elements=(ElementRecord(role="button", label="Submit"),),
        )

    async def fast_act(action: object, idx: int) -> ResultEnvelope:
        if isinstance(action, TypeAction):
            cur_val[0] = action.text
        return ResultEnvelope(action_id=f"f-{idx}", verb="ok", success=True, latency_ms=0.2)

    async def fast_probe() -> ObservationContext:
        return ObservationContext(last_value=cur_val[0])

    db_path = tmp_path / "p_mode.db"
    audit2 = AuditStore(db_path)
    gates2 = GateQueue(db_path)

    def _approve2(ev: str, p: dict[str, object]) -> None:
        if ev == "gate_wait":
            gates2.submit_decision(
                GateDecision(
                    gate_id=str(p["gate_id"]),
                    outcome="approve",
                    decided_by="op",
                    channel="cli",
                )
            )

    lazy_exec = ReplayExecutor(
        audit_store=audit2,
        gate_queue=gates2,
        kill_switch=KillSwitch(),
        act=fast_act,
        probe=fast_probe,
        perceive=counting_perceive,
        perceive_mode="lazy",
        on_event=_approve2,
        poll_interval_s=0.01,
        poll_timeout_s=0.2,
    )
    rep_lazy = await lazy_exec.replay(
        run_id="r-lazy", playbook=pb, params={"row": {"acct": "ACC-99"}}
    )
    assert perceive_calls == 1
    assert len(rep_lazy.step_latencies_ms) == 2
    assert rep_lazy.nfr2_ok is True

    perceive_calls = 0
    always_exec = ReplayExecutor(
        audit_store=audit2,
        gate_queue=gates2,
        kill_switch=KillSwitch(),
        act=fast_act,
        probe=fast_probe,
        perceive=counting_perceive,
        perceive_mode="always",
        on_event=_approve2,
        poll_interval_s=0.01,
        poll_timeout_s=0.2,
    )
    rep_always = await always_exec.replay(
        run_id="r-always", playbook=pb, params={"row": {"acct": "ACC-99"}}
    )
    assert perceive_calls == 2
    assert len(rep_always.step_latencies_ms) == 2


def test_distiller_migrates_result_json_and_parameterizes_ask_user(tmp_path: Path) -> None:
    """Legacy DBs migrate result_json; non-sensitive ask_user exact-matches cleanly (INV-2)."""
    import json
    import sqlite3

    from merlin.core.distiller import TrajectoryStore, audit_playbook_literals
    from merlin.core.dsl import AskUserAction, ResultEnvelope
    from merlin.core.loop import TrajectoryEntry

    db_path = tmp_path / "legacy_traj.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE run_trajectories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                step_index INTEGER NOT NULL CHECK (step_index >= 0),
                compact_state TEXT NOT NULL,
                action_json TEXT NOT NULL,
                verify_passed INTEGER NOT NULL CHECK (verify_passed IN (0, 1)),
                verify_reason TEXT NOT NULL,
                gate_id TEXT,
                recorded_ts_utc TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO run_trajectories (
                run_id, step_index, compact_state, action_json,
                verify_passed, verify_reason, gate_id, recorded_ts_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "r-old",
                0,
                "[PAGE]",
                ClickAction(n=1).model_dump_json(),
                1,
                "ok",
                None,
                "2026-12-28T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    store = TrajectoryStore(db_path)
    old_entries = store.load_run("r-old")
    assert len(old_entries) == 1
    assert old_entries[0].result_json is None

    def _ask_res(ans: str, *, sensitive: bool = False) -> str:
        return ResultEnvelope(
            action_id="a",
            verb="ask_user",
            success=True,
            output={"answer": ans, "is_password": sensitive, "sensitive": sensitive},
            latency_ms=0.0,
        ).model_dump_json()

    run_id = "r-ask-dist"
    entries = (
        TrajectoryEntry(
            run_id=run_id,
            step_index=0,
            compact_state="[PAGE]",
            action_json=AskUserAction(question="Email?").model_dump_json(),
            verify_passed=True,
            verify_reason="operator provided G3 clarification",
            gate_id=f"{run_id}-s0-G3",
            result_json=_ask_res("ali@example.com"),
        ),
        TrajectoryEntry(
            run_id=run_id,
            step_index=1,
            compact_state="[PAGE]",
            action_json=TypeAction(n=2, text="ali@example.com").model_dump_json(),
            verify_passed=True,
            verify_reason="ok",
        ),
        TrajectoryEntry(
            run_id=run_id,
            step_index=2,
            compact_state="[PAGE]",
            action_json=AskUserAction(question="Pick 1 or 2?").model_dump_json(),
            verify_passed=True,
            verify_reason="operator provided G3 clarification",
            gate_id=f"{run_id}-s2-G3",
            result_json=_ask_res("1"),
        ),
        TrajectoryEntry(
            run_id=run_id,
            step_index=3,
            compact_state="[PAGE]",
            action_json=TypeAction(n=3, text="file_1.csv").model_dump_json(),
            verify_passed=True,
            verify_reason="ok",
        ),
        TrajectoryEntry(
            run_id=run_id,
            step_index=4,
            compact_state="[PAGE]",
            action_json=AskUserAction(question="Password?").model_dump_json(),
            verify_passed=True,
            verify_reason="operator provided G3 clarification",
            gate_id=f"{run_id}-s4-G3",
            result_json=_ask_res("***", sensitive=True),
        ),
        TrajectoryEntry(
            run_id=run_id,
            step_index=5,
            compact_state="[PAGE]",
            action_json=TypeAction(n=4, text="***").model_dump_json(),
            verify_passed=True,
            verify_reason="ok",
        ),
    )
    for e in entries:
        store.record(e)

    loaded = store.load_run(run_id)
    assert loaded[0].result_json is not None
    assert json.loads(loaded[0].result_json)["output"]["answer"] == "ali@example.com"

    pb = distill_trajectory(
        run_id=run_id,
        name="ask_user_param_pb",
        entries=loaded,
        verifications=(None, ValueMatchesSpec(expected="ali@example.com"), None, None, None, None),
        strict_parameterization=False,
    )
    step_email = pb.steps[1].action
    step_email_ver = pb.steps[1].verify
    step_file = pb.steps[3].action
    step_secret = pb.steps[5].action
    assert isinstance(step_email, TypeAction) and step_email.text == "$user_input_s0"
    assert isinstance(step_email_ver, ValueMatchesSpec)
    assert step_email_ver.expected == "$user_input_s0"
    # Single-char answer '1' must never corrupt substrings inside 'file_1.csv'.
    assert isinstance(step_file, TypeAction) and step_file.text == "file_1.csv"
    # Sensitive '***' stays on SEC-1-ACT '$secret_s5', never '$user_input_s4'.
    assert isinstance(step_secret, TypeAction) and step_secret.text == "$secret_s5"
    assert pb.params == ("secret_s5", "user_input_s0")
    assert "user_input_s2" not in pb.params
    violations = audit_playbook_literals(pb)
    assert len(violations) == 1 and "step 4" in violations[0]
