"""Guarded Win32 synthetic input, clipboard paste, and idle guard (UIAA-02..04, INV-8)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import sys
import time
from collections.abc import Callable
from typing import Final

GA_ROOT: Final[int] = 2
INPUT_MOUSE: Final[int] = 0
INPUT_KEYBOARD: Final[int] = 1
KEYEVENTF_KEYUP: Final[int] = 0x0002
KEYEVENTF_UNICODE: Final[int] = 0x0004
MOUSEEVENTF_LEFTDOWN: Final[int] = 0x0002
MOUSEEVENTF_LEFTUP: Final[int] = 0x0004
CF_UNICODETEXT: Final[int] = 13
GMEM_MOVEABLE: Final[int] = 0x0002

_MODIFIER_VKS: Final[dict[str, int]] = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "lwin": 0x5B,
    "super": 0x5B,
}

_SPECIAL_VKS: Final[dict[str, int]] = {
    "backspace": 0x08,
    "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pgup": 0x21,
    "pageup": 0x21,
    "pgdn": 0x22,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "delete": 0x2E,
    "del": 0x2E,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}


class UserInputDetectedError(RuntimeError):
    """Raised immediately when real user input occurs during synthetic actuation (INV-8)."""


class ForegroundMismatchError(RuntimeError):
    """Raised when synthetic input is attempted while target window is not foreground."""


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


def _require_win32() -> None:
    if sys.platform != "win32":
        raise OSError("Win32 synthetic input requires Windows")


def _user32() -> ctypes.WinDLL:
    _require_win32()
    dll = ctypes.WinDLL("user32", use_last_error=True)
    dll.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
    dll.GetLastInputInfo.restype = wintypes.BOOL
    dll.GetForegroundWindow.argtypes = []
    dll.GetForegroundWindow.restype = wintypes.HWND
    dll.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    dll.GetAncestor.restype = wintypes.HWND
    dll.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    dll.SetCursorPos.restype = wintypes.BOOL
    dll.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    dll.SendInput.restype = wintypes.UINT
    return dll


def _kernel32() -> ctypes.WinDLL:
    _require_win32()
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.GetTickCount.argtypes = []
    dll.GetTickCount.restype = wintypes.DWORD
    dll.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    dll.GlobalAlloc.restype = wintypes.HGLOBAL
    dll.GlobalLock.argtypes = [wintypes.HGLOBAL]
    dll.GlobalLock.restype = ctypes.c_void_p
    dll.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    dll.GlobalUnlock.restype = wintypes.BOOL
    dll.GlobalFree.argtypes = [wintypes.HGLOBAL]
    dll.GlobalFree.restype = wintypes.HGLOBAL
    return dll


def get_last_input_tick() -> int:
    """Return 32-bit tick count of last user input event (GetLastInputInfo)."""
    u32 = _user32()
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not u32.GetLastInputInfo(ctypes.byref(info)):
        raise OSError(ctypes.get_last_error(), "GetLastInputInfo failed")
    return int(info.dwTime)


def get_tick_count() -> int:
    """Return 32-bit system uptime tick count matching LASTINPUTINFO.dwTime."""
    return int(_kernel32().GetTickCount())


def get_idle_ms() -> int:
    """Return milliseconds elapsed since last input, wraparound-safe across 49.7 days."""
    return (get_tick_count() - get_last_input_tick()) & 0xFFFFFFFF


def get_foreground_hwnd() -> int:
    """Return top-level HWND currently in foreground (0 if none / locked desktop)."""
    return int(_user32().GetForegroundWindow() or 0)


def get_root_hwnd(hwnd: int) -> int:
    """Resolve top-level root owner HWND so child Win32 controls compare cleanly."""
    if hwnd <= 0:
        return 0
    return int(_user32().GetAncestor(hwnd, GA_ROOT) or hwnd)


def _send_inputs(items: list[INPUT]) -> None:
    if not items:
        return
    u32 = _user32()
    arr_type = INPUT * len(items)
    arr = arr_type(*items)
    sent = int(u32.SendInput(len(items), arr, ctypes.sizeof(INPUT)))
    if sent != len(items):
        raise OSError(ctypes.get_last_error(), f"SendInput sent {sent}/{len(items)} events")


def parse_key_combo(combo: str) -> tuple[list[int], int]:
    """Parse key combo like 'win+s', 'ctrl+s', 'alt+f', 'enter' into (modifier_vks, key_vk)."""
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"Empty key combination: {combo!r}")

    modifiers: list[int] = []
    for token in parts[:-1]:
        vk = _MODIFIER_VKS.get(token)
        if vk is None:
            raise ValueError(f"Unknown modifier key {token!r} in combo {combo!r}")
        if vk not in modifiers:
            modifiers.append(vk)

    primary = parts[-1]
    if primary in _SPECIAL_VKS:
        return modifiers, _SPECIAL_VKS[primary]
    if primary in _MODIFIER_VKS:
        return modifiers, _MODIFIER_VKS[primary]
    if len(primary) == 1 and primary.isascii() and primary.isalnum():
        return modifiers, ord(primary.upper())
    raise ValueError(f"Unknown key token {primary!r} in combo {combo!r}")


class IdleGuard:
    """Enforces foreground verification and <=200 ms user-input pause (FR-ACT-03, INV-8)."""

    def __init__(
        self,
        *,
        min_idle_ms: int = 250,
        poll_interval_s: float = 0.02,
        idle_ms_fn: Callable[[], int] = get_idle_ms,
        last_input_tick_fn: Callable[[], int] = get_last_input_tick,
        foreground_hwnd_fn: Callable[[], int] = get_foreground_hwnd,
        root_hwnd_fn: Callable[[int], int] = get_root_hwnd,
        tick_count_fn: Callable[[], int] = get_tick_count,
    ) -> None:
        if min_idle_ms < 0:
            raise ValueError("min_idle_ms must be >= 0")
        if poll_interval_s <= 0 or poll_interval_s > 0.2:
            raise ValueError("poll_interval_s must be in (0, 0.2] to satisfy INV-8")
        self._min_idle_ms = min_idle_ms
        self._poll_interval_s = poll_interval_s
        self._idle_ms_fn = idle_ms_fn
        self._last_input_tick_fn = last_input_tick_fn
        self._foreground_hwnd_fn = foreground_hwnd_fn
        self._root_hwnd_fn = root_hwnd_fn
        self._tick_count_fn = tick_count_fn
        self._synthetic_grace_until_tick: int | None = None

    def mark_synthetic_event(self, grace_ms: int = 40) -> None:
        """Record a brief window so our own SendInput does not self-trigger INV-8."""
        self._synthetic_grace_until_tick = (self._tick_count_fn() + grace_ms) & 0xFFFFFFFF

    def _in_synthetic_grace(self) -> bool:
        if self._synthetic_grace_until_tick is None:
            return False
        diff = (self._synthetic_grace_until_tick - self._tick_count_fn()) & 0xFFFFFFFF
        return 0 < diff < 0x80000000

    def verify_foreground(self, target_hwnd: int) -> None:
        """Raise ForegroundMismatchError if target window is not active foreground."""
        if target_hwnd <= 0:
            raise ForegroundMismatchError("Target HWND is missing or invalid (0)")
        fg = self._foreground_hwnd_fn()
        if fg <= 0:
            raise ForegroundMismatchError("No foreground window (desktop may be locked)")
        if self._root_hwnd_fn(fg) != self._root_hwnd_fn(target_hwnd):
            raise ForegroundMismatchError(
                f"Target root HWND {self._root_hwnd_fn(target_hwnd)} is not foreground "
                f"(active root HWND={self._root_hwnd_fn(fg)})"
            )

    def verify_idle(self) -> int:
        """Raise UserInputDetectedError if user acted more recently than min_idle_ms."""
        idle = self._idle_ms_fn()
        if idle < self._min_idle_ms:
            raise UserInputDetectedError(
                f"Real user input active (idle={idle}ms < {self._min_idle_ms}ms); pausing"
            )
        return self._last_input_tick_fn()

    def verify_before_synthetic(self, target_hwnd: int) -> int:
        """Run both FR-ACT-03 guards and return baseline input tick."""
        self.verify_foreground(target_hwnd)
        return self.verify_idle()

    def check_user_interrupted(self, baseline_tick: int) -> bool:
        """Return True if last-input tick changed outside our own synthetic window."""
        if self._in_synthetic_grace():
            return False
        return self._last_input_tick_fn() != baseline_tick

    @property
    def poll_interval_s(self) -> float:
        return self._poll_interval_s


def _clipboard_user32() -> ctypes.WinDLL:
    _require_win32()
    dll = ctypes.WinDLL("user32", use_last_error=True)
    dll.OpenClipboard.argtypes = [wintypes.HWND]
    dll.OpenClipboard.restype = wintypes.BOOL
    dll.CloseClipboard.argtypes = []
    dll.CloseClipboard.restype = wintypes.BOOL
    dll.EmptyClipboard.argtypes = []
    dll.EmptyClipboard.restype = wintypes.BOOL
    dll.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    dll.IsClipboardFormatAvailable.restype = wintypes.BOOL
    dll.GetClipboardData.argtypes = [wintypes.UINT]
    dll.GetClipboardData.restype = wintypes.HANDLE
    dll.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    dll.SetClipboardData.restype = wintypes.HANDLE
    return dll


def _open_clipboard_retry(u32: ctypes.WinDLL, attempts: int = 5) -> None:
    for idx in range(attempts):
        if u32.OpenClipboard(None):
            return
        if idx < attempts - 1:
            time.sleep(0.015)
    raise OSError(ctypes.get_last_error(), "OpenClipboard failed after retries")


def _read_clipboard_text(u32: ctypes.WinDLL, k32: ctypes.WinDLL) -> str | None:
    if not u32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return None
    handle = u32.GetClipboardData(CF_UNICODETEXT)
    if not handle:
        return None
    ptr = k32.GlobalLock(handle)
    if not ptr:
        return None
    try:
        return str(ctypes.wstring_at(ptr))
    finally:
        k32.GlobalUnlock(handle)


def _write_clipboard_text(u32: ctypes.WinDLL, k32: ctypes.WinDLL, text: str) -> None:
    raw = text.encode("utf-16-le") + b"\x00\x00"
    hmem = k32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
    if not hmem:
        raise OSError(ctypes.get_last_error(), "GlobalAlloc failed for clipboard")
    ptr = k32.GlobalLock(hmem)
    if not ptr:
        k32.GlobalFree(hmem)
        raise OSError(ctypes.get_last_error(), "GlobalLock failed for clipboard")
    try:
        ctypes.memmove(ptr, raw, len(raw))
    finally:
        k32.GlobalUnlock(hmem)
    if not u32.EmptyClipboard():
        k32.GlobalFree(hmem)
        raise OSError(ctypes.get_last_error(), "EmptyClipboard failed")
    if not u32.SetClipboardData(CF_UNICODETEXT, hmem):
        k32.GlobalFree(hmem)
        raise OSError(ctypes.get_last_error(), "SetClipboardData failed")


def send_mouse_click(
    x: int,
    y: int,
    *,
    target_hwnd: int,
    guard: IdleGuard,
) -> None:
    """Move cursor to physical pixel (x, y) and click left button after FR-ACT-03 guards."""
    baseline = guard.verify_before_synthetic(target_hwnd)
    u32 = _user32()
    if guard.check_user_interrupted(baseline):
        raise UserInputDetectedError("User input detected before mouse click")
    guard.mark_synthetic_event()
    if not u32.SetCursorPos(x, y):
        raise OSError(ctypes.get_last_error(), f"SetCursorPos({x}, {y}) failed")
    down = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN))
    up = INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP))
    _send_inputs([down, up])


def send_key_combo(
    combo: str,
    *,
    target_hwnd: int | None,
    guard: IdleGuard,
) -> None:
    """Send key combination with modifiers released in reverse order (UIAA-04)."""
    modifiers, primary_vk = parse_key_combo(combo)
    if target_hwnd is not None:
        guard.verify_before_synthetic(target_hwnd)
    else:
        guard.verify_idle()

    guard.mark_synthetic_event()
    pressed: list[int] = []
    try:
        for vk in modifiers:
            _send_inputs([INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk))])
            pressed.append(vk)
        _send_inputs(
            [
                INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=primary_vk)),
                INPUT(
                    type=INPUT_KEYBOARD,
                    ki=KEYBDINPUT(wVk=primary_vk, dwFlags=KEYEVENTF_KEYUP),
                ),
            ]
        )
    finally:
        if pressed:
            guard.mark_synthetic_event()
            releases = [
                INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, dwFlags=KEYEVENTF_KEYUP))
                for vk in reversed(pressed)
            ]
            _send_inputs(releases)


def send_clipboard_paste(
    text: str,
    *,
    target_hwnd: int,
    guard: IdleGuard,
    restore_delay_s: float = 0.06,
) -> None:
    """Paste Unicode/RTL text via CF_UNICODETEXT + Ctrl+V and restore prior clipboard."""
    guard.verify_before_synthetic(target_hwnd)
    u32 = _clipboard_user32()
    k32 = _kernel32()
    _open_clipboard_retry(u32)
    previous: str | None = None
    try:
        previous = _read_clipboard_text(u32, k32)
        _write_clipboard_text(u32, k32, text)
    finally:
        u32.CloseClipboard()

    try:
        send_key_combo("ctrl+v", target_hwnd=target_hwnd, guard=guard)
        time.sleep(restore_delay_s)
    finally:
        _open_clipboard_retry(u32)
        try:
            if previous is not None:
                _write_clipboard_text(u32, k32, previous)
            else:
                u32.EmptyClipboard()
        finally:
            u32.CloseClipboard()


def send_unicode_text(
    text: str,
    *,
    target_hwnd: int,
    guard: IdleGuard,
) -> None:
    """Inject arbitrary Unicode/RTL text via KEYEVENTF_UNICODE with per-unit INV-8 checks."""
    baseline = guard.verify_before_synthetic(target_hwnd)
    raw = text.encode("utf-16-le")
    for offset in range(0, len(raw), 2):
        if guard.check_user_interrupted(baseline):
            raise UserInputDetectedError("User input detected mid-text injection; halting")
        code_unit = int.from_bytes(raw[offset : offset + 2], byteorder="little")
        guard.mark_synthetic_event()
        _send_inputs(
            [
                INPUT(
                    type=INPUT_KEYBOARD,
                    ki=KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE),
                ),
                INPUT(
                    type=INPUT_KEYBOARD,
                    ki=KEYBDINPUT(
                        wVk=0,
                        wScan=code_unit,
                        dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                    ),
                ),
            ]
        )
        baseline = guard._last_input_tick_fn()