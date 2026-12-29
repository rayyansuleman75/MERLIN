"""Playwright CDP action executors and ActionDispatcher binding (CDP-01..04, DOM-04)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from playwright.async_api import Download, Locator, Page
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from merlin.adapters.perception.dom import (
    PlaywrightManager,
    extract_dom_elements,
    observe_web_page,
)
from merlin.core.audit import ArtifactStore
from merlin.core.dsl import (
    ActionDispatcher,
    ClickAction,
    DoneAction,
    FailAction,
    NavigateAction,
    PressAction,
    ReadAction,
    ScreenshotAction,
    ScrollAction,
    ScrollIntoViewAction,
    SelectAction,
    TypeAction,
    WaitUntilAction,
)

logger = logging.getLogger(__name__)

DEFAULT_DOWNLOADS_DIR = Path("artifacts") / "downloads"
DEFAULT_CLICK_SETTLE_S = 0.08
DEFAULT_ENTER_SETTLE_S = 0.2
DEFAULT_ENTER_NAV_TIMEOUT_MS = 5000.0
_LOAD_STATES: frozenset[str] = frozenset({"domcontentloaded", "load", "networkidle"})

_KEY_ALIASES: dict[str, str] = {
    "ctrl": "Control",
    "control": "Control",
    "alt": "Alt",
    "shift": "Shift",
    "win": "Meta",
    "meta": "Meta",
    "super": "Meta",
    "enter": "Enter",
    "return": "Enter",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "bs": "Backspace",
    "backspace": "Backspace",
    "del": "Delete",
    "delete": "Delete",
    "space": "Space",
    "up": "ArrowUp",
    "down": "ArrowDown",
    "left": "ArrowLeft",
    "right": "ArrowRight",
    "home": "Home",
    "end": "End",
    "pgup": "PageUp",
    "pageup": "PageUp",
    "pgdn": "PageDown",
    "pagedown": "PageDown",
    **{f"f{i}": f"F{i}" for i in range(1, 13)},
}

_JS_EXTRACT_TEXT = """
([selector, maxChars]) => {
  const root = selector
    ? document.querySelector(selector)
    : (document.querySelector('main, article, [role="main"]') || document.body);
  if (!root) {
    return { found: false, text: '', total_chars: 0, source: selector || 'body' };
  }
  const skipTags = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'SVG', 'TEMPLATE', 'NAV']);
  const blockTags = new Set([
    'ADDRESS', 'ARTICLE', 'ASIDE', 'BLOCKQUOTE', 'BR', 'DD', 'DIV', 'DL',
    'DT', 'FIELDSET', 'FIGCAPTION', 'FIGURE', 'FOOTER', 'FORM', 'H1', 'H2',
    'H3', 'H4', 'H5', 'H6', 'HEADER', 'HR', 'LI', 'MAIN', 'NAV', 'OL',
    'P', 'PRE', 'SECTION', 'TABLE', 'TR', 'UL'
  ]);
  const chunks = [];
  function walk(node) {
    if (!node) return;
    if (node.nodeType === Node.TEXT_NODE) {
      const txt = (node.nodeValue || '').replace(/\\s+/g, ' ');
      if (txt.trim()) chunks.push(txt);
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    if (skipTags.has(node.tagName)) return;
    if (!selector && (node.tagName === 'ASIDE' || node.tagName === 'FOOTER')) return;
    if (
      node.hasAttribute('hidden')
      || node.getAttribute('aria-hidden') === 'true'
      || node.getAttribute('role') === 'navigation'
    ) return;
    const style = window.getComputedStyle(node);
    if (style.display === 'none' || style.visibility === 'hidden') return;
    if (node.tagName === 'DETAILS' && !node.open) {
      for (const child of node.children) {
        if (child.tagName === 'SUMMARY') walk(child);
      }
      return;
    }
    const isBlock = blockTags.has(node.tagName);
    if (isBlock) chunks.push('\\n');
    for (const child of node.childNodes) walk(child);
    if (isBlock) chunks.push('\\n');
  }
  walk(root);
  const cleaned = chunks
    .join('')
    .replace(/[ \\t]+\\n/g, '\\n')
    .replace(/\\n[ \\t]+/g, '\\n')
    .replace(/\\n{3,}/g, '\\n\\n')
    .trim();
  const totalChars = cleaned.length;
  const truncated = totalChars > maxChars;
  const sliced = truncated ? cleaned.slice(0, maxChars).trimEnd() : cleaned;
  return {
    found: true,
    text: sliced,
    total_chars: totalChars,
    truncated: truncated,
    source: selector || root.tagName.toLowerCase(),
  };
}
"""


def normalize_playwright_key(raw_key: str) -> str:
    """Normalize key names/combos (e.g., 'ctrl+s', 'alt+left', 'enter') for Playwright."""
    parts = [p.strip() for p in raw_key.split("+") if p.strip()]
    if not parts:
        raise ValueError(f"Empty key specification: {raw_key!r}")
    normalized: list[str] = []
    for part in parts:
        mapped = _KEY_ALIASES.get(part.lower())
        normalized.append(mapped if mapped is not None else part)
    return "+".join(normalized)

_JS_HAS_STAMPS = """
() => {
  function hasStamp(root) {
    if (!root) return false;
    if (root.querySelector && root.querySelector('[data-merlin-id]')) return true;
    const nodes = root.querySelectorAll ? root.querySelectorAll('*') : [];
    for (const el of nodes) {
      if (el.shadowRoot && hasStamp(el.shadowRoot)) return true;
      if (el.tagName === 'IFRAME') {
        try {
          const win = el.contentWindow;
          const doc = el.contentDocument || (win && win.document);
          if (doc && hasStamp(doc)) return true;
        } catch (e) {
          // Cross-origin iframe blocked by browser security boundary
        }
      }
    }
    return false;
  }
  return hasStamp(document);
}
"""


def _safe_download_filename(raw_name: str) -> str:
    """Strip directory traversal and control characters from suggested download filename."""
    leaf = Path(raw_name).name
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", leaf).strip(" .")
    return cleaned if cleaned and cleaned not in (".", "..") else "download.bin"


def _unique_destination(directory: Path, filename: str) -> Path:
    """Return non-colliding destination path without silent overwrite (FR-ACT-07)."""
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        alt = directory / f"{stem}_{counter}{suffix}"
        if not alt.exists():
            return alt
        counter += 1


class WebActuator:
    """Executes Action DSL verbs on Chromium via Playwright (CDP-01..04, DOM-04)."""

    def __init__(
        self,
        manager: PlaywrightManager,
        *,
        artifact_store: ArtifactStore | None = None,
        run_id: str = "ad_hoc",
        download_dir: Path | None = None,
        on_download: Callable[[dict[str, Any]], None] | None = None,
        poll_interval_s: float = 0.1,
        default_scroll_px: int = 500,
        default_extract_chars: int = 12000,
        max_allowed_extract_chars: int = 20000,
        click_settle_s: float = DEFAULT_CLICK_SETTLE_S,
        ajax_settle_timeout_s: float = 2.5,
        select_debounce_s: float = 0.75,
        min_hydrated_chars: int = 80,
        extract_ready_timeout_s: float = 2.0,
    ) -> None:
        if default_scroll_px < 1:
            raise ValueError("default_scroll_px must be >= 1")
        if default_extract_chars < 1:
            raise ValueError("default_extract_chars must be >= 1")
        if max_allowed_extract_chars < default_extract_chars:
            raise ValueError("max_allowed_extract_chars must be >= default_extract_chars")
        if click_settle_s < 0.0:
            raise ValueError("click_settle_s must be >= 0")
        if ajax_settle_timeout_s < 0.0:
            raise ValueError("ajax_settle_timeout_s must be >= 0")
        if select_debounce_s < 0.0:
            raise ValueError("select_debounce_s must be >= 0")
        if min_hydrated_chars < 0:
            raise ValueError("min_hydrated_chars must be >= 0")
        if extract_ready_timeout_s < 0.0:
            raise ValueError("extract_ready_timeout_s must be >= 0")
        self.manager = manager
        self._artifact_store = artifact_store if artifact_store is not None else ArtifactStore()
        self._run_id = run_id
        self._download_dir = (
            download_dir if download_dir is not None else DEFAULT_DOWNLOADS_DIR
        )
        self._on_download = on_download
        self._poll_interval_s = poll_interval_s
        self._default_scroll_px = default_scroll_px
        self._default_extract_chars = default_extract_chars
        self._max_allowed_extract_chars = max_allowed_extract_chars
        self._click_settle_s = click_settle_s
        self._ajax_settle_timeout_s = ajax_settle_timeout_s
        self._select_debounce_s = select_debounce_s
        self._min_hydrated_chars = min_hydrated_chars
        self._extract_ready_timeout_s = extract_ready_timeout_s
        self._listening_page: Page | None = None
        self._pending_downloads: list[asyncio.Task[dict[str, Any]]] = []
        self._saved_downloads: list[dict[str, Any]] = []

    def set_run_id(self, run_id: str) -> None:
        """Update run ID used to scope screenshot artifacts (AUD-02)."""
        self._run_id = run_id

    @property
    def saved_downloads(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._saved_downloads)

    async def _get_page(self) -> Page:
        return await self.manager.page()

    async def _ensure_stamped(self, page: Page) -> None:
        """Ensure interactive elements carry data-merlin-id stamps before acting."""
        has_stamps = bool(await page.evaluate(_JS_HAS_STAMPS))
        if not has_stamps:
            await extract_dom_elements(page)

    async def _locate_element(self, page: Page, element_id: int) -> Locator:
        """Resolve [data-merlin-id=n] across main DOM, open Shadow DOM, and same-origin iframes."""
        await self._ensure_stamped(page)
        selector = f'[data-merlin-id="{element_id}"]'

        main_loc = page.locator(selector)
        if await main_loc.count() > 0:
            return main_loc.first

        for frame in page.frames:
            if frame is page.main_frame:
                continue
            try:
                frame_loc = frame.locator(selector)
                if await frame_loc.count() > 0:
                    return frame_loc.first
            except (PlaywrightError, PlaywrightTimeoutError) as exc:
                logger.debug("Skipping frame during element lookup: %s", exc)

        try:
            await main_loc.wait_for(state="attached", timeout=2000.0)
            return main_loc.first
        except PlaywrightTimeoutError:
            raise LookupError(
                f"Element [data-merlin-id={element_id}] not found in page or frames"
            ) from None

    async def _save_download(self, download: Download) -> dict[str, Any]:
        safe_name = _safe_download_filename(download.suggested_filename)
        dest = _unique_destination(self._download_dir, safe_name)
        await download.save_as(str(dest))
        info: dict[str, Any] = {
            "path": str(dest),
            "suggested_filename": download.suggested_filename,
            "url": download.url,
            "size_bytes": dest.stat().st_size,
        }
        self._saved_downloads.append(info)
        if self._on_download is not None:
            self._on_download(info)
        return info

    async def attach_download_listener(self) -> None:
        """Attach passive download-capture handler to active page once (CDP-02)."""
        page = await self._get_page()
        if self._listening_page is page:
            return

        def _handle(download: Download) -> None:
            task = asyncio.create_task(self._save_download(download))
            self._pending_downloads.append(task)

        page.on("download", _handle)
        self._listening_page = page

    async def drain_downloads(self) -> list[dict[str, Any]]:
        """Await any in-flight downloads captured by attach_download_listener."""
        if not self._pending_downloads:
            return []
        tasks = list(self._pending_downloads)
        self._pending_downloads.clear()
        return list(await asyncio.gather(*tasks))

    async def click_and_download(
        self,
        action: ClickAction,
        *,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Click element n and deterministically intercept the resulting file download (CDP-02)."""
        page = await self._get_page()
        locator = await self._locate_element(page, action.n)
        async with page.expect_download(timeout=timeout_s * 1000.0) as dl_info:
            await locator.click()
        download = await dl_info.value
        saved = await self._save_download(download)
        return {"clicked_n": action.n, "download": saved, "artifacts": {"download": saved["path"]}}

    async def navigate(self, action: NavigateAction) -> dict[str, Any]:
        page = await self._get_page()
        resp = await page.goto(action.url, wait_until="domcontentloaded")
        status = resp.status if resp else 200
        title = await page.title()
        return {"url": page.url, "title": title, "status": status}

    async def click(self, action: ClickAction) -> dict[str, Any]:
        page = await self._get_page()
        locator = await self._locate_element(page, action.n)
        if not await locator.is_visible():
            # Restore CSS :hover on parent row (e.g. after terminal G1 prompt took focus).
            with contextlib.suppress(PlaywrightError, PlaywrightTimeoutError):
                await locator.locator("xpath=..").hover(timeout=2000.0)
        before_url = page.url
        ctrl_meta: dict[str, Any] = await locator.evaluate(
            """el => {
                const tag = (el.tagName || '').toUpperCase();
                const type = (el.getAttribute('type') || '').toLowerCase();
                const role = (el.getAttribute('role') || '').toLowerCase();
                const isToggle =
                  (tag === 'INPUT' && ['checkbox', 'radio'].includes(type))
                  || ['checkbox', 'radio', 'switch'].includes(role);
                const isCombo =
                  tag === 'INPUT' && Boolean(el.readOnly)
                  && (role === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox');
                return {
                  isToggle,
                  isCombo,
                  checked: ('checked' in el)
                    ? Boolean(el.checked) : el.getAttribute('aria-checked'),
                  expanded: el.getAttribute('aria-expanded'),
                  selected: el.getAttribute('aria-selected'),
                  pressed: el.getAttribute('aria-pressed'),
                  disabled: Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true',
                };
            }"""
        )
        is_toggle = bool(ctrl_meta.get("isToggle"))
        is_combo = bool(ctrl_meta.get("isCombo"))
        before_page: dict[str, Any] = {"dialogs": 0, "alerts": []}
        with contextlib.suppress(PlaywrightError):
            before_page = await page.evaluate(
                """() => ({
                    dialogs: document.querySelectorAll(
                      'dialog[open], [role="dialog"], [aria-modal="true"]'
                    ).length,
                    alerts: Array.from(
                      document.querySelectorAll('[role="alert"], [aria-live="assertive"]')
                    )
                      .map(a => (a.textContent || '').replace(/\\s+/g, ' ').trim())
                      .filter(Boolean)
                      .slice(0, 3),
                })"""
            )
        pending, saw_request, stop_track = self._track_action_requests(page)
        try:
            click_timeout = 1500.0 if (is_toggle or is_combo) else 30000.0
            try:
                await locator.click(timeout=click_timeout)
            except PlaywrightTimeoutError as exc:
                if not (is_toggle or is_combo) or "intercepts pointer events" not in str(exc):
                    raise
                if is_combo:
                    # Target-blind fallback for opacity:0 comboboxes under visible label wrappers.
                    clicked_wrap = bool(
                        await locator.evaluate(
                            """el => {
                                let cur = el.parentElement;
                                for (let d = 0; d < 4 && cur; d++, cur = cur.parentElement) {
                                  const ctrls = cur.querySelectorAll(
                                    'input, select, textarea, button, a[href], [role="combobox"]'
                                  ).length;
                                  if (ctrls > 1) break;
                                  const r = cur.getBoundingClientRect();
                                  if (r.width > 0 && r.height > 0) {
                                    cur.click();
                                    return true;
                                  }
                                }
                                return false;
                            }"""
                        )
                    )
                    if not clicked_wrap:
                        raise
                else:
                    wrap_lbl = locator.locator("xpath=ancestor::label[1]")
                    if await wrap_lbl.count() > 0:
                        await wrap_lbl.first.click()
                    else:
                        clicked_for = bool(
                            await locator.evaluate(
                                """el => {
                                    const root = (typeof el.getRootNode === 'function')
                                      ? el.getRootNode() : document;
                                    if (
                                      !el.id || !root || typeof root.querySelector !== 'function'
                                    ) {
                                      return false;
                                    }
                                    const esc = (typeof CSS !== 'undefined' && CSS.escape)
                                      ? CSS.escape(el.id) : el.id;
                                    const lbl = root.querySelector(`label[for="${esc}"]`);
                                    if (!lbl) return false;
                                    lbl.click();
                                    return true;
                                }"""
                            )
                        )
                        if not clicked_for:
                            raise
            await self._settle_after_enter(
                page,
                pending_requests=pending,
                saw_request=saw_request,
                idle_grace_s=self._select_debounce_s if is_toggle else self._click_settle_s,
            )
        finally:
            stop_track()

        navigated = page.url != before_url
        after_el: dict[str, Any] | None = None
        if not navigated:
            with contextlib.suppress(PlaywrightError):
                after_el = await locator.evaluate(
                    """el => ({
                        checked: ('checked' in el)
                          ? Boolean(el.checked) : el.getAttribute('aria-checked'),
                        expanded: el.getAttribute('aria-expanded'),
                        selected: el.getAttribute('aria-selected'),
                        pressed: el.getAttribute('aria-pressed'),
                        disabled: (
                          Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true'
                        ),
                    })"""
                )
        after_page: dict[str, Any] = before_page
        with contextlib.suppress(PlaywrightError):
            after_page = await page.evaluate(
                """() => ({
                    dialogs: document.querySelectorAll(
                      'dialog[open], [role="dialog"], [aria-modal="true"]'
                    ).length,
                    alerts: Array.from(
                      document.querySelectorAll('[role="alert"], [aria-live="assertive"]')
                    )
                      .map(a => (a.textContent || '').replace(/\\s+/g, ' ').trim())
                      .filter(Boolean)
                      .slice(0, 3),
                })"""
            )
        el_changed = bool(
            after_el is not None
            and any(
                after_el.get(k) != ctrl_meta.get(k)
                for k in ("checked", "expanded", "selected", "pressed", "disabled")
            )
        )
        dialog_changed = int(after_page.get("dialogs", 0)) != int(before_page.get("dialogs", 0))
        prev_alerts = set(before_page.get("alerts") or ())
        new_alerts = [a for a in (after_page.get("alerts") or ()) if a not in prev_alerts]
        return {
            "clicked_n": action.n,
            "url": page.url,
            "navigated": navigated,
            "state_changed": el_changed or dialog_changed,
            "dialog_changed": dialog_changed,
            "new_alerts": new_alerts,
            "checked": after_el.get("checked") if after_el is not None else None,
            "expanded": after_el.get("expanded") if after_el is not None else None,
        }

    def _track_action_requests(
        self,
        page: Page,
    ) -> tuple[set[Any] | None, list[bool] | None, Callable[[], None]]:
        if not (hasattr(page, "on") and hasattr(page, "remove_listener")):
            return None, None, lambda: None
        page_url = str(getattr(page, "url", ""))
        page_origin = (
            page_url.split("/", 3)[:3] if page_url.startswith(("http://", "https://")) else None
        )
        pending: set[Any] = set()
        # [0]=document navigation observed; [1]=any doc or same-origin fetch/xhr observed.
        saw_nav: list[bool] = [False, False]

        def _on_req(req: Any) -> None:
            rtype = getattr(req, "resource_type", None)
            if rtype == "document":
                saw_nav[0] = True
                saw_nav[1] = True
                pending.add(req)
            elif rtype in ("fetch", "xhr"):
                req_url = str(getattr(req, "url", ""))
                if page_origin is None or req_url.split("/", 3)[:3] == page_origin:
                    saw_nav[1] = True
                    pending.add(req)

        def _on_done(req: Any) -> None:
            pending.discard(req)

        page.on("request", _on_req)
        page.on("requestfinished", _on_done)
        page.on("requestfailed", _on_done)

        def _stop() -> None:
            page.remove_listener("request", _on_req)
            page.remove_listener("requestfinished", _on_done)
            page.remove_listener("requestfailed", _on_done)

        return pending, saw_nav, _stop

    async def _settle_after_enter(
        self,
        page: Page,
        *,
        pending_requests: set[Any] | None = None,
        saw_request: list[bool] | None = None,
        idle_grace_s: float = DEFAULT_ENTER_SETTLE_S,
    ) -> None:
        if saw_request is None:
            await asyncio.sleep(idle_grace_s)
        else:
            grace_deadline = time.monotonic() + idle_grace_s
            while time.monotonic() < grace_deadline:
                if saw_request[0]:
                    break
                if len(saw_request) > 1 and saw_request[1] and not pending_requests:
                    break
                await asyncio.sleep(min(0.02, self._poll_interval_s))
        if pending_requests is None:
            with contextlib.suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state(
                    "domcontentloaded", timeout=DEFAULT_ENTER_NAV_TIMEOUT_MS
                )
            with contextlib.suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state(
                    "networkidle", timeout=self._ajax_settle_timeout_s * 1000.0
                )
            return
        deadline = time.monotonic() + self._ajax_settle_timeout_s
        while pending_requests and time.monotonic() < deadline:
            await asyncio.sleep(self._poll_interval_s)
        with contextlib.suppress(PlaywrightTimeoutError):
            await page.wait_for_load_state(
                "domcontentloaded", timeout=DEFAULT_ENTER_NAV_TIMEOUT_MS
            )
        if pending_requests:
            logger.debug(
                "settle timed out with %d request(s) pending (saw_nav=%s url=%s)",
                len(pending_requests),
                saw_request[0] if saw_request is not None else None,
                page.url,
            )

    async def _read_locator_value(self, locator: Locator) -> str:
        tag = str(await locator.evaluate("el => el.tagName.toUpperCase()"))
        if tag in ("INPUT", "TEXTAREA", "SELECT"):
            return str(await locator.input_value())
        return str(await locator.inner_text())

    async def _is_password_input(self, locator: Locator) -> bool:
        return bool(
            await locator.evaluate(
                "el => (el.tagName || '').toUpperCase() === 'INPUT' && "
                "((el.getAttribute('type') || '').toLowerCase() === 'password')"
            )
        )

    async def type(self, action: TypeAction) -> dict[str, Any]:
        page = await self._get_page()
        locator = await self._locate_element(page, action.n)
        if action.clear:
            await locator.fill("")
        await locator.fill(action.text)
        is_password = await self._is_password_input(locator)
        read_back = await self._read_locator_value(locator)
        read_back_matched = read_back == action.text
        if action.press_enter:
            pending, saw_request, stop_track = self._track_action_requests(page)
            try:
                await locator.press("Enter")
                await self._settle_after_enter(
                    page, pending_requests=pending, saw_request=saw_request
                )
            finally:
                stop_track()
        return {
            "typed_n": action.n,
            "length": len(action.text),
            "read_back_value": "***" if is_password else read_back,
            "read_back_matched": read_back_matched,
            "is_password": is_password,
        }

    async def select(self, action: SelectAction) -> dict[str, Any]:
        page = await self._get_page()
        locator = await self._locate_element(page, action.n)
        match_info: dict[str, str] | None = await locator.evaluate(
            """(el, opt) => {
                const opts = Array.from(el.options || []);
                const exactLbl = opts.find(o => (o.label || o.text || '').trim() === opt);
                if (exactLbl) {
                  return { mode: 'label', val: (exactLbl.label || exactLbl.text).trim() };
                }
                const exactVal = opts.find(o => o.value === opt);
                if (exactVal) return { mode: 'value', val: exactVal.value };
                const low = opt.trim().toLowerCase();
                const ciLbl = opts.find(
                  o => (o.label || o.text || '').trim().toLowerCase() === low
                );
                if (ciLbl) return { mode: 'label', val: (ciLbl.label || ciLbl.text).trim() };
                return null;
            }""",
            action.option,
        )
        before_url = page.url
        pending, saw_request, stop_track = self._track_action_requests(page)
        try:
            if match_info is not None and match_info["mode"] == "label":
                selected = await locator.select_option(label=match_info["val"])
            elif match_info is not None and match_info["mode"] == "value":
                selected = await locator.select_option(value=match_info["val"])
            else:
                raise ValueError(
                    f"Option {action.option!r} not found in <select> element {action.n}"
                )
            current_val: str | None = None
            with contextlib.suppress(PlaywrightError):
                current_val = str(await locator.evaluate("el => el.value"))
            await self._settle_after_enter(
                page,
                pending_requests=pending,
                saw_request=saw_request,
                idle_grace_s=self._select_debounce_s,
            )
        finally:
            stop_track()
        navigated = page.url != before_url
        selection_verified = bool(selected) and (
            (current_val is not None and current_val in selected) or navigated
        )
        return {
            "selected_n": action.n,
            "option": action.option,
            "values": selected,
            "url": page.url,
            "navigated": navigated,
            "selection_verified": selection_verified,
        }

    async def read(self, action: ReadAction) -> dict[str, Any]:
        page = await self._get_page()
        locator = await self._locate_element(page, action.n)
        if await self._is_password_input(locator):
            return {"read_n": action.n, "value": "***", "is_password": True}
        val = await self._read_locator_value(locator)
        return {"read_n": action.n, "value": val}

    async def scroll_into_view(self, action: ScrollIntoViewAction) -> dict[str, Any]:
        """Scroll element n into view and re-observe page state (DOM-04)."""
        page = await self._get_page()
        locator = await self._locate_element(page, action.n)
        await locator.scroll_into_view_if_needed()
        state = await observe_web_page(page)
        return {"scrolled_n": action.n, "element_count": len(state.elements)}

    async def scroll(self, action: ScrollAction) -> dict[str, Any]:
        """Scroll viewport dynamically in the requested direction."""
        page = await self._get_page()
        delta = action.amount * self._default_scroll_px
        dx = delta if action.direction == "right" else (-delta if action.direction == "left" else 0)
        dy = delta if action.direction == "down" else (-delta if action.direction == "up" else 0)
        pos: dict[str, Any] = await page.evaluate(
            "([dx, dy]) => { window.scrollBy(dx, dy); "
            "return { x: Math.round(window.scrollX), y: Math.round(window.scrollY) }; }",
            [dx, dy],
        )
        return {
            "direction": action.direction,
            "dx": dx,
            "dy": dy,
            "scroll_x": int(pos["x"]),
            "scroll_y": int(pos["y"]),
        }

    async def press(self, action: PressAction) -> dict[str, Any]:
        """Press a normalized keyboard key or shortcut, settling if Enter triggers navigation."""
        page = await self._get_page()
        before_url = page.url
        pw_key = normalize_playwright_key(action.key)
        await page.keyboard.press(pw_key)
        if pw_key == "Enter":
            await self._settle_after_enter(page)
        return {
            "pressed": pw_key,
            "url": page.url,
            "navigated": page.url != before_url,
        }

    async def go_back(self, *, timeout_s: float = 10.0) -> dict[str, Any]:
        """Navigate back one entry in browser history (supports MPA and SPA history)."""
        page = await self._get_page()
        before_url = page.url
        resp = await page.go_back(wait_until="domcontentloaded", timeout=timeout_s * 1000.0)
        after_url = page.url
        if after_url in ("", "about:blank") and before_url not in ("", "about:blank"):
            await page.go_forward(wait_until="domcontentloaded", timeout=timeout_s * 1000.0)
            raise RuntimeError(
                f"Browser cannot go back: no prior history page before {before_url!r}"
            )
        if resp is None and after_url == before_url:
            raise RuntimeError(
                f"Browser cannot go back: no prior history entry from {before_url!r}"
            )
        status = resp.status if resp is not None else 200
        title = await page.title()
        return {"url": after_url, "title": title, "status": status}

    async def extract_text(
        self,
        *,
        max_chars: int | None = None,
        selector: str | None = None,
    ) -> dict[str, Any]:
        """Extract visible readable text from HTML5 landmarks without DOM mutation."""
        requested_cap = max_chars if max_chars is not None else self._default_extract_chars
        if requested_cap < 1:
            raise ValueError("max_chars must be >= 1")
        cap = min(requested_cap, self._max_allowed_extract_chars)
        if cap < requested_cap:
            logger.warning("Clamping extract_text max_chars=%d -> %d", requested_cap, cap)
        page = await self._get_page()
        raw: dict[str, Any] = {"found": False, "text": "", "total_chars": 0, "source": "body"}
        for attempt in range(3):
            with contextlib.suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state(
                    "domcontentloaded", timeout=DEFAULT_ENTER_NAV_TIMEOUT_MS
                )
            try:
                raw = await page.evaluate(_JS_EXTRACT_TEXT, [selector, cap])
            except PlaywrightError as exc:
                if "Execution context was destroyed" not in str(exc) or attempt == 2:
                    raise
                await asyncio.sleep(0.25)
                continue
            if bool(raw.get("found", False)) or selector is not None or attempt == 2:
                break
            await asyncio.sleep(0.25)
        if not bool(raw.get("found", False)):
            raise LookupError(f"extract_text selector not found: {selector!r}")
        text = str(raw["text"])
        total_chars = int(raw["total_chars"])
        truncated = bool(raw["truncated"])
        if (
            selector is None
            and raw.get("source") == "main"
            and self._min_hydrated_chars > 0
            and self._extract_ready_timeout_s > 0.0
            and len(text.strip()) < self._min_hydrated_chars
        ):
            deadline = time.monotonic() + self._extract_ready_timeout_s
            while time.monotonic() < deadline:
                await asyncio.sleep(self._poll_interval_s)
                with contextlib.suppress(PlaywrightError):
                    retry_raw = await page.evaluate(_JS_EXTRACT_TEXT, [selector, cap])
                    if bool(retry_raw.get("found", False)):
                        raw = retry_raw
                        text = str(raw["text"])
                        total_chars = int(raw["total_chars"])
                        truncated = bool(raw["truncated"])
                        if len(text.strip()) >= self._min_hydrated_chars:
                            break
            if len(text.strip()) < self._min_hydrated_chars:
                logger.debug(
                    "extract_text main remained short after %.2fs (%d chars) on %s",
                    self._extract_ready_timeout_s,
                    len(text.strip()),
                    page.url,
                )
        if truncated:
            logger.warning(
                "extract_text truncated on %s: %d/%d chars (source=%s)",
                page.url,
                len(text),
                total_chars,
                raw["source"],
            )
        return {
            "url": page.url,
            "title": await page.title(),
            "text": text,
            "char_count": len(text),
            "total_chars": total_chars,
            "truncated": truncated,
            "source_selector": str(raw["source"]),
        }

    async def _poll_until(
        self,
        *,
        description: str,
        timeout_s: float,
        check: Callable[[], Any],
    ) -> None:
        deadline = time.monotonic() + timeout_s
        last_seen = ""
        while True:
            matched, last_seen = await check()
            if matched:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"wait_until timed out after {timeout_s:.2f}s waiting for {description}; "
                    f"last_seen={last_seen!r}"
                )
            await asyncio.sleep(self._poll_interval_s)

    async def wait_until(self, action: WaitUntilAction) -> dict[str, Any]:
        """Wait for url:, title:, element:, value: conditions or legacy load/selector (CDP-03)."""
        page = await self._get_page()
        timeout_ms = action.timeout_s * 1000.0
        cond = action.condition

        if cond in _LOAD_STATES:
            await page.wait_for_load_state(cond, timeout=timeout_ms)  # type: ignore[arg-type]
        elif cond.startswith("url:"):
            target = cond[4:]
            if not target:
                raise ValueError("wait_until('url:<substring>') requires a non-empty substring")

            async def _check_url() -> tuple[bool, str]:
                cur = page.url
                return (target in cur, cur)

            await self._poll_until(description=cond, timeout_s=action.timeout_s, check=_check_url)
        elif cond.startswith("title:"):
            target = cond[6:]
            if not target:
                raise ValueError("wait_until('title:<substring>') requires a non-empty substring")

            async def _check_title() -> tuple[bool, str]:
                cur = await page.title()
                return (target in cur, cur)

            await self._poll_until(
                description=cond, timeout_s=action.timeout_s, check=_check_title
            )
        elif cond.startswith("element:"):
            selector = cond[8:].strip()
            if not selector:
                raise ValueError("wait_until('element:<selector>') requires a CSS selector")
            await page.wait_for_selector(selector, timeout=timeout_ms)
        elif cond.startswith("value:"):
            body = cond[6:]
            if "=" not in body:
                raise ValueError("wait_until('value:<selector>=<expected>') requires '='")
            selector, expected = body.split("=", 1)
            selector = selector.strip()
            if not selector:
                raise ValueError("wait_until('value:<selector>=<expected>') requires a selector")

            async def _check_value() -> tuple[bool, str]:
                try:
                    loc = page.locator(selector).first
                    if await loc.count() == 0:
                        return (False, "<missing>")
                    tag = str(await loc.evaluate("el => el.tagName.toUpperCase()"))
                    cur = (
                        await loc.input_value()
                        if tag in ("INPUT", "TEXTAREA", "SELECT")
                        else await loc.inner_text()
                    )
                    return (cur == expected, cur)
                except (PlaywrightError, PlaywrightTimeoutError) as exc:
                    return (False, f"<{type(exc).__name__}: {exc}>")

            await self._poll_until(
                description=cond, timeout_s=action.timeout_s, check=_check_value
            )
        else:
            await page.wait_for_selector(cond, timeout=timeout_ms)

        return {"condition": cond, "satisfied": True}

    async def screenshot(self, action: ScreenshotAction) -> dict[str, Any]:
        path = self._artifact_store.allocate_screenshot_path(
            run_id=self._run_id,
            label=action.note or "web",
            kind="manual",
        )
        await self.manager.capture_screenshot(path, region=action.region)
        return {
            "artifacts": {"screenshot": str(path)},
            "note": action.note,
            "region": action.region,
        }

    async def done(self, action: DoneAction) -> dict[str, Any]:
        return {"completed": True, "summary": action.summary}

    async def fail(self, action: FailAction) -> dict[str, Any]:
        return {"completed": False, "reason": action.reason}


def register_web_executors(dispatcher: ActionDispatcher, actuator: WebActuator) -> None:
    """Register all web-capable Action DSL executors into an ActionDispatcher."""
    dispatcher.register("navigate", actuator.navigate)  # type: ignore[arg-type]
    dispatcher.register("click", actuator.click)  # type: ignore[arg-type]
    dispatcher.register("type", actuator.type)  # type: ignore[arg-type]
    dispatcher.register("select", actuator.select)  # type: ignore[arg-type]
    dispatcher.register("read", actuator.read)  # type: ignore[arg-type]
    dispatcher.register("press", actuator.press)  # type: ignore[arg-type]
    dispatcher.register("scroll", actuator.scroll)  # type: ignore[arg-type]
    dispatcher.register("scroll_into_view", actuator.scroll_into_view)  # type: ignore[arg-type]
    dispatcher.register("wait_until", actuator.wait_until)  # type: ignore[arg-type]
    dispatcher.register("screenshot", actuator.screenshot)  # type: ignore[arg-type]
    dispatcher.register("done", actuator.done)  # type: ignore[arg-type]
    dispatcher.register("fail", actuator.fail)  # type: ignore[arg-type]