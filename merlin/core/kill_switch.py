"""Thread-safe kill switch and Win32 RegisterHotKey listener (KRN-04, FR-GATE-08/09)."""

from __future__ import annotations

import ctypes
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
VK_F12 = 0x7B  # Default hotkey: Ctrl+Alt+F12 (Doc 4 FR-GATE-08)
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
_HOTKEY_ID = 0x4D45  # "ME"


@dataclass(frozen=True)
class HaltInfo:
    """Snapshot recorded when the kill switch triggers."""

    reason: str
    source: str


class KillSwitch:
    """Process-wide cooperative halt signal shared across CLI, hotkey, and future clients."""

    def __init__(self, *, on_trigger: Callable[[HaltInfo], None] | None = None) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._info: HaltInfo | None = None
        self._on_trigger = on_trigger

    def trigger(
        self,
        *,
        reason: str = "operator kill switch",
        source: str = "programmatic",
    ) -> None:
        """Signal an immediate halt (idempotent; preserves first trigger reason)."""
        notify: Callable[[HaltInfo], None] | None = None
        info: HaltInfo | None = None
        with self._lock:
            if not self._event.is_set():
                info = HaltInfo(reason=reason, source=source)
                self._info = info
                self._event.set()
                notify = self._on_trigger
        if notify is not None and info is not None:
            notify(info)

    def is_triggered(self) -> bool:
        return self._event.is_set()

    @property
    def info(self) -> HaltInfo | None:
        with self._lock:
            return self._info

    def reset(self) -> None:
        with self._lock:
            self._event.clear()
            self._info = None


class Win32HotkeyListener:
    """Official Win32 RegisterHotKey listener (no low-level hook, AV-safe per R7)."""

    def __init__(
        self,
        kill_switch: KillSwitch,
        *,
        modifiers: int = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT,
        vk_code: int = VK_F12,
    ) -> None:
        self._kill_switch = kill_switch
        self._modifiers = modifiers
        self._vk_code = vk_code
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self._registered = False

    @property
    def is_registered(self) -> bool:
        return self._registered

    def start(self, *, ready_timeout_s: float = 2.0) -> bool:
        """Start daemon thread registering Ctrl+Alt+F12. Returns True if bound."""
        if sys.platform != "win32":
            return False
        if self._thread is not None and self._thread.is_alive():
            return self._registered
        self._ready.clear()
        self._registered = False
        self._thread = threading.Thread(target=self._run_loop, name="merlin-hotkey", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=ready_timeout_s)
        return self._registered

    def _run_loop(self) -> None:
        import ctypes.wintypes as wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._thread_id = threading.get_native_id()
        ok = bool(user32.RegisterHotKey(None, _HOTKEY_ID, self._modifiers, self._vk_code))
        self._registered = ok
        self._ready.set()
        if not ok:
            return

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and msg.wParam == _HOTKEY_ID:
                    self._kill_switch.trigger(
                        reason="Global hotkey pressed (Ctrl+Alt+F12)",
                        source="hotkey",
                    )
        finally:
            user32.UnregisterHotKey(None, _HOTKEY_ID)

    def stop(self) -> None:
        """Post WM_QUIT and wait for clean hotkey unregistration."""
        if sys.platform != "win32" or self._thread is None or self._thread_id is None:
            return
        if self._thread.is_alive():
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            self._thread.join(timeout=2.0)
        self._thread = None
        self._thread_id = None
        self._registered = False