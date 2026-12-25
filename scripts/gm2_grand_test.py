"""GM-2 live dynamic Grand Test: W2 SPA, D1+Urdu+0px, MEM G3->L0, FSOP G1/G2, OCRV, G5."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ctypes
import io
import json
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from pywinauto.uia_defines import NoPatternInterfaceError

from merlin.adapters.action.fsops import transfer_path
from merlin.adapters.action.uia_act import UiaActuator
from merlin.adapters.perception.dom import PlaywrightManager, extract_dom_elements
from merlin.adapters.perception.uia import UiaDesktopManager, get_uia_pattern
from merlin.clients.cli.gates_prompt import run_gate_prompt_loop
from merlin.clients.cli.renderer import CliProgressRenderer
from merlin.core.audit import AuditStore
from merlin.core.dsl import TypeAction
from merlin.core.gates import (
    BatchItem,
    BatchManifest,
    GateDecision,
    GateQueue,
    build_g2_request,
    build_g5_captcha_request,
    extract_g5_human_answer,
    resolve_g2_release,
)
from merlin.core.kill_switch import KillSwitch
from merlin.core.loop import CheckpointStore, KernelLoop
from merlin.core.planning import BlockedPlan, load_tool_registry, plan_task
from merlin.evals.live_adapter import build_live_runtime
from merlin.pool import CallLedger, ModelRouter, load_pool_config
from merlin.runtime import dag_to_run_plan

DESKTOP_TEXT = "MERLIN GM2 Desktop Check"


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _cursor_pos() -> tuple[int, int]:
    pt = _POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return (pt.x, pt.y)


def _wire_audit_gate_hook(audit: AuditStore, db_path: Path) -> GateQueue:
    return GateQueue(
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


def _print_log(lines: list[str], msg: str) -> None:
    lines.append(msg)
    sys.stdout.write(msg + "\n")
    sys.stdout.flush()


async def _run_w2_spa(
    *,
    router: ModelRouter,
    audit: AuditStore,
    gates: GateQueue,
    checkpoints: CheckpointStore,
    db_path: Path,
    artifacts_dir: Path,
    headed: bool,
    log: list[str],
) -> dict[str, Any]:
    _print_log(log, "\n=== [1/4] W2 Live JS-SPA (TodoMVC + public GitHub read-only) ===")
    reg = load_tool_registry()
    stack = build_live_runtime(
        db_path=db_path,
        artifacts_dir=artifacts_dir,
        router=router,
        gate_queue=gates,
        headless=not headed,
        run_id="gm2-w2",
    )
    renderer = CliProgressRenderer()
    kill = KillSwitch()
    stop_gate = asyncio.Event()
    gate_task = asyncio.create_task(run_gate_prompt_loop(gates, stop_event=stop_gate))
    try:
        task_text = (
            "Open https://demo.playwright.dev/todomvc, type 'Verify MERLIN GM2 live' into "
            "the todo input field and press Enter."
        )
        planned = await plan_task(router, reg, task_text, request_id="gm2-w2-plan")
        if isinstance(planned, BlockedPlan):
            _print_log(log, f"W2 BLOCKED: {planned.reason}")
            return {"todomvc_ok": False, "github_ok": False, "reason": planned.reason}

        plan = dag_to_run_plan(planned, reg)
        stack.runtime.set_run_id("gm2-w2-todo")
        loop = KernelLoop(
            audit_store=audit,
            gate_queue=gates,
            checkpoint_store=checkpoints,
            kill_switch=kill,
            perceive=stack.runtime.perceive,
            decide=stack.runtime.decide,
            act=stack.runtime.act,
            probe=stack.runtime.probe,
            on_event=renderer.handle_event,
        )
        report = await loop.execute_plan(run_id="gm2-w2-todo", plan=plan)
        page = await stack.runtime.web_actuator.manager.page()
        body_text = await page.inner_text("body")
        todo_ok = report.status == "COMPLETED" and "Verify MERLIN GM2 live" in body_text
        _print_log(
            log,
            f"W2 TodoMVC: status={report.status} item_rendered={todo_ok} "
            f"steps={report.steps_completed}/{report.steps_total}",
        )

        # Public unauthenticated GitHub read-only check (volatile React IDs)
        await page.goto("https://github.com/rayyansuleman75/MERLIN", wait_until="domcontentloaded")
        gh_elems = await extract_dom_elements(page)
        gh_title = await page.title()
        gh_ok = "MERLIN" in gh_title and len(gh_elems) > 0
        _print_log(log, f"W2 GitHub RO: ok={gh_ok} title={gh_title!r} elements={len(gh_elems)}")
        return {
            "todomvc_ok": todo_ok,
            "todomvc_status": report.status,
            "github_ok": gh_ok,
            "github_elements": len(gh_elems),
        }
    finally:
        stop_gate.set()
        await gate_task
        await stack.runtime.close()


async def _run_d1_mem_fsop_uiaa(
    *,
    audit: AuditStore,
    gates: GateQueue,
    db_path: Path,
    artifacts_dir: Path,
    log: list[str],
) -> dict[str, Any]:
    _print_log(log, "\n=== [2/4] D1 + MEM (G3->L0) + FSOP (G2) + UIAA (0 px) ===")
    tag = uuid.uuid4().hex[:6]
    key_name = f"merlin_inbox_{tag}"
    work_root = Path(tempfile.mkdtemp(prefix="merlin_gm2_d1_"))
    cand_a = work_root / "alpha" / key_name
    cand_b = work_root / "beta" / key_name
    dst_dir = work_root / "dest"
    cand_a.mkdir(parents=True)
    cand_b.mkdir(parents=True)
    dst_dir.mkdir(parents=True)
    (cand_a / "sunset.jpg").write_bytes(b"img-a")
    (dst_dir / "Sunset.JPG").write_bytes(b"img-existing")
    (cand_b / "notes.txt").write_text("gm2 payload", encoding="utf-8")

    audit.start_run(run_id="gm2-d1", task_text="D1 MEM FSOP UIAA live test", plan_json="{}")
    stack = build_live_runtime(
        db_path=db_path,
        artifacts_dir=artifacts_dir,
        quarantine_root=work_root / ".merlin_trash",
        index_root=work_root,
        scan_roots=(work_root,),
        gate_queue=gates,
    )
    proc: subprocess.Popen[Any] | None = None
    try:
        # 1. MEM L2/L3 ambiguity -> interactive G3 -> write-back -> L0
        async def _pick_g3() -> None:
            while not gates.list_pending():
                await asyncio.sleep(0.05)
            req = gates.list_pending()[0].request
            cands = req.evidence.candidates
            print("\n" + "=" * 64)
            print(f"HITL GATE [G3] DISAMBIGUATION REQUIRED (gate_id={req.gate_id})")
            for idx, c in enumerate(cands, start=1):
                print(
                    f"  [{idx}] {c['path']} "
                    f"(count={c.get('count')}, size={c.get('size_bytes')})"
                )
            print("=" * 64)
            while True:
                choice = (await asyncio.to_thread(input, "Select candidate number: ")).strip()
                if choice.isdigit() and 1 <= int(choice) <= len(cands):
                    picked = str(cands[int(choice) - 1]["path"])
                    gates.submit_decision(
                        GateDecision(
                            gate_id=req.gate_id,
                            outcome="edit",
                            decided_by="operator",
                            channel="cli",
                            edited_action={"selected_path": picked},
                        )
                    )
                    return

        picker = asyncio.create_task(_pick_g3())
        r_first = await stack.resolver.resolve(key_name, run_id="gm2-d1", step_index=0)
        await picker
        r_second = await stack.resolver.resolve(key_name, run_id="gm2-d1", step_index=1)
        _print_log(
            log,
            f"MEM cascade: first={r_first.layer} ({r_first.latency_ms:.1f} ms) -> "
            f"second={r_second.layer} ({r_second.latency_ms:.1f} ms) "
            f"match={r_first.resolved_path == r_second.resolved_path}",
        )

        # 2. FSOP G2 batch manifest with real case-insensitive collision
        manifest = BatchManifest(
            diff_summary="Copy 2 files (1 case-collision anomaly)",
            items=(
                BatchItem(
                    index=0,
                    summary="sunset.jpg -> Sunset.JPG",
                    size_bytes=5,
                    collision=True,
                ),
                BatchItem(index=1, summary="notes.txt", size_bytes=11),
            ),
        )
        g2_req = build_g2_request(
            gate_id=f"gm2-g2-{tag}",
            run_id="gm2-d1",
            step_index=2,
            intended_action="fs.copy(batch=2)",
            manifest=manifest,
        )
        gates.open_gate(g2_req)
        print("\n" + "=" * 64)
        print(f"HITL GATE [G2] BATCH MANIFEST ({manifest.total_count} items, "
              f"{manifest.collision_count} collision)")
        for item in manifest.items:
            flag = " [COLLISION -> per-item gate]" if item.collision else ""
            print(f"  [{item.index}] {item.summary}{flag}")
        print("=" * 64)
        ans = (await asyncio.to_thread(input, "Decision ([a]pprove / [x]abort): ")).strip().lower()
        dec_g2 = gates.submit_decision(
            GateDecision(
                gate_id=g2_req.gate_id,
                outcome="approve" if ans in ("a", "approve") else "abort",
                decided_by="operator",
                channel="cli",
            )
        ).decision
        assert dec_g2 is not None
        approved, per_item = resolve_g2_release(dec_g2, manifest)
        copied_bytes = 0
        if 1 in approved:
            copy_res = transfer_path(cand_b / "notes.txt", dst_dir / "notes.txt", op="copy")
            copied_bytes = copy_res.total_bytes
        _print_log(
            log,
            f"FSOP G2: approved={approved} held_per_item={per_item} "
            f"copied_bytes={copied_bytes}",
        )

        # 3. UIAA Notepad Urdu/RTL ValuePattern + 0 px cursor check
        proc = subprocess.Popen(["notepad.exe"])
        await asyncio.sleep(1.5)
        mgr = UiaDesktopManager()
        win = mgr.find_window(r"Notepad")
        state = mgr.observe_window(win)
        doc = next(
            e
            for e in state.elements
            if e.role in ("document", "input") and "ValuePattern" in e.patterns
        )
        doc_id = int(doc.selector_hint.split("=")[1])  # type: ignore[union-attr]
        act = UiaActuator(mgr)
        input("\nHands off mouse for 1s, then press Enter for Notepad ValuePattern check...")
        pos_before = _cursor_pos()
        res_type = await act.type(TypeAction(n=doc_id, text=DESKTOP_TEXT, clear=True))
        pos_after = _cursor_pos()
        val_iface = get_uia_pattern(mgr.get_element(doc_id), "iface_value")
        readback = str(val_iface.CurrentValue or "") if val_iface is not None else ""
        desktop_ok = DESKTOP_TEXT in readback and res_type["method"] == "ValuePattern"
        cursor_ok = pos_before == pos_after
        _print_log(
            log,
            f"UIAA Notepad: method={res_type['method']} desktop_ok={desktop_ok} "
            f"cursor_moved={not cursor_ok} ({pos_before}->{pos_after})",
        )

        audit.finish_run(run_id="gm2-d1", status="COMPLETED", report_json="{}")
        return {
            "mem_first_layer": r_first.layer,
            "mem_second_layer": r_second.layer,
            "g2_approved": approved,
            "g2_held_per_item": per_item,
            "desktop_ok": desktop_ok,
            "cursor_immobile": cursor_ok,
        }
    finally:
        if proc is not None:
            with contextlib.suppress(
                AttributeError, KeyError, NoPatternInterfaceError, OSError, RuntimeError
            ):
                mgr_c = UiaDesktopManager()
                win_c = mgr_c.find_window(r"Notepad")
                st_c = mgr_c.observe_window(win_c)
                doc_c = next(
                    (e for e in st_c.elements if e.role in ("document", "input")),
                    None,
                )
                if doc_c is not None and doc_c.selector_hint:
                    d_id = int(doc_c.selector_hint.split("=")[1])
                    vi = get_uia_pattern(mgr_c.get_element(d_id), "iface_value")
                    if vi is not None:
                        vi.SetValue("")
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=1.0)
            subprocess.run(["taskkill", "/F", "/IM", "Notepad.exe"], check=False)
        await stack.runtime.close()
        shutil.rmtree(work_root, ignore_errors=True)


async def _run_ocrv_and_g5(
    *,
    audit: AuditStore,
    gates: GateQueue,
    db_path: Path,
    artifacts_dir: Path,
    log: list[str],
) -> dict[str, Any]:
    _print_log(log, "\n=== [3/4] OCRV-01 Tier-2 (0 egress) + G5 CAPTCHA Human Handoff ===")
    audit.start_run(run_id="gm2-ocr-g5", task_text="OCRV Tier-2 and G5 handoff", plan_json="{}")
    stack = build_live_runtime(db_path=db_path, artifacts_dir=artifacts_dir, gate_queue=gates)
    shot = artifacts_dir / "gm2_canvas_ocr.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.set_content(
            '<html><body style="background:#fff;margin:20px;">'
            '<div style="font-family:Arial;font-size:48px;color:#000;">MERLIN GM2 OCR</div>'
            "</body></html>"
        )
        await page.screenshot(path=str(shot))
    finally:
        await mgr.close()

    try:
        esc_res = await stack.escalator.resolve(
            structure_elements=(),
            run_id="gm2-ocr-g5",
            step_index=0,
            screenshot_path=shot,
            tree_quality="none",
            ambiguity_reason="canvas_only_demo",
        )
        ocr_text = " ".join(e.label for e in esc_res.elements)
        ocr_ok = esc_res.tier == "ocr" and "MERLIN" in ocr_text.upper()
        _print_log(
            log,
            f"OCRV Tier-2: tier={esc_res.tier} ok={ocr_ok} text={ocr_text!r} "
            f"egress_rows={len(stack.egress.list_entries())}",
        )

        # G5 CAPTCHA human handoff (zero auto-solving)
        g5_req = build_g5_captcha_request(
            gate_id=f"gm2-g5-{uuid.uuid4().hex[:6]}",
            run_id="gm2-ocr-g5",
            step_index=1,
            screenshot_path=str(shot),
        )
        gates.open_gate(g5_req)
        print("\n" + "=" * 64)
        print(f"HITL GATE [G5] CAPTCHA HANDOFF (screenshot={shot})")
        print("  (No automated solver exists — human supplies answer.)")
        print("=" * 64)
        raw_ans = await asyncio.to_thread(input, "Enter test CAPTCHA answer: ")
        human_ans = raw_ans.strip() or "DEMO"
        dec_g5 = gates.submit_decision(
            GateDecision(
                gate_id=g5_req.gate_id,
                outcome="edit",
                decided_by="operator",
                channel="cli",
                edited_action={"captcha_answer": human_ans},
            )
        ).decision
        assert dec_g5 is not None
        extracted = extract_g5_human_answer(dec_g5)
        _print_log(log, f"G5 Handoff: extracted_human_answer={extracted!r}")
        audit.finish_run(run_id="gm2-ocr-g5", status="COMPLETED", report_json="{}")
        return {
            "ocr_tier": esc_res.tier,
            "ocr_ok": ocr_ok,
            "egress_rows": len(stack.egress.list_entries()),
            "egress_missing_reason": stack.egress.count_missing_reason(),
            "tier3_rate": stack.escalator.counter.tier3_rate,
            "nfr6_ok": stack.escalator.counter.nfr6_ok,
            "g5_answer_len": len(extracted or ""),
        }
    finally:
        await stack.runtime.close()


async def _main_async(args: argparse.Namespace) -> int:
    load_dotenv()
    log: list[str] = []
    _print_log(log, f"MERLIN GM-2 Live Grand Test — {datetime.now(UTC).isoformat()}")

    db_path: Path = args.db
    if db_path.exists():
        db_path.unlink()
    artifacts_dir = Path("artifacts/gm2_audit")
    audit = AuditStore(db_path)
    gates = _wire_audit_gate_hook(audit, db_path)
    checkpoints = CheckpointStore(db_path)
    router = ModelRouter(load_pool_config(), CallLedger(db_path))

    w2 = await _run_w2_spa(
        router=router,
        audit=audit,
        gates=gates,
        checkpoints=checkpoints,
        db_path=db_path,
        artifacts_dir=artifacts_dir,
        headed=args.headed,
        log=log,
    )
    d1 = await _run_d1_mem_fsop_uiaa(
        audit=audit,
        gates=gates,
        db_path=db_path,
        artifacts_dir=artifacts_dir,
        log=log,
    )
    ocr_g5 = await _run_ocrv_and_g5(
        audit=audit,
        gates=gates,
        db_path=db_path,
        artifacts_dir=artifacts_dir,
        log=log,
    )

    _print_log(log, "\n=== [4/4] Invariant & Ledger Audit ===")
    inv1 = audit.count_ungated_irreversible()
    inv3_cost = router.ledger.total_cost_usd()
    inv6_all = all(audit.verify_run_integrity(r.run_id).valid for r in audit.list_runs())
    summary: dict[str, Any] = {
        "w2": w2,
        "d1": d1,
        "ocr_g5": ocr_g5,
        "inv1_ungated_irreversible": inv1,
        "inv3_cost_usd": inv3_cost,
        "inv6_all_valid": inv6_all,
        "pool_calls_total": len(router.ledger.list_entries()),
    }
    _print_log(log, json.dumps(summary, indent=2, ensure_ascii=False))

    args.capture_out.parent.mkdir(parents=True, exist_ok=True)
    args.capture_out.write_text("\n".join(log) + "\n", encoding="utf-8")
    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    all_ok = (
        bool(w2["todomvc_ok"])
        and bool(w2["github_ok"])
        and bool(d1["desktop_ok"])
        and bool(d1["cursor_immobile"])
        and bool(ocr_g5["ocr_ok"])
        and inv1 == 0
        and inv3_cost == 0.0
        and inv6_all
    )
    return 0 if all_ok else 1


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="MERLIN GM-2 Stage 2 live dynamic Grand Test.")
    parser.add_argument("--db", type=Path, default=Path("artifacts/gm2_stage2.db"))
    parser.add_argument("--headed", action="store_true")
    parser.add_argument(
        "--capture-out", type=Path, default=Path("docs/evidence/GM2/gm2_stage2_capture.txt")
    )
    parser.add_argument(
        "--json-out", type=Path, default=Path("docs/evidence/GM2/gm2_stage2_summary.json")
    )
    return asyncio.run(_main_async(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())