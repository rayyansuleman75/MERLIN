"""Unit tests for VER-01/02, GATE-01, and AUD-01/03 safety spine."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from pathlib import Path

import pytest

from merlin.core.audit import AuditStore
from merlin.core.gates import (
    EvidencePack,
    GateAlreadyDecidedError,
    GateDecision,
    GateNotFoundError,
    GateQueue,
    GateRequest,
)
from merlin.core.verify import (
    ElementStateSpec,
    FileExistsSpec,
    FileHashSpec,
    ObservationContext,
    ObservedElement,
    ProcessExitSpec,
    UrlContainsSpec,
    ValueMatchesSpec,
    evaluate_postcondition,
)


def test_verify_evaluates_all_six_postcondition_classes(tmp_path: Path) -> None:
    sample = tmp_path / "payload.bin"
    data = b"merlin-verify-data"
    sample.write_bytes(data)
    sha256_hex = hashlib.sha256(data).hexdigest()

    ctx = ObservationContext(
        url="portal://app/dashboard",
        elements={
            1: ObservedElement(enabled=True, value="PK-123"),
            2: ObservedElement(enabled=False, checked=True, expanded=False),
        },
        last_value="OK",
        process_exit_code=0,
    )

    assert evaluate_postcondition(UrlContainsSpec(substring="/dashboard"), ctx).passed
    assert not evaluate_postcondition(UrlContainsSpec(substring="/login"), ctx).passed

    assert evaluate_postcondition(ValueMatchesSpec(element_n=1, expected="PK-123"), ctx).passed
    assert evaluate_postcondition(
        ValueMatchesSpec(element_n=1, expected="pk-123", case_sensitive=False), ctx
    ).passed
    assert not evaluate_postcondition(ValueMatchesSpec(element_n=1, expected="WRONG"), ctx).passed

    assert evaluate_postcondition(
        ElementStateSpec(element_n=2, enabled=False, checked=True, expanded=False), ctx
    ).passed
    assert evaluate_postcondition(ElementStateSpec(element_n=99, exists=False), ctx).passed

    assert evaluate_postcondition(FileExistsSpec(path=str(sample), min_size_bytes=5), ctx).passed
    assert not evaluate_postcondition(
        FileExistsSpec(path=str(sample), min_size_bytes=9999), ctx
    ).passed

    assert evaluate_postcondition(
        FileHashSpec(path=str(sample), expected_hex=sha256_hex), ctx
    ).passed
    assert not evaluate_postcondition(
        FileHashSpec(path=str(sample), expected_hex="00" * 32), ctx
    ).passed

    assert evaluate_postcondition(ProcessExitSpec(expected_code=0), ctx).passed
    assert not evaluate_postcondition(ProcessExitSpec(expected_code=1), ctx).passed


async def test_gate_queue_lifecycle_errors_and_audit_hook(tmp_path: Path) -> None:
    audit = AuditStore(tmp_path / "safety.db")
    audit.start_run(run_id="run-1", task_text="submit form", plan_json="{}")

    def hook(req: GateRequest, dec: GateDecision) -> None:
        audit.record_gate_decision(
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
        )

    queue = GateQueue(tmp_path / "safety.db", on_decision=hook)
    req = GateRequest(
        gate_id="g-001",
        run_id="run-1",
        step_index=3,
        kind="G1",
        evidence=EvidencePack(intended_action="click(4)", diff_summary="Submit payment"),
    )
    queue.open_gate(req)
    assert [r.request.gate_id for r in queue.list_pending()] == ["g-001"]

    dec = GateDecision(gate_id="g-001", outcome="approve", decided_by="op", channel="cli")
    queue.submit_decision(dec)
    assert queue.list_pending() == []
    assert (await queue.wait_for_decision("g-001")).outcome == "approve"

    with pytest.raises(GateAlreadyDecidedError):
        queue.submit_decision(dec)
    with pytest.raises(GateNotFoundError):
        queue.get_gate("missing")

    run_rec = audit.get_run_record("run-1")
    assert len(run_rec.gates) == 1
    assert run_rec.gates[0].outcome == "approve"


def test_audit_append_only_triggers_inv1_and_windows_handle_release(tmp_path: Path) -> None:
    db_dir = tmp_path / "audit_tmp"
    db_path = db_dir / "audit.db"
    store = AuditStore(db_path)
    store.start_run(run_id="r-1", task_text="demo", plan_json='{"steps":[]}')
    store.append_step(
        run_id="r-1",
        step_index=0,
        compact_state="[PAGE] title=\"x\" mode=dom",
        action_json='{"verb":"click","n":1}',
        result_json='{"success":true}',
        verify_json='{"passed":true}',
        irreversible=True,
        gate_id="g-1",
    )
    assert store.count_ungated_irreversible() == 0

    store.append_step(
        run_id="r-1",
        step_index=1,
        compact_state="[PAGE] title=\"x\" mode=dom",
        action_json='{"verb":"click","n":2}',
        result_json='{"success":true}',
        verify_json='{"passed":true}',
        irreversible=True,
        gate_id=None,
    )
    assert store.count_ungated_irreversible() == 1

    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE audit_steps SET compact_state = 'hacked' WHERE step_index = 0")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_steps WHERE step_index = 0")
    finally:
        conn.close()

    shutil.rmtree(db_dir)
    assert not db_dir.exists()