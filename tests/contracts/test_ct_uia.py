"""CT-UIA and CT-UIAA contract test suites encoding Doc 1 FS-6, FS-8, and Doc 5 §4.2."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import subprocess
import sys
from collections.abc import AsyncIterator
from typing import Any

import pytest
from pywinauto.uia_defines import NoPatternInterfaceError

from merlin.adapters.action.uia_act import UiaActuator
from merlin.adapters.perception.uia import UiaDesktopManager, get_uia_pattern
from merlin.core.compact import render_compact_state
from merlin.core.dsl import ClickAction, TypeAction

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows UIA tests")


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _get_cursor_pos() -> tuple[int, int]:
    pt = POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return (pt.x, pt.y)


@pytest.fixture
async def notepad_window() -> AsyncIterator[subprocess.Popen[Any]]:
    """Ensure a clean Notepad instance is available."""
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


async def test_ct_uia_patterns_inventory_present_per_record(
    notepad_window: subprocess.Popen[Any],
) -> None:
    """CT-UIA #1: Notepad renders clean compact state with patterns inventory on records."""
    mgr = UiaDesktopManager()
    win = mgr.find_window(r"Notepad")
    state = mgr.observe_window(win)

    rendered = render_compact_state(state)
    assert "[PAGE]" in rendered.text

    # Verify pattern inventory is present on interactive records
    interactive = [e for e in state.elements if e.interactive]
    assert len(interactive) > 0
    has_patterns = [e for e in interactive if len(e.patterns) > 0]
    assert len(has_patterns) > 0


async def test_ct_uiaa_executes_without_moving_cursor_the_superpower(
    notepad_window: subprocess.Popen[Any],
) -> None:
    """CT-UIAA #2: Value and Invoke execute pattern-first WITHOUT moving the mouse cursor."""
    mgr = UiaDesktopManager()
    win = mgr.find_window(r"Notepad")
    state = mgr.observe_window(win)

    doc_elem = next(
        e
        for e in state.elements
        if e.role in ("document", "input") and "ValuePattern" in e.patterns
    )
    doc_id = int(doc_elem.selector_hint.split("=")[1])  # type: ignore[union-attr]

    actuator = UiaActuator(mgr)

    # Record cursor position before action
    pos_before = _get_cursor_pos()

    # Execute ValuePattern text injection
    res = await actuator.type(TypeAction(n=doc_id, text="SUPERPOWER_CONFIRMED"))
    assert res["method"] == "ValuePattern"

    # Verify cursor position did not move by even 1 pixel
    pos_after = _get_cursor_pos()
    assert pos_before == pos_after, f"Cursor moved! {pos_before} -> {pos_after}"

    # Also test Invoke on MenuItem if available
    menu_elem = next((e for e in state.elements if "InvokePattern" in e.patterns), None)
    if menu_elem is not None:
        menu_id = int(menu_elem.selector_hint.split("=")[1])  # type: ignore[union-attr]
        pos_before_menu = _get_cursor_pos()
        res_invoke = await actuator.click(ClickAction(n=menu_id))
        pos_after_menu = _get_cursor_pos()
        allowed = (
            "InvokePattern",
            "TogglePattern",
            "ExpandCollapsePattern",
            "SelectionItemPattern",
        )
        assert res_invoke["method"] in allowed, (
            f"Unexpected click method={res_invoke['method']!r} on {menu_elem}"
        )
        assert pos_before_menu == pos_after_menu, (
            f"Cursor moved ({pos_before_menu} -> {pos_after_menu}) during "
            f"{res_invoke['method']} on label={menu_elem.label!r} bounds={menu_elem.bounds}"
        )