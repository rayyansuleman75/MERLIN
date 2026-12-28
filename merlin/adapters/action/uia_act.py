"""Windows Desktop pattern-first & guarded input executors (UIAA-01..04, FS-8, INV-8)."""

from __future__ import annotations

import asyncio
import logging
import subprocess
from collections.abc import Callable
from typing import Any

from merlin.adapters.action.input import (
    IdleGuard,
    send_clipboard_paste,
    send_key_combo,
    send_mouse_click,
    send_unicode_text,
)
from merlin.adapters.perception.uia import UiaDesktopManager, get_uia_pattern
from merlin.core.dsl import (
    ActionDispatcher,
    ClickAction,
    DoneAction,
    FailAction,
    LaunchAction,
    PressAction,
    ReadAction,
    TypeAction,
)

logger = logging.getLogger(__name__)

MouseClickFn = Callable[[int, int, int, IdleGuard], None]
TextInjectFn = Callable[[str, int, IdleGuard], None]
KeyComboFn = Callable[[str, int | None, IdleGuard], None]


def _resolve_hwnd(wrapper: Any, manager: UiaDesktopManager) -> int:
    """Resolve a usable Win32 HWND from element, top-level parent, or active window."""
    handle = int(getattr(wrapper, "handle", 0) or 0)
    if handle > 0:
        return handle
    try:
        top = wrapper.top_level_parent()
        top_handle = int(getattr(top, "handle", 0) or 0)
        if top_handle > 0:
            return top_handle
    except (AttributeError, OSError, RuntimeError):
        pass
    active = getattr(manager, "_active_window", None)
    return int(getattr(active, "handle", 0) or 0)


class UiaActuator:
    """Executes Action DSL verbs on Windows desktop pattern-first (UIAA-01..04)."""

    def __init__(
        self,
        manager: UiaDesktopManager,
        *,
        guard: IdleGuard | None = None,
        mouse_click_fn: MouseClickFn | None = None,
        clipboard_paste_fn: TextInjectFn | None = None,
        unicode_type_fn: TextInjectFn | None = None,
        key_combo_fn: KeyComboFn | None = None,
    ) -> None:
        self.manager = manager
        self._guard = guard if guard is not None else IdleGuard()
        self._mouse_click_fn: MouseClickFn = (
            mouse_click_fn
            if mouse_click_fn is not None
            else lambda x, y, hwnd, g: send_mouse_click(x, y, target_hwnd=hwnd, guard=g)
        )
        self._clipboard_paste_fn: TextInjectFn = (
            clipboard_paste_fn
            if clipboard_paste_fn is not None
            else lambda txt, hwnd, g: send_clipboard_paste(txt, target_hwnd=hwnd, guard=g)
        )
        self._unicode_type_fn: TextInjectFn = (
            unicode_type_fn
            if unicode_type_fn is not None
            else lambda txt, hwnd, g: send_unicode_text(txt, target_hwnd=hwnd, guard=g)
        )
        self._key_combo_fn: KeyComboFn = (
            key_combo_fn
            if key_combo_fn is not None
            else lambda combo, hwnd, g: send_key_combo(combo, target_hwnd=hwnd, guard=g)
        )

    async def click(self, action: ClickAction) -> dict[str, Any]:
        """Click via Invoke -> Toggle -> ExpandCollapse -> SelectionItem -> SendInput."""
        wrapper = self.manager.get_element(action.n)

        invoke_iface = get_uia_pattern(wrapper, "iface_invoke")
        if invoke_iface is not None:
            invoke_iface.Invoke()
            return {"clicked_n": action.n, "method": "InvokePattern"}

        toggle_iface = get_uia_pattern(wrapper, "iface_toggle")
        if toggle_iface is not None:
            toggle_iface.Toggle()
            return {"clicked_n": action.n, "method": "TogglePattern"}

        expand_iface = get_uia_pattern(wrapper, "iface_expand_collapse")
        if expand_iface is not None:
            expand_iface.Expand()
            return {"clicked_n": action.n, "method": "ExpandCollapsePattern"}

        sel_iface = get_uia_pattern(wrapper, "iface_selection_item")
        if sel_iface is not None:
            sel_iface.Select()
            return {"clicked_n": action.n, "method": "SelectionItemPattern"}

        # Pattern-less target: guarded SendInput at bounds center (FR-ACT-03, INV-8)
        rect = wrapper.rectangle()
        cx = (int(rect.left) + int(rect.right)) // 2
        cy = (int(rect.top) + int(rect.bottom)) // 2
        hwnd = _resolve_hwnd(wrapper, self.manager)
        logger.info("Synthetic SendInput click fallback on n=%s (no UIA pattern)", action.n)
        self._mouse_click_fn(cx, cy, hwnd, self._guard)
        return {"clicked_n": action.n, "method": "SendInput", "coords": [cx, cy]}

    def _is_password_control(self, wrapper: Any) -> bool:
        info = getattr(wrapper, "element_info", None)
        elem_raw = getattr(info, "element", None) if info is not None else None
        if elem_raw is not None and hasattr(elem_raw, "CurrentIsPassword"):
            try:
                return bool(elem_raw.CurrentIsPassword)
            except (AttributeError, ValueError, OSError):
                return False
        return False

    def _read_wrapper_value(self, wrapper: Any) -> str | None:
        value_iface = get_uia_pattern(wrapper, "iface_value")
        if value_iface is not None:
            try:
                return str(value_iface.CurrentValue or "")
            except (AttributeError, ValueError, OSError):
                pass
        text_iface = get_uia_pattern(wrapper, "iface_text")
        if text_iface is not None:
            try:
                doc_range = text_iface.DocumentRange
                if doc_range is not None:
                    return str(doc_range.GetText(-1) or "").rstrip("\r")
            except (AttributeError, ValueError, OSError):
                pass
        win_text = getattr(wrapper, "window_text", None)
        if callable(win_text):
            return str(win_text() or "")
        return None

    async def type(self, action: TypeAction) -> dict[str, Any]:
        """Type via FR-ACT-04 ladder: ValuePattern -> clipboard paste -> KEYEVENTF_UNICODE."""
        wrapper = self.manager.get_element(action.n)
        is_password = self._is_password_control(wrapper)

        value_iface = get_uia_pattern(wrapper, "iface_value")
        if value_iface is not None:
            if action.clear:
                value_iface.SetValue("")
            value_iface.SetValue(action.text)
            read_back = self._read_wrapper_value(wrapper)
            read_back_matched = read_back == action.text
            if action.press_enter:
                hwnd = _resolve_hwnd(wrapper, self.manager)
                self._key_combo_fn("enter", hwnd or None, self._guard)
            return {
                "typed_n": action.n,
                "length": len(action.text),
                "method": "ValuePattern",
                "read_back_value": "***" if is_password else read_back,
                "read_back_matched": read_back_matched,
                "is_password": is_password,
            }

        hwnd = _resolve_hwnd(wrapper, self.manager)
        set_focus = getattr(wrapper, "set_focus", None)
        if callable(set_focus):
            try:
                set_focus()
            except (AttributeError, OSError, RuntimeError) as exc:
                logger.debug("Ignoring set_focus error on n=%s: %s", action.n, exc)
        if action.clear:
            self._key_combo_fn("ctrl+a", hwnd, self._guard)
            self._key_combo_fn("backspace", hwnd, self._guard)

        try:
            self._clipboard_paste_fn(action.text, hwnd, self._guard)
            method = "ClipboardPaste"
        except OSError as exc:
            logger.warning("Clipboard paste failed (%s); falling back to KEYEVENTF_UNICODE", exc)
            self._unicode_type_fn(action.text, hwnd, self._guard)
            method = "UnicodeSendInput"

        read_back = None
        for _ in range(5):
            read_back = self._read_wrapper_value(wrapper)
            if read_back:
                break
            await asyncio.sleep(0.05)
        read_back_matched = read_back == action.text
        if action.press_enter:
            self._key_combo_fn("enter", hwnd, self._guard)
        return {
            "typed_n": action.n,
            "length": len(action.text),
            "method": method,
            "read_back_value": "***" if is_password else read_back,
            "read_back_matched": read_back_matched,
            "is_password": is_password,
        }

    async def press(self, action: PressAction) -> dict[str, Any]:
        """Send keyboard shortcut or accelerator combination (UIAA-04)."""
        active = getattr(self.manager, "_active_window", None)
        hwnd = int(getattr(active, "handle", 0) or 0) or None
        self._key_combo_fn(action.key, hwnd, self._guard)
        return {"key": action.key, "method": "SendInput"}

    async def open_launcher(self) -> dict[str, Any]:
        """Keyboard-first launcher helper (Win+S, UIAA-04)."""
        return await self.press(PressAction(key="win+s"))

    async def save_document(self) -> dict[str, Any]:
        """Keyboard-first save helper (Ctrl+S, UIAA-04)."""
        return await self.press(PressAction(key="ctrl+s"))

    async def open_alt_menu(self, mnemonic: str) -> dict[str, Any]:
        """Keyboard-first Alt-menu accelerator helper (UIAA-04)."""
        if len(mnemonic) != 1 or not mnemonic.isascii() or not mnemonic.isalpha():
            raise ValueError(f"Alt menu mnemonic must be a single ASCII letter: {mnemonic!r}")
        return await self.press(PressAction(key=f"alt+{mnemonic.lower()}"))

    async def read(self, action: ReadAction) -> dict[str, Any]:
        """Read value or text from element."""
        wrapper = self.manager.get_element(action.n)
        if self._is_password_control(wrapper):
            return {"read_n": action.n, "value": "***", "is_password": True}
        val = self._read_wrapper_value(wrapper)
        return {"read_n": action.n, "value": "" if val is None else val}

    async def launch(self, action: LaunchAction) -> dict[str, Any]:
        """Launch Windows application asynchronously without blocking on launcher stub."""
        cmd = [action.app, *action.args]
        proc = subprocess.Popen(cmd, shell=False)
        await asyncio.sleep(1.0)
        return {"app": action.app, "pid": proc.pid}

    async def done(self, action: DoneAction) -> dict[str, Any]:
        return {"completed": True, "summary": action.summary}

    async def fail(self, action: FailAction) -> dict[str, Any]:
        return {"completed": False, "reason": action.reason}


def register_desktop_executors(dispatcher: ActionDispatcher, actuator: UiaActuator) -> None:
    """Register all desktop Action DSL executors into an ActionDispatcher."""
    dispatcher.register("click", actuator.click)  # type: ignore[arg-type]
    dispatcher.register("type", actuator.type)  # type: ignore[arg-type]
    dispatcher.register("press", actuator.press)  # type: ignore[arg-type]
    dispatcher.register("read", actuator.read)  # type: ignore[arg-type]
    dispatcher.register("launch", actuator.launch)  # type: ignore[arg-type]
    dispatcher.register("done", actuator.done)  # type: ignore[arg-type]
    dispatcher.register("fail", actuator.fail)  # type: ignore[arg-type]