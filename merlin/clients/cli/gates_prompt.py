"""Interactive terminal HITL gate prompt (CLI-03, EI-UI-3, INV-4)."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from typing import TextIO

from merlin.core.dsl import DslParseError, parse_action
from merlin.core.gates import GateDecision, GateQueue, GateRequest


def render_gate_evidence(request: GateRequest, stream: TextIO) -> None:
    """Display full gate evidence pack cleanly in the terminal."""
    ev = request.evidence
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
                gate_queue.submit_decision(decision)
        await asyncio.sleep(poll_s)