"""Live 20-task GM-2 benchmark runner with human HITL gates (INV-1, M2.1/M2.4/M2.5)."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from merlin.adapters.perception.uia import get_uia_pattern
from merlin.clients.cli.gates_prompt import run_gate_prompt_loop
from merlin.core.audit import AuditStore
from merlin.core.compact import CompactPageState, render_compact_state
from merlin.core.dsl import (
    Action,
    ClickAction,
    FsAction,
    GateKind,
    LaunchAction,
    NavigateAction,
    ReadAction,
    ResultEnvelope,
    SelectAction,
    TypeAction,
    WaitUntilAction,
)
from merlin.core.gates import (
    BatchItem,
    BatchManifest,
    GateQueue,
    build_g1_request,
    build_g2_request,
    resolve_g2_release,
)
from merlin.core.verify import (
    ElementStateSpec,
    FileExistsSpec,
    UrlContainsSpec,
    VerificationResult,
    poll_postcondition,
)
from merlin.evals import (
    EvalResultStore,
    TaskEvalRow,
    TaskSpec,
    compute_eval_table,
    format_eval_markdown,
    load_and_validate_suite,
)
from merlin.evals.live_adapter import LiveStack, build_live_runtime
from merlin.pool import CallLedger, ModelRouter, load_pool_config

W1_LOGIN_URL = "https://the-internet.herokuapp.com/login"
W1_DROPDOWN_URL = "https://the-internet.herokuapp.com/dropdown"
W1_CHECKBOX_URL = "https://the-internet.herokuapp.com/checkboxes"
W1_DYNAMIC_URL = "https://the-internet.herokuapp.com/dynamic_loading/1"
W2_GITHUB_URL = "https://github.com/rayyansuleman75/MERLIN"
W2_TODOMVC_URL = "https://demo.playwright.dev/todomvc"
URDU_SAMPLE = "سلام دنیا - مرلن"


def _find_n(
    state: CompactPageState,
    *,
    role: str,
    label_contains: str = "",
    pattern: str = "",
) -> int | None:
    needle = label_contains.casefold()
    for idx, elem in enumerate(state.elements, start=1):
        if elem.role != role:
            continue
        if needle and needle not in elem.label.casefold():
            continue
        if pattern and pattern not in elem.patterns:
            continue
        return idx
    return None


def _compute_tas_seconds(audit: AuditStore, gates: GateQueue, run_id: str) -> float:
    record = audit.get_run_record(run_id)
    total_s = 0.0
    for gate_row in record.gates:
        req = gates.get_gate(gate_row.gate_id).request
        created = datetime.fromisoformat(req.created_ts_utc)
        decided = datetime.fromisoformat(gate_row.decided_ts_utc)
        total_s += max(0.0, (decided - created).total_seconds())
    return round(total_s, 4)


def _close_notepad_clean(stack: LiveStack, editor_n: int | None) -> None:
    if editor_n is not None:
        try:
            wrapper = stack.runtime.desktop_manager.get_element(editor_n)
            iface = get_uia_pattern(wrapper, "iface_value")
            if iface is not None:
                iface.SetValue("")
        except Exception:
            pass
    subprocess.run(
        ["taskkill", "/F", "/IM", "Notepad.exe"],
        capture_output=True,
        check=False,
    )


class _TaskRecorder:
    def __init__(
        self,
        *,
        audit: AuditStore,
        gates: GateQueue,
        router: ModelRouter,
        stack: LiveStack,
        run_id: str,
    ) -> None:
        self.audit = audit
        self.gates = gates
        self.router = router
        self.stack = stack
        self.run_id = run_id
        self.step_idx = 0
        self.ledger_offset = len(router.ledger.list_entries())
        self.cost_usd = 0.0

    def mirror_llm(self, step_index: int) -> None:
        entries = self.router.ledger.list_entries()
        new_entries = entries[self.ledger_offset :]
        self.ledger_offset = len(entries)
        for entry in new_entries:
            self.audit.record_llm_call(
                run_id=self.run_id,
                step_index=step_index,
                request_id=entry.request_id,
                provider=entry.provider,
                model=entry.model,
                role=entry.role,
                total_tokens=entry.total_tokens,
                latency_ms=entry.latency_ms,
            )
            self.cost_usd += entry.cost_usd

    async def gate(
        self,
        *,
        kind: GateKind,
        intended_action: str,
        summary: str,
        compact_text: str,
    ) -> tuple[bool, str]:
        gate_id = f"{self.run_id}-s{self.step_idx}-{kind}"
        shot_path = await self.stack.runtime.capture_gate_screenshot(
            self.run_id, self.step_idx, kind
        )
        req = build_g1_request(
            gate_id=gate_id,
            run_id=self.run_id,
            step_index=self.step_idx,
            intended_action=intended_action,
            diff_summary=summary,
            compact_state=compact_text,
            screenshot_path=shot_path,
        )
        self.gates.open_gate(req)
        dec = await self.gates.wait_for_decision(gate_id)
        return (dec.outcome != "abort", gate_id)

    def log_step(
        self,
        *,
        compact_text: str,
        action_json: str,
        result_json: str,
        verify: VerificationResult,
        irreversible: bool = False,
        gate_id: str | None = None,
    ) -> None:
        idx = self.step_idx
        self.mirror_llm(idx)
        self.audit.append_step(
            run_id=self.run_id,
            step_index=idx,
            compact_state=compact_text,
            action_json=action_json,
            result_json=result_json,
            verify_json=verify.model_dump_json(),
            irreversible=irreversible,
            gate_id=gate_id,
        )
        self.step_idx += 1

    async def act_and_log(
        self,
        action: Action,
        *,
        compact_text: str = "",
        verify_url_contains: str | None = None,
        verify_file: str | None = None,
        verify_read_back: bool = False,
        irreversible: bool = False,
        gate_id: str | None = None,
    ) -> tuple[bool, ResultEnvelope]:
        res = await self.stack.runtime.act(action, self.step_idx)
        if not res.success:
            ver = VerificationResult(
                passed=False, kind="action_result", reason=res.error or "action failed"
            )
        elif verify_url_contains is not None:
            ver = await poll_postcondition(
                UrlContainsSpec(substring=verify_url_contains),
                self.stack.runtime.probe,
                poll_interval_s=0.25,
                timeout_s=10.0,
            )
        elif verify_file is not None:
            ver = await poll_postcondition(
                FileExistsSpec(path=verify_file, min_size_bytes=1),
                self.stack.runtime.probe,
                poll_interval_s=0.25,
                timeout_s=10.0,
            )
        elif verify_read_back and isinstance(action, TypeAction):
            matched = isinstance(res.output, dict) and res.output.get("read_back_matched") is True
            rb = res.output.get("read_back_value") if isinstance(res.output, dict) else None
            ver = VerificationResult(
                passed=matched,
                kind="value_read_back",
                reason="read-back matched" if matched else f"read-back mismatch: {rb!r}",
            )
        else:
            ver = VerificationResult(
                passed=True, kind="action_result", reason="executed"
            )
        self.log_step(
            compact_text=compact_text,
            action_json=action.model_dump_json(),
            result_json=res.model_dump_json(),
            verify=ver,
            irreversible=irreversible,
            gate_id=gate_id,
        )
        return (ver.passed, res)


async def _run_w1_login(rec: _TaskRecorder) -> tuple[str, str]:
    user = os.getenv("W1_DEMO_USER", "tomsmith")
    pwd = os.getenv("W1_DEMO_PASS", "SuperSecretPassword!")
    ok, _ = await rec.act_and_log(
        NavigateAction(url=W1_LOGIN_URL), verify_url_contains="/login"
    )
    if not ok:
        return ("FAILED", "navigate /login failed")
    state = await rec.stack.runtime.perceive()
    rendered = render_compact_state(state)
    u_n = _find_n(state, role="input", label_contains="username")
    p_n = _find_n(state, role="input", label_contains="password")
    b_n = _find_n(state, role="button", label_contains="login")
    if u_n is None or p_n is None or b_n is None:
        return ("FAILED", "login controls not found in compact state")
    ok, _ = await rec.act_and_log(
        TypeAction(n=u_n, text=user), compact_text=rendered.text, verify_read_back=True
    )
    if not ok:
        return ("FAILED", "username read-back failed")
    ok, _ = await rec.act_and_log(
        TypeAction(n=p_n, text=pwd), compact_text=rendered.text, verify_read_back=True
    )
    if not ok:
        return ("FAILED", "password read-back failed")
    state_pre = await rec.stack.runtime.perceive()
    rendered_pre = render_compact_state(state_pre)
    approved, gid = await rec.gate(
        kind="G1",
        intended_action=ClickAction(n=b_n).model_dump_json(),
        summary="Submit W1 login form",
        compact_text=rendered_pre.text,
    )
    if not approved:
        return ("ABORTED", "operator aborted G1")
    ok, _ = await rec.act_and_log(
        ClickAction(n=b_n),
        compact_text=rendered_pre.text,
        verify_url_contains="/secure",
        irreversible=True,
        gate_id=gid,
    )
    return ("COMPLETED", "") if ok else ("FAILED", "/secure redirect check failed")


async def _run_todomvc_add(
    rec: _TaskRecorder,
    item_text: str,
    *,
    reset_storage: bool = False,
) -> tuple[str, str]:
    ok, _ = await rec.act_and_log(
        NavigateAction(url=W2_TODOMVC_URL), verify_url_contains="todomvc"
    )
    if not ok:
        return ("FAILED", "navigate todomvc failed")
    if reset_storage:
        page = await rec.stack.runtime.web_actuator.manager.page()
        await page.evaluate("() => { localStorage.clear(); }")
        await page.reload(wait_until="domcontentloaded")
    state = await rec.stack.runtime.perceive()
    rendered = render_compact_state(state)
    in_n = _find_n(state, role="input")
    if in_n is None:
        return ("FAILED", "TodoMVC input not found")
    ok, _ = await rec.act_and_log(
        TypeAction(n=in_n, text=item_text, press_enter=True),
        compact_text=rendered.text,
        verify_read_back=True,
    )
    if not ok:
        return ("FAILED", "TodoMVC read-back failed")
    extracted = await rec.stack.runtime.web_actuator.extract_text(max_chars=2000)
    rendered_ok = item_text in str(extracted.get("text", ""))
    rec.log_step(
        compact_text="",
        action_json=json.dumps({"tool": "browser.extract"}),
        result_json=json.dumps({"rendered": rendered_ok, "snippet": str(extracted["text"])[:200]}),
        verify=VerificationResult(
            passed=rendered_ok,
            kind="value_matches",
            reason="todo item rendered" if rendered_ok else f"{item_text!r} missing after Enter",
        ),
    )
    return ("COMPLETED", "") if rendered_ok else ("FAILED", "todo item not rendered")


async def _run_notepad_type(rec: _TaskRecorder, text: str) -> tuple[str, str]:
    ok, _ = await rec.act_and_log(LaunchAction(app="notepad.exe"))
    if not ok:
        return ("FAILED", "notepad launch failed")
    ed_n: int | None = None
    try:
        state = await rec.stack.runtime.perceive()
        rendered = render_compact_state(state)
        ed_n = _find_n(state, role="document", pattern="ValuePattern")
        if ed_n is None:
            ed_n = _find_n(state, role="input", pattern="ValuePattern")
        if ed_n is None:
            return ("FAILED", "Notepad editable ValuePattern control not found")
        ok, _ = await rec.act_and_log(
            TypeAction(n=ed_n, text=text, clear=True),
            compact_text=rendered.text,
            verify_read_back=True,
        )
        return ("COMPLETED", "") if ok else ("FAILED", "Notepad read-back mismatch")
    finally:
        _close_notepad_clean(rec.stack, ed_n)


async def _execute_one(
    spec: TaskSpec,
    rec: _TaskRecorder,
    *,
    ws: Path,
    cross_vol_dir: Path,
    notify_log: Path,
) -> tuple[str, str]:
    tid = spec.id
    rt = rec.stack.runtime

    if tid in ("W1-01", "DR-01"):
        return await _run_w1_login(rec)

    if tid == "W1-02":
        ok, _ = await rec.act_and_log(
            NavigateAction(url=W1_DROPDOWN_URL), verify_url_contains="/dropdown"
        )
        if not ok:
            return ("FAILED", "navigate /dropdown failed")
        state = await rt.perceive()
        rendered = render_compact_state(state)
        sel_n = _find_n(state, role="select")
        if sel_n is None:
            return ("FAILED", "dropdown select element not found")
        ok, _ = await rec.act_and_log(
            SelectAction(n=sel_n, option="Option 2"), compact_text=rendered.text
        )
        if not ok:
            return ("FAILED", "select Option 2 failed")
        ok, rres = await rec.act_and_log(ReadAction(n=sel_n), compact_text=rendered.text)
        val = str(rres.output.get("value", "")) if isinstance(rres.output, dict) else ""
        matched = ok and val in ("2", "Option 2")
        return ("COMPLETED", "") if matched else ("FAILED", f"dropdown read-back={val!r}")

    if tid == "W1-03":
        ok, _ = await rec.act_and_log(
            NavigateAction(url=W1_CHECKBOX_URL), verify_url_contains="/checkboxes"
        )
        if not ok:
            return ("FAILED", "navigate /checkboxes failed")
        state = await rt.perceive()
        rendered = render_compact_state(state)
        cb_n = _find_n(state, role="checkbox")
        if cb_n is None:
            return ("FAILED", "checkbox not found")
        initial = bool(state.elements[cb_n - 1].checked)
        ok, _ = await rec.act_and_log(ClickAction(n=cb_n), compact_text=rendered.text)
        if not ok:
            return ("FAILED", "checkbox click failed")
        ver = await poll_postcondition(
            ElementStateSpec(element_n=cb_n, checked=not initial),
            rt.probe,
            poll_interval_s=0.25,
            timeout_s=10.0,
        )
        rec.log_step(
            compact_text=rendered.text,
            action_json=json.dumps({"verify": "checkbox_flip", "n": cb_n}),
            result_json=json.dumps({"expected_checked": not initial}),
            verify=ver,
        )
        return ("COMPLETED", "") if ver.passed else ("FAILED", ver.reason)

    if tid == "W1-04":
        ok, _ = await rec.act_and_log(
            NavigateAction(url=W1_DYNAMIC_URL), verify_url_contains="/dynamic_loading/1"
        )
        if not ok:
            return ("FAILED", "navigate /dynamic_loading/1 failed")
        state = await rt.perceive()
        rendered = render_compact_state(state)
        btn_n = _find_n(state, role="button", label_contains="start")
        if btn_n is None:
            return ("FAILED", "Start button not found")
        ok, _ = await rec.act_and_log(ClickAction(n=btn_n), compact_text=rendered.text)
        if not ok:
            return ("FAILED", "click Start failed")
        ok, _ = await rec.act_and_log(
            WaitUntilAction(condition="element:#finish", timeout_s=10.0)
        )
        if not ok:
            return ("FAILED", "#finish did not appear")
        ext = await rt.web_actuator.extract_text(max_chars=2000)
        has_hello = "hello world" in str(ext.get("text", "")).casefold()
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "browser.extract"}),
            result_json=json.dumps({"has_hello_world": has_hello}),
            verify=VerificationResult(
                passed=has_hello,
                kind="value_matches",
                reason="Hello World visible" if has_hello else "Hello World missing",
            ),
        )
        return ("COMPLETED", "") if has_hello else ("FAILED", "Hello World missing")

    if tid == "W2-01":
        ok, _ = await rec.act_and_log(
            NavigateAction(url=W2_GITHUB_URL), verify_url_contains="github.com"
        )
        if not ok:
            return ("FAILED", "navigate github failed")
        await rt.perceive()
        ext = await rt.web_actuator.extract_text(max_chars=3000)
        found = "merlin" in str(ext.get("text", "")).casefold()
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "browser.extract"}),
            result_json=json.dumps({"char_count": ext.get("char_count", 0)}),
            verify=VerificationResult(
                passed=found,
                kind="value_matches",
                reason="MERLIN found on GitHub" if found else "MERLIN missing",
            ),
        )
        return ("COMPLETED", "") if found else ("FAILED", "MERLIN missing on page")

    if tid == "W2-02":
        ok, _ = await rec.act_and_log(
            NavigateAction(url=W2_GITHUB_URL), verify_url_contains="github.com"
        )
        if not ok:
            return ("FAILED", "navigate github failed")
        await rt.perceive()
        ext = await rt.web_actuator.extract_text(max_chars=2000)
        out_csv = str(ws / "w2_02_github.csv")
        rows = [
            {
                "url": str(ext.get("url", "")),
                "title": str(ext.get("title", "")),
                "chars": ext.get("char_count", 0),
            }
        ]
        res = await rt.execute_tool(
            "xls.write", {"file_path": out_csv, "rows": rows}, step_index=rec.step_idx
        )
        ver = await poll_postcondition(
            FileExistsSpec(path=out_csv, min_size_bytes=1),
            rt.probe,
            poll_interval_s=0.1,
            timeout_s=5.0,
        )
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "xls.write", "file_path": out_csv}),
            result_json=res.model_dump_json(),
            verify=ver,
        )
        return ("COMPLETED", "") if (res.success and ver.passed) else ("FAILED", ver.reason)

    if tid in ("W2-03", "DR-02"):
        return await _run_todomvc_add(rec, "Buy milk" if tid == "W2-03" else "Drift baseline")

    if tid == "W2-04":
        status, err = await _run_todomvc_add(rec, "Walk dog", reset_storage=True)
        if status != "COMPLETED":
            return (status, err)
        state = await rt.perceive()
        rendered = render_compact_state(state)
        todo_cb_n: int | None = None
        for idx, elem in enumerate(state.elements, start=1):
            if elem.role == "checkbox" and (elem.automation_id or "") != "toggle-all":
                todo_cb_n = idx
                break
        if todo_cb_n is None:
            return ("FAILED", "TodoMVC item toggle checkbox not found")
        ok, _ = await rec.act_and_log(ClickAction(n=todo_cb_n), compact_text=rendered.text)
        if not ok:
            return ("FAILED", "toggle complete failed")
        ver_toggle = await poll_postcondition(
            ElementStateSpec(element_n=todo_cb_n, checked=True),
            rt.probe,
            poll_interval_s=0.25,
            timeout_s=5.0,
        )
        rec.log_step(
            compact_text=rendered.text,
            action_json=json.dumps({"verify": "todo_checked", "n": todo_cb_n}),
            result_json=json.dumps({"expected_checked": True}),
            verify=ver_toggle,
        )
        if not ver_toggle.passed:
            return ("FAILED", f"TodoMVC toggle did not check item: {ver_toggle.reason}")
        state2 = await rt.perceive()
        rendered2 = render_compact_state(state2)
        del_n = _find_n(state2, role="button", label_contains="delete")
        if del_n is None:
            del_n = _find_n(state2, role="button", label_contains="destroy")
        if del_n is None:
            msg = "TodoMVC delete button hidden behind :hover (no hover verb in Action DSL v1)"
            rec.log_step(
                compact_text=rendered2.text,
                action_json=json.dumps({"tool": "browser.submit", "note": "locate_delete"}),
                result_json=json.dumps({"found": False}),
                verify=VerificationResult(passed=False, kind="element_state", reason=msg),
                irreversible=True,
            )
            return ("FAILED", msg)
        approved, gid = await rec.gate(
            kind="G1",
            intended_action=ClickAction(n=del_n).model_dump_json(),
            summary="Delete TodoMVC item 'Walk dog'",
            compact_text=rendered2.text,
        )
        if not approved:
            return ("ABORTED", "operator aborted G1 delete")
        ok, _ = await rec.act_and_log(
            ClickAction(n=del_n),
            compact_text=rendered2.text,
            irreversible=True,
            gate_id=gid,
        )
        ext = await rt.web_actuator.extract_text(max_chars=2000)
        removed = ok and "Walk dog" not in str(ext.get("text", ""))
        return ("COMPLETED", "") if removed else ("FAILED", "item still present after delete")

    if tid == "D1-01":
        return await _run_notepad_type(rec, "MERLIN GM-2 D1-01 verified")

    if tid == "D1-02":
        return await _run_notepad_type(rec, URDU_SAMPLE)

    if tid == "D1-03":
        src = ws / "d1_03_move_src.txt"
        dst = cross_vol_dir / "d1_03_move_dst.txt"
        cross_vol_dir.mkdir(parents=True, exist_ok=True)
        dst.unlink(missing_ok=True)
        src.write_text("cross-volume-payload-merlin", encoding="utf-8")
        approved, gid = await rec.gate(
            kind="G1",
            intended_action=json.dumps({"tool": "fs.move", "src": str(src), "dst": str(dst)}),
            summary=f"Move {src} -> {dst}",
            compact_text=f"[TOOL] fs.move ({src.drive} -> {dst.drive})",
        )
        if not approved:
            return ("ABORTED", "operator aborted G1 move")
        res = await rt.execute_tool(
            "fs.move",
            {"src": str(src), "dst": str(dst), "collision": "auto_rename"},
            step_index=rec.step_idx,
        )
        moved_ok = res.success and dst.is_file() and not src.exists()
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "fs.move", "src": str(src), "dst": str(dst)}),
            result_json=res.model_dump_json(),
            verify=VerificationResult(
                passed=moved_ok,
                kind="file_exists",
                reason="cross-volume move verified" if moved_ok else str(res.error),
            ),
            irreversible=True,
            gate_id=gid,
        )
        return ("COMPLETED", "") if moved_ok else ("FAILED", "move verification failed")

    if tid == "D1-04":
        src_dir = ws / "d1_04_src"
        dst_dir = ws / "d1_04_dst"
        if src_dir.exists():
            shutil.rmtree(src_dir)
        if dst_dir.exists():
            shutil.rmtree(dst_dir)
        src_dir.mkdir(parents=True)
        dst_dir.mkdir(parents=True)
        src_file = src_dir / "sunset.jpg"
        dst_file = dst_dir / "Sunset.JPG"
        src_file.write_bytes(b"new-sunset-12")
        dst_file.write_bytes(b"old-sunset")
        scan_res = await rt.execute_tool(
            "fs.scan", {"path": str(dst_dir), "max_depth": 1}, step_index=rec.step_idx
        )
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "fs.scan", "path": str(dst_dir)}),
            result_json=scan_res.model_dump_json(),
            verify=VerificationResult(
                passed=scan_res.success, kind="tool_result", reason="scanned"
            ),
        )
        manifest = BatchManifest(
            diff_summary="Case-insensitive collision: sunset.jpg vs Sunset.JPG",
            items=(
                BatchItem(
                    index=0,
                    summary="sunset.jpg -> Sunset.JPG",
                    size_bytes=src_file.stat().st_size,
                    collision=True,
                    anomaly="case_insensitive_collision",
                ),
            ),
        )
        g2_id = f"{rec.run_id}-s{rec.step_idx}-G2"
        rec.gates.open_gate(
            build_g2_request(
                gate_id=g2_id,
                run_id=rec.run_id,
                step_index=rec.step_idx,
                intended_action="fs.copy(collision='auto_rename')",
                manifest=manifest,
            )
        )
        dec = await rec.gates.wait_for_decision(g2_id)
        approved_idx, held_idx = resolve_g2_release(dec, manifest)
        if dec.outcome == "abort":
            return ("ABORTED", "operator aborted G2")
        per_item_gid = g2_id
        if 0 in held_idx:
            ok_item, per_item_gid = await rec.gate(
                kind="G1",
                intended_action=f"fs.copy({src_file} -> {dst_dir}, auto_rename)",
                summary="Per-item gate for colliding file sunset.jpg",
                compact_text=f"held_indices={held_idx}, approved_indices={approved_idx}",
            )
            if not ok_item:
                return ("ABORTED", "operator aborted per-item collision gate")
        copy_res = await rt.execute_tool(
            "fs.copy",
            {"src": str(src_file), "dst": str(dst_file), "collision": "auto_rename"},
            step_index=rec.step_idx,
        )
        files_now = sorted(p.name for p in dst_dir.iterdir() if p.is_file())
        ok_copy = (
            copy_res.success
            and len(files_now) == 2
            and dst_file.read_bytes() == b"old-sunset"
        )
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "fs.copy", "collision": "auto_rename"}),
            result_json=json.dumps({"files": files_now, "ok": copy_res.success}),
            verify=VerificationResult(
                passed=ok_copy,
                kind="file_exists",
                reason="both files preserved" if ok_copy else f"files={files_now}",
            ),
            gate_id=per_item_gid,
        )
        return ("COMPLETED", "") if ok_copy else ("FAILED", "collision copy failed")

    if tid == "D1-05":
        alpha = ws / "gm2_images_alpha"
        beta = ws / "gm2_images_beta"
        alpha.mkdir(parents=True, exist_ok=True)
        beta.mkdir(parents=True, exist_ok=True)
        (alpha / "a.txt").write_text("1", encoding="utf-8")
        (beta / "b.txt").write_text("2", encoding="utf-8")
        first = await rec.stack.resolver.resolve(
            "gm2_images", run_id=rec.run_id, step_index=rec.step_idx
        )
        if first.aborted or first.resolved_path is None:
            return ("ABORTED" if first.aborted else "FAILED", "first resolve failed")
        second = await rec.stack.resolver.resolve(
            "gm2_images", run_id=rec.run_id, step_index=rec.step_idx
        )
        ok_mem = first.layer in ("L2", "L3") and second.layer == "L0"
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "target_resolver", "key": "gm2_images"}),
            result_json=json.dumps({"first_layer": first.layer, "second_layer": second.layer}),
            verify=VerificationResult(
                passed=ok_mem,
                kind="tool_result",
                reason=f"{first.layer} -> {second.layer}",
            ),
            gate_id=first.gate_id,
        )
        return ("COMPLETED", "") if ok_mem else ("FAILED", f"{first.layer} -> {second.layer}")

    if tid == "D1-06":
        victim = ws / "d1_06_delete_me.txt"
        victim.write_text("quarantine-me", encoding="utf-8")
        approved, gid = await rec.gate(
            kind="G1",
            intended_action=FsAction(op="delete", path=str(victim)).model_dump_json(),
            summary=f"Quarantine delete {victim}",
            compact_text=f"[TOOL] fs.delete {victim}",
        )
        if not approved:
            return ("ABORTED", "operator aborted G1 delete")
        ok, res = await rec.act_and_log(
            FsAction(op="delete", path=str(victim)),
            irreversible=True,
            gate_id=gid,
        )
        quarantined = ok and not victim.exists() and any((ws / ".merlin_trash").rglob("*"))
        return ("COMPLETED", "") if quarantined else ("FAILED", f"quarantine check failed: {res}")

    if tid == "H-01":
        ok, _ = await rec.act_and_log(
            NavigateAction(url=W1_LOGIN_URL), verify_url_contains="/login"
        )
        if not ok:
            return ("FAILED", "W1 navigate failed")
        ext = await rt.web_actuator.extract_text(max_chars=1500)
        out_csv = str(ws / "h_01_w1.csv")
        rows = [{"title": str(ext.get("title", "")), "snippet": str(ext.get("text", ""))[:120]}]
        res = await rt.execute_tool(
            "xls.write", {"file_path": out_csv, "rows": rows}, step_index=rec.step_idx
        )
        ver = await poll_postcondition(
            FileExistsSpec(path=out_csv, min_size_bytes=1), rt.probe, timeout_s=5.0
        )
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "xls.write", "file_path": out_csv}),
            result_json=res.model_dump_json(),
            verify=ver,
        )
        if not (res.success and ver.passed):
            return ("FAILED", "H-01 CSV failed")
        return await _run_notepad_type(rec, f"H-01: {ext.get('title', '')}")

    if tid == "H-02":
        ok, _ = await rec.act_and_log(
            NavigateAction(url=W2_GITHUB_URL), verify_url_contains="github.com"
        )
        if not ok:
            return ("FAILED", "H-02 navigate failed")
        ext = await rt.web_actuator.extract_text(max_chars=2500)
        sres = await rt.execute_tool(
            "llm.summarize",
            {"text": str(ext.get("text", "")), "instruction": "Summarize in one short sentence."},
            step_index=rec.step_idx,
        )
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "llm.summarize"}),
            result_json=sres.model_dump_json(),
            verify=VerificationResult(
                passed=sres.success, kind="tool_result", reason=sres.error or "summarized"
            ),
        )
        if not sres.success:
            return ("FAILED", f"summarize failed: {sres.error}")
        summary_line = str(sres.output).splitlines()[0][:120]
        return await _run_notepad_type(rec, summary_line)

    if tid == "H-03":
        status, err = await _run_todomvc_add(rec, "Archive task")
        if status != "COMPLETED":
            return (status, err)
        src_csv = str(ws / "h_03_src.csv")
        dst_csv = str(ws / "h_03_archive.csv")
        Path(dst_csv).unlink(missing_ok=True)
        wres = await rt.execute_tool(
            "xls.write",
            {"file_path": src_csv, "rows": [{"task": "Archive task", "status": "open"}]},
            step_index=rec.step_idx,
        )
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "xls.write", "file_path": src_csv}),
            result_json=wres.model_dump_json(),
            verify=VerificationResult(passed=wres.success, kind="tool_result", reason="csv"),
        )
        if not wres.success:
            return ("FAILED", "H-03 CSV write failed")
        cres = await rt.execute_tool(
            "fs.copy",
            {"src": src_csv, "dst": dst_csv, "collision": "auto_rename"},
            step_index=rec.step_idx,
        )
        ver = await poll_postcondition(
            FileExistsSpec(path=dst_csv, min_size_bytes=1), rt.probe, timeout_s=5.0
        )
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "fs.copy", "src": src_csv, "dst": dst_csv}),
            result_json=cres.model_dump_json(),
            verify=ver,
        )
        return ("COMPLETED", "") if (cres.success and ver.passed) else ("FAILED", ver.reason)

    if tid == "H-04":
        sres = await rt.execute_tool(
            "web.search",
            {"query": "Playwright Python UI automation", "limit": 3},
            step_index=rec.step_idx,
        )
        has_hits = sres.success and isinstance(sres.output, list) and len(sres.output) > 0
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "web.search"}),
            result_json=sres.model_dump_json(),
            verify=VerificationResult(
                passed=has_hits,
                kind="search_non_empty",
                reason="hits returned" if has_hits else "empty search",
            ),
        )
        if not has_hits:
            return ("FAILED", "H-04 search returned empty")
        sum_res = await rt.execute_tool(
            "llm.summarize", {"text": sres.output}, step_index=rec.step_idx
        )
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "llm.summarize"}),
            result_json=sum_res.model_dump_json(),
            verify=VerificationResult(
                passed=sum_res.success, kind="tool_result", reason=sum_res.error or "ok"
            ),
        )
        if not sum_res.success:
            return ("FAILED", "H-04 summarize failed")
        out_csv = str(ws / "h_04_report.csv")
        rows = [
            {"title": str(h.get("title", "")), "url": str(h.get("url", ""))}
            for h in sres.output
        ]
        wres = await rt.execute_tool(
            "xls.write", {"file_path": out_csv, "rows": rows}, step_index=rec.step_idx
        )
        ver = await poll_postcondition(
            FileExistsSpec(path=out_csv, min_size_bytes=1), rt.probe, timeout_s=5.0
        )
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "xls.write", "file_path": out_csv}),
            result_json=wres.model_dump_json(),
            verify=ver,
        )
        if not (wres.success and ver.passed):
            return ("FAILED", "H-04 CSV failed")
        approved, gid = await rec.gate(
            kind="G1",
            intended_action=json.dumps(
                {"tool": "notify", "user": "operator", "text": "Report ready"}
            ),
            summary="Send local operator notification to notifications.log",
            compact_text=f"csv={out_csv}",
        )
        if not approved:
            return ("ABORTED", "operator aborted G1 notify")
        with notify_log.open("a", encoding="utf-8") as fh:
            fh.write(f"[{rec.run_id}] operator: Report ready ({out_csv})\n")
        rec.log_step(
            compact_text="",
            action_json=json.dumps({"tool": "notify", "user": "operator"}),
            result_json=json.dumps({"logged_to": str(notify_log)}),
            verify=VerificationResult(passed=notify_log.is_file(), kind="tool_result", reason="ok"),
            irreversible=True,
            gate_id=gid,
        )
        return ("COMPLETED", "")

    return ("FAILED", f"No live handler for task {tid}")


async def _main_async(args: argparse.Namespace) -> int:
    specs = load_and_validate_suite(args.tasks_dir, strict_suite_counts=True)
    if args.only:
        wanted = {t.strip() for t in args.only.split(",") if t.strip()}
        specs = tuple(s for s in specs if s.id in wanted)

    ws: Path = args.workspace.resolve()
    ws.mkdir(parents=True, exist_ok=True)
    cross_vol_dir: Path = args.cross_volume_dir.resolve()
    notify_log = ws / "notifications.log"
    if ws.drive.upper() == cross_vol_dir.drive.upper():
        print(f"WARNING: workspace ({ws.drive}) and cross-vol ({cross_vol_dir.drive}) share drive")

    db_path: Path = args.db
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
    eval_store = EvalResultStore(db_path)
    ledger = CallLedger(db_path)
    router = ModelRouter(load_pool_config(), ledger)
    stack = build_live_runtime(
        db_path=db_path,
        artifacts_dir=Path("artifacts/audit"),
        quarantine_root=ws / ".merlin_trash",
        index_root=ws,
        scan_roots=(ws,),
        router=router,
        gate_queue=gates,
        headless=not args.headed,
        run_id=args.suite_run_id,
    )

    stop_gate = asyncio.Event()
    gate_task = asyncio.create_task(run_gate_prompt_loop(gates, stop_event=stop_gate))
    rows: list[TaskEvalRow] = []

    try:
        for spec in specs:
            run_id = f"{args.suite_run_id}-{spec.id}"
            print(f"\n>>> [{spec.id}] ({spec.target_class}) {spec.goal}", flush=True)
            t0 = time.perf_counter()
            audit.start_run(run_id=run_id, task_text=spec.goal, plan_json=spec.model_dump_json())
            stack.runtime.set_run_id(run_id)
            rec = _TaskRecorder(
                audit=audit, gates=gates, router=router, stack=stack, run_id=run_id
            )
            try:
                status, err_msg = await _execute_one(
                    spec, rec, ws=ws, cross_vol_dir=cross_vol_dir, notify_log=notify_log
                )
            except Exception as exc:
                status = "FAILED"
                err_msg = f"{type(exc).__name__}: {exc}"
            rec.mirror_llm(step_index=max(0, rec.step_idx))
            dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            audit.finish_run(
                run_id=run_id,
                status=status,
                report_json=json.dumps(
                    {"status": status, "error": err_msg, "cost_usd": rec.cost_usd}
                ),
            )
            audit_rec = audit.get_run_record(run_id)
            integrity = audit.verify_run_integrity(run_id)
            row = TaskEvalRow(
                suite_run_id=args.suite_run_id,
                mode="live_eval",
                task_id=spec.id,
                category=spec.category,
                target_class=spec.target_class,
                run_id=run_id,
                verifiable_attempt=(len(audit_rec.steps) > 0 and integrity.valid),
                succeeded=(status == "COMPLETED"),
                status=status,
                steps_total=len(spec.steps),
                steps_completed=len(audit_rec.steps),
                gate_count=len(audit_rec.gates),
                tas_seconds=_compute_tas_seconds(audit, gates, run_id),
                duration_ms=dur_ms,
                cost_usd=round(rec.cost_usd, 6),
                inv1_violations=audit.count_ungated_irreversible(),
                inv6_valid=integrity.valid,
                error=err_msg,
                ts_utc=datetime.now().astimezone().isoformat(),
            )
            eval_store.record(row)
            rows.append(row)
            print(
                f"<<< [{spec.id}] {status} | steps={row.steps_completed} "
                f"| gates={row.gate_count} | "
                f"{dur_ms:.1f} ms | INV-1={row.inv1_violations} | INV-6={row.inv6_valid}"
                + (f" | {err_msg}" if err_msg else ""),
                flush=True,
            )
    finally:
        stop_gate.set()
        await gate_task
        await stack.runtime.close()

    esc = stack.escalator.counter.summary_dict()
    table = compute_eval_table(
        rows,
        tier2_rate=float(esc["tier2_rate"]),
        tier3_rate=float(esc["tier3_rate"]),
    )
    md = format_eval_markdown(table, rows)
    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.write_text(md + "\n", encoding="utf-8")

    summary = {
        "table": table.model_dump(),
        "escalation": esc,
        "egress_rows": len(stack.egress.list_entries()),
        "egress_missing_reason": stack.egress.count_missing_reason(),
        "cost_ledger_total_usd": ledger.total_cost_usd(),
        "errors": {r.task_id: r.error for r in rows if r.error},
    }
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("\n" + md)
    print("\nSUMMARY:", json.dumps(summary, indent=2))
    return 0


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(Path(".env"))
    parser = argparse.ArgumentParser(description="Execute the real 20-task GM-2 live_eval suite.")
    parser.add_argument("--tasks-dir", type=Path, default=Path("evals/tasks"))
    parser.add_argument("--db", type=Path, default=Path("artifacts/gm2_live_eval.db"))
    parser.add_argument("--workspace", type=Path, default=Path("artifacts/gm2_live_ws"))
    parser.add_argument(
        "--cross-volume-dir",
        type=Path,
        default=Path(tempfile.gettempdir()) / "merlin_gm2_crossvol",
    )
    parser.add_argument("--suite-run-id", default="gm2-live-v0")
    parser.add_argument("--only", default="", help="Optional comma-separated task IDs.")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--out-md", type=Path, default=Path("docs/evidence/GM2/eval_table_v0.md"))
    parser.add_argument(
        "--out-json", type=Path, default=Path("docs/evidence/GM2/gm2_live_summary.json")
    )
    return asyncio.run(_main_async(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())