"""Unit tests for Windows UIA tree walking, pattern inventory, and actuation."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import sys
from collections.abc import AsyncIterator
from typing import Any

import pytest
from pywinauto.uia_defines import NoPatternInterfaceError

from merlin.adapters.action.uia_act import UiaActuator, register_desktop_executors
from merlin.adapters.perception.uia import UiaDesktopManager, get_uia_pattern
from merlin.core.compact import render_compact_state
from merlin.core.dsl import ActionDispatcher, parse_action

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows UIA tests")


@pytest.fixture
async def notepad_proc() -> AsyncIterator[subprocess.Popen[Any]]:
    """Launch Notepad and ensure clean termination."""
    proc = subprocess.Popen(["notepad.exe"])
    await asyncio.sleep(1.5)
    try:
        yield proc
    finally:
        # Clear unsaved text so Windows 11 Notepad does not accumulate dirty session tabs.
        try:
            mgr = UiaDesktopManager()
            win = mgr.find_window(r"Notepad")
            state = mgr.observe_window(win)
            doc = next(
                (e for e in state.elements if e.role in ("document", "input")),
                None,
            )
            if doc is not None and doc.selector_hint:
                doc_id = int(doc.selector_hint.split("=")[1])
                val_iface = get_uia_pattern(mgr.get_element(doc_id), "iface_value")
                if val_iface is not None:
                    val_iface.SetValue("")
        except (AttributeError, KeyError, NoPatternInterfaceError, OSError, RuntimeError):
            pass
        with contextlib.suppress(Exception):
            proc.terminate()
            proc.wait(timeout=1.0)
        subprocess.run(["taskkill", "/F", "/IM", "Notepad.exe"], check=False)


async def test_uia_manager_finds_window_and_walks_elements(
    notepad_proc: subprocess.Popen[Any],
) -> None:
    """UIA-01: Locates Notepad, walks elements, and produces CompactPageState."""
    mgr = UiaDesktopManager()
    win = mgr.find_window(r"Notepad")
    assert win is not None

    state = mgr.observe_window(win)
    assert state.mode == "uia"
    assert len(state.elements) > 0

    rendered = render_compact_state(state)
    assert "[PAGE]" in rendered.text
    assert rendered.retained_count > 0


async def test_uia_actuator_pattern_first_execution_and_read_back(
    notepad_proc: subprocess.Popen[Any],
) -> None:
    """UIAA-01: Sets text pattern-first via ValuePattern, reads back via ActionDispatcher."""
    mgr = UiaDesktopManager()
    win = mgr.find_window(r"Notepad")
    state = mgr.observe_window(win)

    # Find the document/edit element in Notepad
    doc_elem = next(
        (
            e
            for e in state.elements
            if e.role in ("document", "input") and "ValuePattern" in e.patterns
        ),
        None,
    )
    assert doc_elem is not None, "Notepad editable document element not found"

    elem_id = int(doc_elem.selector_hint.split("=")[1])  # type: ignore[union-attr]

    actuator = UiaActuator(mgr)
    dispatcher = ActionDispatcher()
    register_desktop_executors(dispatcher, actuator)

    # 1. Type via ValuePattern (pattern-first)
    r_type = await dispatcher.execute(parse_action(f'type({elem_id}, "MERLIN_UIA_TEST")'))
    assert r_type.success is True
    assert r_type.output["method"] == "ValuePattern"

    # 2. Read back value
    r_read = await dispatcher.execute(parse_action(f"read({elem_id})"))
    assert r_read.success is True
    assert "MERLIN_UIA_TEST" in r_read.output["value"]

    # 3. Urdu/RTL Unicode round-trip via ValuePattern (C-8, FR-ACT-04)
    urdu = "مرلن ٹیسٹ اردو"
    r_urdu = await dispatcher.execute(parse_action(f'type({elem_id}, "{urdu}", clear=True)'))
    assert r_urdu.success is True
    assert r_urdu.output["method"] == "ValuePattern"
    r_urdu_read = await dispatcher.execute(parse_action(f"read({elem_id})"))
    assert urdu in r_urdu_read.output["value"]