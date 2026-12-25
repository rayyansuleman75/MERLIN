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
  const skipTags = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'SVG', 'TEMPLATE']);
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
    if (node.hasAttribute('hidden') || node.getAttribute('aria-hidden') === 'true') return;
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
        default_extract_chars: int = 8000,
    ) -> None:
        if default_scroll_px < 1:
            raise ValueError("default_scroll_px must be >= 1")
        if default_extract_chars < 1:
            raise ValueError("default_extract_chars must be >= 1")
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

        raise LookupError(f"Element [data-merlin-id={element_id}] not found in page or frames")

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
        await locator.click()
        return {"clicked_n": action.n}

    async def _settle_after_enter(self, page: Page) -> None:
        await asyncio.sleep(DEFAULT_ENTER_SETTLE_S)
        with contextlib.suppress(PlaywrightTimeoutError):
            await page.wait_for_load_state(
                "domcontentloaded", timeout=DEFAULT_ENTER_NAV_TIMEOUT_MS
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
            await locator.press("Enter")
            await self._settle_after_enter(page)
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
        match_by: str | None = await locator.evaluate(
            """(el, opt) => {
                const opts = Array.from(el.options || []);
                if (opts.some(o => (o.label || o.text || '').trim() === opt)) return 'label';
                if (opts.some(o => o.value === opt)) return 'value';
                return null;
            }""",
            action.option,
        )
        if match_by == "label":
            selected = await locator.select_option(label=action.option)
        elif match_by == "value":
            selected = await locator.select_option(value=action.option)
        else:
            raise ValueError(
                f"Option {action.option!r} not found in <select> element {action.n}"
            )
        return {"selected_n": action.n, "option": action.option, "values": selected}

    async def read(self, action: ReadAction) -> dict[str, Any]:
        page = await self._get_page()
        locator = await self._locate_element(page, action.n)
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
        cap = max_chars if max_chars is not None else self._default_extract_chars
        if cap < 1:
            raise ValueError("max_chars must be >= 1")
        page = await self._get_page()
        with contextlib.suppress(PlaywrightTimeoutError):
            await page.wait_for_load_state(
                "domcontentloaded", timeout=DEFAULT_ENTER_NAV_TIMEOUT_MS
            )
        raw: dict[str, Any]
        try:
            raw = await page.evaluate(_JS_EXTRACT_TEXT, [selector, cap])
        except PlaywrightError as exc:
            if "Execution context was destroyed" not in str(exc):
                raise
            with contextlib.suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state(
                    "domcontentloaded", timeout=DEFAULT_ENTER_NAV_TIMEOUT_MS
                )
            raw = await page.evaluate(_JS_EXTRACT_TEXT, [selector, cap])
        if not bool(raw.get("found", False)):
            raise LookupError(f"extract_text selector not found: {selector!r}")
        text = str(raw["text"])
        return {
            "url": page.url,
            "title": await page.title(),
            "text": text,
            "char_count": len(text),
            "total_chars": int(raw["total_chars"]),
            "truncated": bool(raw["truncated"]),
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