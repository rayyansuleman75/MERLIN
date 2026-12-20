"""Playwright Chromium manager and fast V8 DOM walker (DOM-01, DOM-02, DOM-03, DOM-05)."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from merlin.core.compact import CompactPageState, ElementRecord

# Native JavaScript walker executed inside Chromium V8 (DOM-02, DOM-03).
# Pierces open Shadow DOM and same-origin iframes, stamps data-merlin-id,
# and returns structured elements in <15 ms.
_JS_WALKER_SCRIPT = """
() => {
  const elements = [];
  let currentId = 1;

  // Clean any previous stamps
  document.querySelectorAll('[data-merlin-id]').forEach(el => el.removeAttribute('data-merlin-id'));

  function isVisible(el) {
    if (!el || el.nodeType !== Node.ELEMENT_NODE) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function getLabel(el) {
    const ariaLabel = el.getAttribute('aria-label');
    if (ariaLabel && ariaLabel.trim()) return ariaLabel.trim();

    const ariaLabelledBy = el.getAttribute('aria-labelledby');
    if (ariaLabelledBy) {
      const labelElem = document.getElementById(ariaLabelledBy);
      if (labelElem && labelElem.textContent && labelElem.textContent.trim()) {
        return labelElem.textContent.trim();
      }
    }

    if (el.id) {
      const labelTag = document.querySelector(`label[for="${el.id}"]`);
      if (labelTag && labelTag.textContent && labelTag.textContent.trim()) {
        return labelTag.textContent.trim();
      }
    }

    const placeholder = el.getAttribute('placeholder');
    if (placeholder && placeholder.trim()) return placeholder.trim();

    const title = el.getAttribute('title');
    if (title && title.trim()) return title.trim();

    // For buttons and links, use direct text
    if (['BUTTON', 'A'].includes(el.tagName)) {
      const text = el.innerText || el.textContent;
      if (text && text.trim()) return text.trim();
    }

    return '';
  }

  function inspectNode(el) {
    if (!isVisible(el)) return;

    const tag = el.tagName.toUpperCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    const roleAttr = (el.getAttribute('role') || '').toLowerCase();

    let role = null;
    let interactive = false;
    let value = null;
    let options = [];
    let isPassword = false;
    let checked = null;
    let expanded = null;

    const isBtn = tag === 'BUTTON' || roleAttr === 'button';
    const isInputBtn = tag === 'INPUT' && ['button', 'submit', 'reset'].includes(type);
    if (isBtn || isInputBtn) {
      role = 'button';
      interactive = true;
    } else if (tag === 'A' && el.hasAttribute('href')) {
      role = 'link';
      interactive = true;
      value = el.getAttribute('href');
    } else if (tag === 'INPUT') {
      if (type === 'password') {
        role = 'input';
        interactive = true;
        isPassword = true;
        value = el.value || '';
      } else if (['checkbox', 'radio'].includes(type)) {
        role = type;
        interactive = true;
        checked = el.checked;
      } else if (!['hidden', 'button', 'submit', 'reset'].includes(type)) {
        role = 'input';
        interactive = true;
        value = el.value || '';
      }
    } else if (tag === 'TEXTAREA') {
      role = 'input';
      interactive = true;
      value = el.value || '';
    } else if (tag === 'SELECT') {
      role = 'select';
      interactive = true;
      options = Array.from(el.options).map(o => o.text.trim() || o.value.trim());
      value = el.value || '';
    }

    if (interactive && role) {
      const merlinId = currentId++;
      el.setAttribute('data-merlin-id', String(merlinId));

      const rect = el.getBoundingClientRect();
      const bounds = [
        Math.round(rect.left),
        Math.round(rect.top),
        Math.round(rect.right),
        Math.round(rect.bottom)
      ];

      elements.push({
        id: merlinId,
        role: role,
        label: getLabel(el),
        value: value,
        options: options,
        required: el.hasAttribute('required'),
        enabled: !el.disabled,
        checked: checked,
        expanded: expanded,
        is_password: isPassword,
        interactive: true,
        bounds: bounds,
        automation_id: el.id || null,
        selector_hint: `[data-merlin-id="${merlinId}"]`
      });
    }

    // Pierce Shadow DOM
    if (el.shadowRoot) {
      Array.from(el.shadowRoot.children).forEach(inspectNode);
    }

    // Traverse same-origin iframes
    if (tag === 'IFRAME') {
      try {
        const doc = el.contentDocument || el.contentWindow.document;
        if (doc && doc.body) {
          Array.from(doc.body.children).forEach(inspectNode);
        }
      } catch (e) {
        // Cross-origin iframe blocked by security boundary
      }
    }

    // Traverse child nodes
    Array.from(el.children).forEach(inspectNode);
  }

  inspectNode(document.body);
  return elements;
}
"""


class PlaywrightManager:
    """Manages Chromium browser lifecycle, contexts, and profiles (DOM-01)."""

    def __init__(
        self,
        *,
        headless: bool = True,
        user_data_dir: Path | None = None,
    ) -> None:
        self._headless = headless
        self._user_data_dir = user_data_dir
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

    async def start(self) -> Page:
        """Launch Chromium and return the active Page."""
        if self._page is not None and not self._page.is_closed():
            return self._page

        self._pw = await async_playwright().start()
        if self._user_data_dir:
            self._user_data_dir.mkdir(parents=True, exist_ok=True)
            self._context = await self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self._user_data_dir),
                headless=self._headless,
            )
            pages = self._context.pages
            self._page = pages[0] if pages else await self._context.new_page()
        else:
            self._browser = await self._pw.chromium.launch(headless=self._headless)
            self._context = await self._browser.new_context()
            self._page = await self._context.new_page()

        return self._page

    async def page(self) -> Page:
        """Get or start the active Page."""
        if self._page is None or self._page.is_closed():
            return await self.start()
        return self._page

    async def capture_screenshot(self, destination: Path, *, full_page: bool = True) -> Path:
        """Capture screenshot to destination path."""
        p = await self.page()
        destination.parent.mkdir(parents=True, exist_ok=True)
        await p.screenshot(path=str(destination), full_page=full_page)
        return destination

    async def close(self) -> None:
        """Close page, context, browser, and playwright cleanly."""
        if self._context:
            with contextlib.suppress(Exception):
                await self._context.close()
            self._context = None
            self._page = None

        if self._browser:
            with contextlib.suppress(Exception):
                await self._browser.close()
            self._browser = None

        if self._pw:
            with contextlib.suppress(Exception):
                await self._pw.stop()
            self._pw = None

    async def __aenter__(self) -> Page:
        return await self.start()

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()


async def extract_dom_elements(page: Page) -> list[ElementRecord]:
    """Execute native V8 walker on page and return validated ElementRecords (DOM-02, DOM-03)."""
    raw_elements: list[dict[str, Any]] = await page.evaluate(_JS_WALKER_SCRIPT)
    records: list[ElementRecord] = []
    for item in raw_elements:
        bounds = item.get("bounds")
        bounds_tuple = tuple(bounds) if isinstance(bounds, list) and len(bounds) == 4 else None
        record = ElementRecord(
            role=item["role"],
            label=item.get("label", ""),
            value=item.get("value"),
            options=tuple(item.get("options", ())),
            required=bool(item.get("required", False)),
            enabled=bool(item.get("enabled", True)),
            checked=item.get("checked"),
            expanded=item.get("expanded"),
            is_password=bool(item.get("is_password", False)),
            interactive=True,
            patterns=(),
            bounds=bounds_tuple,
            automation_id=item.get("automation_id"),
            selector_hint=item.get("selector_hint"),
        )
        records.append(record)
    return records


async def observe_web_page(page: Page) -> CompactPageState:
    """Extract page state and return inbound CompactPageState (DOM-05)."""
    title = await page.title()
    url = page.url
    elements = await extract_dom_elements(page)
    return CompactPageState(
        title=title,
        url=url,
        mode="dom",
        elements=tuple(elements),
        window_metadata=(),
    )