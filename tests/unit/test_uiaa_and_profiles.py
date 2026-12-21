"""Deterministic unit tests for UIAA-02..04, INV-8 idle guard, and UIA-05 profiles."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from typing import Any

import pytest

from merlin.adapters.action.input import (
    INPUT,
    ForegroundMismatchError,
    IdleGuard,
    UserInputDetectedError,
    parse_key_combo,
)
from merlin.adapters.action.uia_act import UiaActuator
from merlin.adapters.perception.profiles import AppProfile, AppProfileStore
from merlin.core.dsl import ClickAction, TypeAction

URDU_SAMPLE = "مرلن ٹیسٹ اردو"


class _FakeWrapper:
    def __init__(self, patterns: dict[str, Any] | None = None, handle: int = 101) -> None:
        self._patterns = patterns or {}
        self.handle = handle

    def __getattr__(self, name: str) -> Any:
        if name in self._patterns:
            return self._patterns[name]
        raise AttributeError(name)

    def rectangle(self) -> Any:
        class _Rect:
            left = 10
            top = 20
            right = 110
            bottom = 60

        return _Rect()


class _FakeManager:
    def __init__(self, wrapper: _FakeWrapper) -> None:
        self._wrapper = wrapper
        self._active_window = wrapper

    def get_element(self, _n: int) -> Any:
        return self._wrapper


def test_input_struct_matches_win32_abi_size() -> None:
    expected = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    assert ctypes.sizeof(INPUT) == expected


def test_idle_guard_foreground_and_inv8_under_200ms() -> None:
    state = {"idle": 500, "tick": 1000, "fg": 200, "now": 5000}
    guard = IdleGuard(
        min_idle_ms=250,
        poll_interval_s=0.02,
        idle_ms_fn=lambda: state["idle"],
        last_input_tick_fn=lambda: state["tick"],
        foreground_hwnd_fn=lambda: state["fg"],
        root_hwnd_fn=lambda hwnd: hwnd,
        tick_count_fn=lambda: state["now"],
    )
    assert guard.poll_interval_s <= 0.2
    # Root HWND match passes
    assert guard.verify_before_synthetic(200) == 1000
    assert guard.check_user_interrupted(1000) is False

    # Simulated real user keystroke flips tick outside synthetic grace -> immediate pause
    state["tick"] = 1015
    assert guard.check_user_interrupted(1000) is True

    # Our own synthetic event inside grace window does NOT self-trigger pause
    guard.mark_synthetic_event(grace_ms=40)
    state["tick"] = 1020
    assert guard.check_user_interrupted(1000) is False

    # After grace expires, changed tick triggers pause
    state["now"] = 5050
    assert guard.check_user_interrupted(1000) is True

    # Low idle refuses synthetic action
    state["idle"] = 50
    with pytest.raises(UserInputDetectedError):
        guard.verify_before_synthetic(200)

    # Wrong foreground HWND refuses synthetic action
    state["idle"] = 500
    state["fg"] = 999
    with pytest.raises(ForegroundMismatchError):
        guard.verify_before_synthetic(200)


def test_parse_key_combo_valid_and_invalid() -> None:
    assert parse_key_combo("win+s") == ([0x5B], ord("S"))
    assert parse_key_combo("ctrl+s") == ([0x11], ord("S"))
    assert parse_key_combo("alt+f") == ([0x12], ord("F"))
    assert parse_key_combo("enter") == ([], 0x0D)
    with pytest.raises(ValueError, match="Unknown"):
        parse_key_combo("ctrl+mysterykey")
    with pytest.raises(ValueError, match="Empty"):
        parse_key_combo("   ")


async def test_uia_click_supports_selection_item_and_guarded_sendinput_fallback() -> None:
    called: list[str] = []

    class _SelPattern:
        def Select(self) -> None:
            called.append("select")

    sel_mgr = _FakeManager(_FakeWrapper({"iface_selection_item": _SelPattern()}))
    res_sel = await UiaActuator(sel_mgr).click(ClickAction(n=1))  # type: ignore[arg-type]
    assert res_sel["method"] == "SelectionItemPattern"
    assert called == ["select"]

    # Pattern-less element invokes guarded SendInput fallback with exact bounds center
    clicks: list[tuple[int, int, int]] = []
    plain_mgr = _FakeManager(_FakeWrapper({}, handle=77))
    act = UiaActuator(
        plain_mgr,  # type: ignore[arg-type]
        mouse_click_fn=lambda x, y, hwnd, _g: clicks.append((x, y, hwnd)),
    )
    res_syn = await act.click(ClickAction(n=1))
    assert res_syn["method"] == "SendInput"
    assert clicks == [(60, 40, 77)]


async def test_uia_type_ladder_preserves_urdu_across_all_three_rungs() -> None:
    # Rung 1: ValuePattern
    seen_val: list[str] = []

    class _ValPattern:
        def SetValue(self, txt: str) -> None:
            seen_val.append(txt)

    act_val = UiaActuator(_FakeManager(_FakeWrapper({"iface_value": _ValPattern()})))  # type: ignore[arg-type]
    r1 = await act_val.type(TypeAction(n=1, text=URDU_SAMPLE))
    assert r1["method"] == "ValuePattern"
    assert seen_val == [URDU_SAMPLE]

    # Rung 2: Clipboard paste fallback (no ValuePattern)
    seen_clip: list[str] = []
    act_clip = UiaActuator(
        _FakeManager(_FakeWrapper({}, handle=88)),  # type: ignore[arg-type]
        clipboard_paste_fn=lambda txt, _hwnd, _g: seen_clip.append(txt),
    )
    r2 = await act_clip.type(TypeAction(n=1, text=URDU_SAMPLE))
    assert r2["method"] == "ClipboardPaste"
    assert seen_clip == [URDU_SAMPLE]

    # Rung 3: KEYEVENTF_UNICODE fallback when clipboard paste raises OSError
    seen_uni: list[str] = []

    def _fail_clip(_txt: str, _hwnd: int, _g: IdleGuard) -> None:
        raise OSError("clipboard locked")

    act_uni = UiaActuator(
        _FakeManager(_FakeWrapper({}, handle=88)),  # type: ignore[arg-type]
        clipboard_paste_fn=_fail_clip,
        unicode_type_fn=lambda txt, _hwnd, _g: seen_uni.append(txt),
    )
    r3 = await act_uni.type(TypeAction(n=1, text=URDU_SAMPLE))
    assert r3["method"] == "UnicodeSendInput"
    assert seen_uni == [URDU_SAMPLE]


def test_app_profile_store_loads_all_gm0_entries_and_routes() -> None:
    store = AppProfileStore.load_dir(Path("profiles"))
    assert len(store.list_profiles()) == 11

    mode_np, prof_np = store.select_perception_mode(window_title="Untitled - Notepad")
    assert mode_np == "uia"
    assert prof_np is not None and prof_np.id == "notepad"

    mode_gh, prof_gh = store.select_perception_mode(url="https://github.com/rayyansuleman75")
    assert mode_gh == "dom"
    assert prof_gh is not None and prof_gh.id == "github"

    # Subdomain trap: evilgithub.com must NOT match github.com
    assert store.match_web("https://evilgithub.com/login") is None

    # Demoted profile refuses routing
    demoted = AppProfile(
        id="blocked",
        display_name="Blocked",
        kind="web",
        match_patterns=("blocked.example",),
        tree_quality="none",
        preferred_perception="ocr",
        demoted=True,
    )
    store2 = AppProfileStore((demoted,))
    with pytest.raises(PermissionError, match="demoted"):
        store2.select_perception_mode(url="https://blocked.example")

    # Non-Windows skip check sanity
    assert sys.platform in ("win32", "linux", "darwin")