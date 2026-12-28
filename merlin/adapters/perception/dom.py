"""Playwright Chromium manager and fast V8 DOM walker (DOM-01, DOM-02, DOM-03, DOM-05)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from playwright.async_api import (
    Browser,
    BrowserContext,
    Locator,
    Page,
    Playwright,
    async_playwright,
)

from merlin.core.compact import CompactPageState, ElementRecord

DEFAULT_SENSITIVE_MASK_SELECTORS: tuple[str, ...] = (
    'input[type="password"]',
    'input[autocomplete^="cc-"]',
    'input[autocomplete="one-time-code"]',
)

# Native JavaScript walker executed inside Chromium V8 (DOM-02, DOM-03).
# Pierces open Shadow DOM and same-origin iframes, stamps data-merlin-id,
# and returns structured elements in <15 ms.
_JS_WALKER_SCRIPT = """
() => {
  const elements = [];
  let currentId = 1;

  // Clean previous stamps recursively across main DOM, open Shadow DOM, and same-origin iframes
  function clearStamps(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll('[data-merlin-id]').forEach(el => el.removeAttribute('data-merlin-id'));
    root.querySelectorAll('*').forEach(el => {
      if (el.shadowRoot) clearStamps(el.shadowRoot);
      if (el.tagName === 'IFRAME') {
        try {
          const doc = el.contentDocument || (el.contentWindow && el.contentWindow.document);
          if (doc) clearStamps(doc);
        } catch (e) {
          // Cross-origin iframe blocked by browser security boundary
        }
      }
    });
  }
  clearStamps(document);

  function shouldPruneSubtree(el, style) {
    if (!el || el.nodeType !== Node.ELEMENT_NODE) return true;
    if (style.display === 'none') return true;
    const inputType = (el.getAttribute('type') || '').toLowerCase();
    const isStyledToggle =
      el.tagName === 'INPUT' && (inputType === 'checkbox' || inputType === 'radio');
    return style.opacity === '0' && !isStyledToggle;
  }

  function isElementRenderable(el, style) {
    if (style.visibility === 'hidden' || style.display === 'contents') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function getLabel(el) {
    const ariaLabel = el.getAttribute('aria-label');
    if (ariaLabel && ariaLabel.trim()) return ariaLabel.trim();

    const root = (typeof el.getRootNode === 'function') ? el.getRootNode() : document;
    const lookupById = (id) => {
      if (!id || !root) return null;
      if (typeof root.getElementById === 'function') return root.getElementById(id);
      if (typeof root.querySelector === 'function' && typeof CSS !== 'undefined') {
        return root.querySelector('#' + CSS.escape(id));
      }
      return null;
    };

    const readableText = (node) => {
      if (!node) return '';
      if (typeof node.innerText === 'string' && node.innerText.trim()) {
        return node.innerText.trim();
      }
      if (!node.querySelector || !node.querySelector('style, script')) {
        return (node.textContent || '').trim();
      }
      const clone = node.cloneNode(true);
      clone.querySelectorAll('style, script').forEach(s => s.remove());
      return (clone.textContent || '').trim();
    };

    const ariaLabelledBy = el.getAttribute('aria-labelledby');
    if (ariaLabelledBy) {
      const parts = ariaLabelledBy
        .split(/\\s+/)
        .map(id => readableText(lookupById(id)))
        .filter(Boolean);
      if (parts.length > 0) return parts.join(' ');
    }

    if (el.id && root && typeof root.querySelector === 'function') {
      const escapedId = (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(el.id) : el.id;
      const labelTag = root.querySelector(`label[for="${escapedId}"]`);
      const lblTxt = readableText(labelTag);
      if (lblTxt) return lblTxt;
    }

    const wrapLabel = (typeof el.closest === 'function') ? el.closest('label') : null;
    if (wrapLabel) {
      const clone = wrapLabel.cloneNode(true);
      clone.querySelectorAll('style, script, select, textarea, input').forEach(s => s.remove());
      const wrapText = (clone.textContent || '').replace(/\\s+/g, ' ').trim();
      if (wrapText) return wrapText;
    }

    const placeholder = el.getAttribute('placeholder');
    if (placeholder && placeholder.trim()) return placeholder.trim();

    const title = el.getAttribute('title');
    if (title && title.trim()) return title.trim();

    const inputType = (el.getAttribute('type') || '').toLowerCase();
    if (el.tagName === 'INPUT' && ['button', 'submit', 'reset'].includes(inputType)) {
      const btnVal = (el.value || '').trim();
      if (btnVal) return btnVal;
    }

    if (['BUTTON', 'A', 'SUMMARY'].includes(el.tagName)) {
      const text = readableText(el);
      if (text) return text;
    }

    return '';
  }

  function inspectNode(el) {
    if (!el || el.nodeType !== Node.ELEMENT_NODE) return;
    const style = window.getComputedStyle(el);
    if (shouldPruneSubtree(el, style)) return;
    const canEmit = isElementRenderable(el, style);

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

    if (canEmit) {
      const isBtn = tag === 'BUTTON' || tag === 'SUMMARY' || roleAttr === 'button';
      const isInputBtn = tag === 'INPUT' && ['button', 'submit', 'reset'].includes(type);
      if (isBtn || isInputBtn) {
        role = 'button';
        interactive = true;
        if (tag === 'SUMMARY') {
          const parentDetails = el.closest && el.closest('details');
          if (parentDetails) expanded = Boolean(parentDetails.open);
        } else if (el.hasAttribute('aria-expanded')) {
          expanded = el.getAttribute('aria-expanded') === 'true';
        }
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
        const isReqSelect = el.hasAttribute('required');
        options = Array.from(el.options)
          .filter(o => !o.disabled && !(isReqSelect && (o.value || '').trim() === ''))
          .map(o => o.text.trim() || o.value.trim())
          .filter(Boolean);
        value = el.value || '';
      }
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

      const btnAttrType = (tag === 'BUTTON' && el.form && !el.hasAttribute('type'))
        ? 'submit'
        : type;
      const attrs = {};
      if (btnAttrType) attrs.type = btnAttrType;
      if (el.readOnly) attrs.readonly = 'true';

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
        selector_hint: `[data-merlin-id="${merlinId}"]`,
        attributes: attrs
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

    // Do not expose hidden body controls inside a collapsed <details> accordion.
    if (tag === 'DETAILS' && !el.open) {
      Array.from(el.children)
        .filter(child => child.tagName && child.tagName.toUpperCase() === 'SUMMARY')
        .forEach(inspectNode);
      return;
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

    async def capture_screenshot(
        self,
        destination: Path,
        *,
        full_page: bool = True,
        region: tuple[int, int, int, int] | None = None,
        mask_sensitive: bool = True,
        extra_mask_selectors: tuple[str, ...] = (),
    ) -> Path:
        """Capture full-page or region screenshot masking password/card/OTP fields (SEC-1)."""
        p = await self.page()
        destination.parent.mkdir(parents=True, exist_ok=True)
        masks: list[Locator] = (
            [
                p.locator(sel)
                for sel in (*DEFAULT_SENSITIVE_MASK_SELECTORS, *extra_mask_selectors)
            ]
            if mask_sensitive
            else []
        )
        if region is not None:
            x, y, width, height = region
            if x < 0 or y < 0 or width <= 0 or height <= 0:
                raise ValueError("region must be (x>=0, y>=0, width>0, height>0)")
            await p.screenshot(
                path=str(destination),
                full_page=False,
                clip={"x": x, "y": y, "width": width, "height": height},
                mask=masks,
            )
        else:
            await p.screenshot(path=str(destination), full_page=full_page, mask=masks)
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
            await asyncio.sleep(0)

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
        raw_attrs = item.get("attributes")
        attrs = (
            {str(k): str(v) for k, v in raw_attrs.items()}
            if isinstance(raw_attrs, dict)
            else {}
        )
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
            attributes=attrs,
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


async def scroll_virtual_list(
    page: Page,
    predicate: Callable[[CompactPageState], bool],
    *,
    container_selector: str | None = None,
    step_px: int = 400,
    max_scrolls: int = 100,
    settle_s: float = 0.05,
) -> tuple[CompactPageState, bool]:
    """Scroll container or window incrementally, re-observing until predicate matches (DOM-04)."""
    if step_px <= 0:
        raise ValueError("step_px must be > 0")
    if max_scrolls < 0:
        raise ValueError("max_scrolls must be >= 0")

    state = await observe_web_page(page)
    if predicate(state):
        return state, True

    for _ in range(max_scrolls):
        metrics: dict[str, Any] = await page.evaluate(
            """([sel, delta]) => {
                if (sel) {
                    const el = document.querySelector(sel);
                    if (!el) return { found: false, before: 0, after: 0 };
                    const before = el.scrollTop;
                    el.scrollTop = Math.min(el.scrollHeight, before + delta);
                    return { found: true, before, after: el.scrollTop };
                }
                const before = window.scrollY;
                window.scrollBy(0, delta);
                return { found: true, before, after: window.scrollY };
            }""",
            [container_selector, step_px],
        )
        if not bool(metrics.get("found", False)):
            raise LookupError(f"Scroll container not found: {container_selector!r}")
        if settle_s > 0:
            await asyncio.sleep(settle_s)
        state = await observe_web_page(page)
        if predicate(state):
            return state, True
        if float(metrics["after"]) <= float(metrics["before"]):
            break

    return state, False