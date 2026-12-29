"""Interactive terminal HITL gate prompt (CLI-03, EI-UI-3, INV-4)."""

from __future__ import annotations

import asyncio
import getpass
import json
import sys
from collections.abc import Callable
from typing import TextIO

from merlin.core.dsl import DslParseError, parse_action
from merlin.core.gates import GateDecision, GateQueue, GateRequest

_AI_DRAFT_PREFIX = "/ai"
_UNDO_DRAFT_CMD = "/prev"
_EDIT_DRAFT_CMD = "/edit"
_BINARY_OPTION_PAIRS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"yes", "no"}),
        frozenset({"check", "uncheck"}),
        frozenset({"checked", "unchecked"}),
        frozenset({"on", "off"}),
        frozenset({"enable", "disable"}),
        frozenset({"enabled", "disabled"}),
        frozenset({"true", "false"}),
        frozenset({"agree", "decline"}),
    }
)


_COMPACT_G3_TITLES: dict[str, str] = {
    "clarify": "MERLIN [CLARIFICATION]",
    "input": "MERLIN [INPUT REQUIRED]",
    "draft_confirm": "MERLIN [DRAFT REVIEW]",
}


def render_gate_evidence(request: GateRequest, stream: TextIO) -> None:
    """Display compact prompts for simple G3 questions; full evidence for safety gates."""
    ev = request.evidence
    purpose = ev.prompt_purpose
    if request.kind == "G3" and purpose in _COMPACT_G3_TITLES:
        stream.write("\n" + "-" * 48 + "\n")
        stream.write(f"{_COMPACT_G3_TITLES[purpose]}\n")
        if ev.screenshot_path:
            stream.write(f"  Screenshot: {ev.screenshot_path}\n")
        stream.write("-" * 48 + "\n")
        stream.flush()
        return

    stream.write("\n" + "=" * 64 + "\n")
    stream.write(f"HITL GATE [{request.kind}] REQUIRED  (gate_id={request.gate_id})\n")
    stream.write(f"  Run / Step     : {request.run_id} / step {request.step_index}\n")
    stream.write(f"  Intended Action: {ev.intended_action}\n")
    if ev.diff_summary:
        stream.write(f"  Summary        : {ev.diff_summary}\n")
    if ev.reason:
        stream.write(f"  Reason         : {ev.reason}\n")
    if ev.screenshot_path:
        stream.write(f"  Screenshot     : {ev.screenshot_path}\n")
    if ev.manifest is not None:
        stream.write(f"  Manifest       : {json.dumps(ev.manifest, sort_keys=True)}\n")
    if ev.candidates:
        stream.write(f"  Candidates     : {len(ev.candidates)} item(s)\n")
        for idx, cand in enumerate(ev.candidates, start=1):
            label = cand.get("path") or cand.get("question") or cand.get("label") or str(cand)
            extra = (
                f" (count={cand['count']}, size={cand['size_bytes']})"
                if "count" in cand and "size_bytes" in cand
                else ""
            )
            stream.write(f"    [{idx}] {label}{extra}\n")
    if ev.compact_state:
        stream.write(f"--- Compact State ---\n{ev.compact_state}\n")
    stream.write("=" * 64 + "\n")
    stream.flush()


def prompt_gate_decision_sync(
    request: GateRequest,
    *,
    stream: TextIO | None = None,
    input_fn: Callable[[str], str] = input,
    decided_by: str = "operator",
) -> GateDecision | None:
    """Prompt human operator for approve / edit / abort. Never auto-approves (INV-4)."""
    out = stream if stream is not None else sys.stdout
    render_gate_evidence(request, out)

    if request.kind == "G5":
        while True:
            try:
                ans = input_fn("Enter CAPTCHA answer (or 'abort' to cancel): ").strip()
            except EOFError:
                out.write("Input closed — gate remains parked in GATE_WAIT (INV-4).\n")
                out.flush()
                return None
            if ans.lower() in ("x", "abort"):
                return GateDecision(
                    gate_id=request.gate_id,
                    outcome="abort",
                    decided_by=decided_by,
                    channel="cli",
                    note="Operator aborted G5 CAPTCHA gate",
                )
            if ans:
                return GateDecision(
                    gate_id=request.gate_id,
                    outcome="edit",
                    decided_by=decided_by,
                    channel="cli",
                    edited_action={"captcha_answer": ans},
                )
            out.write("CAPTCHA answer cannot be empty. Enter answer or 'abort'.\n")
            out.flush()

    if request.kind == "G3":
        cands = request.evidence.candidates
        has_paths = any("path" in c for c in cands)
        has_options = (
            bool(cands)
            and not has_paths
            and all("label" in c and "question" not in c for c in cands)
        )
        option_pair = (
            frozenset(str(c["label"]).strip().lower() for c in cands)
            if has_options and len(cands) == 2
            else frozenset()
        )
        is_binary = option_pair in _BINARY_OPTION_PAIRS
        is_sensitive = request.evidence.sensitive
        reader: Callable[[str], str] = (
            getpass.getpass if (is_sensitive and input_fn is input) else input_fn
        )

        if not has_paths and request.evidence.diff_summary:
            out.write("[G3 CLARIFICATION REQUIRED]\n")
            out.write(f"  Question: {request.evidence.diff_summary}\n")
            if is_binary:
                out.write(f"  Options: {cands[0]['label']} / {cands[1]['label']}\n")
            elif has_options:
                for idx, cand in enumerate(cands, start=1):
                    out.write(f"  [{idx}] {cand['label']}\n")
            out.flush()

        while True:
            try:
                if has_paths:
                    prompt_label = f"Select candidate [1-{len(cands)}] (or 'x' abort): "
                elif is_sensitive:
                    prompt_label = "Enter sensitive value (input hidden, or 'x' abort): "
                elif is_binary:
                    prompt_label = (
                        f"Enter ({cands[0]['label']} / {cands[1]['label']}) (or 'x' abort): "
                    )
                elif has_options:
                    prompt_label = (
                        f"Select option [1-{len(cands)}] or exact label (or 'x' abort): "
                    )
                elif not cands and request.evidence.prompt_purpose != "clarify":
                    prompt_label = (
                        f"Enter answer, '{_AI_DRAFT_PREFIX} <msg>', '{_EDIT_DRAFT_CMD}', "
                        f"'{_UNDO_DRAFT_CMD}', or 'x' abort: "
                    )
                else:
                    prompt_label = "Enter clarification answer (or 'x' abort): "
                pick = reader(prompt_label).strip()
            except EOFError:
                out.write("Input closed — gate remains parked in GATE_WAIT (INV-4).\n")
                out.flush()
                return None
            if pick.lower() in ("x", "abort"):
                return GateDecision(
                    gate_id=request.gate_id,
                    outcome="abort",
                    decided_by=decided_by,
                    channel="cli",
                    note="Operator aborted G3 gate",
                )
            if has_paths:
                if pick.isdigit() and 1 <= int(pick) <= len(cands):
                    chosen = cands[int(pick) - 1]
                    return GateDecision(
                        gate_id=request.gate_id,
                        outcome="edit",
                        decided_by=decided_by,
                        channel="cli",
                        edited_action={"selected_path": str(chosen["path"])},
                    )
                out.write(
                    f"Invalid selection. Enter a number in [1-{len(cands)}] or 'x' to abort.\n"
                )
                out.flush()
                continue
            if pick:
                pick_low = pick.lower()
                if is_sensitive and (
                    pick_low.startswith(_AI_DRAFT_PREFIX)
                    or pick_low in (_EDIT_DRAFT_CMD, _UNDO_DRAFT_CMD)
                ):
                    out.write(
                        "AI draft and external editing are disabled on sensitive fields (SEC-1).\n"
                    )
                    out.flush()
                    continue
                if (
                    not has_paths
                    and not cands
                    and not is_sensitive
                    and pick.lower() == _AI_DRAFT_PREFIX
                ):
                    out.write(
                        f"Provide an instruction after '{_AI_DRAFT_PREFIX} '.\n"
                    )
                    out.flush()
                    continue
                if is_binary:
                    pick_lower = pick.lower()
                    if pick_lower == "y" and option_pair == frozenset({"yes", "no"}):
                        resolved = next(
                            str(c["label"])
                            for c in cands
                            if str(c["label"]).strip().lower() == "yes"
                        )
                    elif pick_lower == "n" and option_pair == frozenset({"yes", "no"}):
                        resolved = next(
                            str(c["label"])
                            for c in cands
                            if str(c["label"]).strip().lower() == "no"
                        )
                    else:
                        bin_match = next(
                            (
                                str(c["label"])
                                for c in cands
                                if str(c["label"]).strip().lower() == pick_lower
                            ),
                            None,
                        )
                        if bin_match is None:
                            out.write(
                                f"Invalid choice {pick!r}. Enter '{cands[0]['label']}', "
                                f"'{cands[1]['label']}', or 'x' to abort.\n"
                            )
                            out.flush()
                            continue
                        resolved = bin_match
                elif has_options:
                    if pick.isdigit() and 1 <= int(pick) <= len(cands):
                        resolved = str(cands[int(pick) - 1]["label"])
                    else:
                        label_match = next(
                            (
                                str(c["label"])
                                for c in cands
                                if str(c["label"]).strip().lower() == pick.lower()
                            ),
                            None,
                        )
                        if label_match is None:
                            out.write(
                                f"Invalid option {pick!r}. Enter [1-{len(cands)}], "
                                "an exact option label, or 'x' to abort.\n"
                            )
                            out.flush()
                            continue
                        resolved = label_match
                else:
                    resolved = pick
                return GateDecision(
                    gate_id=request.gate_id,
                    outcome="approve",
                    decided_by=decided_by,
                    channel="cli",
                    note=resolved,
                )
            out.write("Input cannot be empty. Please enter your choice or 'x'.\n")
            out.flush()

    while True:
        try:
            raw = input_fn("Decision ([a]pprove / [e]dit / [x]abort): ").strip().lower()
        except EOFError:
            out.write("Input closed — gate remains parked in GATE_WAIT (INV-4).\n")
            out.flush()
            return None

        if raw in ("a", "approve"):
            return GateDecision(
                gate_id=request.gate_id,
                outcome="approve",
                decided_by=decided_by,
                channel="cli",
            )
        if raw in ("x", "abort", "reject", "n"):
            return GateDecision(
                gate_id=request.gate_id,
                outcome="abort",
                decided_by=decided_by,
                channel="cli",
                note="Operator aborted in terminal",
            )
        if raw in ("e", "edit"):
            while True:
                try:
                    edited_raw = input_fn(
                        "Enter replacement Action (JSON or call syntax, e.g. click(2)): "
                    ).strip()
                except EOFError:
                    out.write("Input closed — gate remains parked in GATE_WAIT (INV-4).\n")
                    out.flush()
                    return None
                try:
                    parsed = parse_action(edited_raw)
                    return GateDecision(
                        gate_id=request.gate_id,
                        outcome="edit",
                        decided_by=decided_by,
                        channel="cli",
                        edited_action=parsed.model_dump(),
                    )
                except DslParseError as exc:
                    out.write(f"Invalid Action DSL ({exc}) — try again.\n")
                    out.flush()
        else:
            out.write("Invalid choice. Enter 'a' (approve), 'e' (edit), or 'x' (abort).\n")
            out.flush()


async def run_gate_prompt_loop(
    gate_queue: GateQueue,
    *,
    stop_event: asyncio.Event,
    stream: TextIO | None = None,
    input_fn: Callable[[str], str] = input,
    poll_s: float = 0.05,
) -> None:
    """Async background responder handling any GATE_WAIT requests until stop_event is set."""
    prompted: set[str] = set()
    while not stop_event.is_set():
        pending = gate_queue.list_pending()
        for record in pending:
            gid = record.request.gate_id
            if gid in prompted:
                continue
            prompted.add(gid)
            decision = await asyncio.to_thread(
                prompt_gate_decision_sync,
                record.request,
                stream=stream,
                input_fn=input_fn,
            )
            if decision is not None:
                try:
                    gate_queue.submit_decision(decision)
                except Exception as exc:
                    err_out = stream if stream is not None else sys.stderr
                    err_out.write(f"\n[GATE ERROR] Failed to submit decision: {exc}\n")
                    err_out.flush()
        await asyncio.sleep(poll_s)