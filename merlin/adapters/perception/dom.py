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

  function isCustomReadonlyCombo(el) {
    if (!el || el.tagName !== 'INPUT' || !el.readOnly) return false;
    const roleAttr = (el.getAttribute('role') || '').toLowerCase();
    return roleAttr === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox';
  }

  function shouldPruneSubtree(el, style) {
    if (!el || el.nodeType !== Node.ELEMENT_NODE) return true;
    if (style.display === 'none') return true;
    const inputType = (el.getAttribute('type') || '').toLowerCase();
    const isStyledToggle =
      el.tagName === 'INPUT' && (inputType === 'checkbox' || inputType === 'radio');
    return style.opacity === '0' && !isStyledToggle && !isCustomReadonlyCombo(el);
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

    const roleAttr = (el.getAttribute('role') || '').toLowerCase();
    const textRoles = [
      'button', 'link', 'tab', 'menuitem', 'menuitemcheckbox', 'menuitemradio',
      'option', 'radio', 'checkbox', 'switch', 'combobox', 'listbox'
    ];
    if (['BUTTON', 'A', 'SUMMARY'].includes(el.tagName) || textRoles.includes(roleAttr)) {
      const text = readableText(el);
      if (text) {
        return ['combobox', 'listbox'].includes(roleAttr) ? text.slice(0, 120) : text;
      }
    }

    if (isCustomReadonlyCombo(el)) {
      let best = '';
      let cur = el.parentElement;
      for (let d = 0; d < 6 && cur; d++, cur = cur.parentElement) {
        const cTag = (cur.tagName || '').toUpperCase();
        if (['BODY', 'MAIN', 'FORM', 'TABLE', 'UL', 'OL'].includes(cTag)) break;
        const ctrls = cur.querySelectorAll
          ? cur.querySelectorAll(
              'input, select, textarea, button, a[href], [role="combobox"]'
            ).length
          : 0;
        if (ctrls > 1) break;
        const t = ((typeof cur.innerText === 'string' ? cur.innerText : cur.textContent) || '')
          .replace(/\\s+/g, ' ').trim();
        if (t && t.length <= 60) best = t;
      }
      if (best) return best;
    }

    const img = el.querySelector && el.querySelector('img[alt]');
    if (img) {
      const alt = (img.getAttribute('alt') || '').trim();
      if (alt) return alt;
    }

    return '';
  }

  const _PRICE_OR_STOCK_RE =
    /(?:(?:Rs\.?|PKR|USD|EUR|GBP|\$|€|£)\s*[\d,]+(?:\.\d{1,2})?|\bout of stock\b|\bin stock\b)/i;

  function classifyRegion(el, tag, type) {
    if (el.closest && el.closest('dialog[open], [role="dialog"], [aria-modal="true"]')) {
      return 'dialog';
    }
    if (type === 'search' || (el.closest && el.closest('[role="search"], form[role="search"]'))) {
      return 'search';
    }
    const ph = (el.getAttribute && (el.getAttribute('placeholder') || '')) || '';
    if (tag === 'INPUT' && /\bsearch\b/i.test(ph)) {
      return 'search';
    }
    const form = el.closest && el.closest('form');
    const roleAttr = (el.getAttribute && (el.getAttribute('role') || '').toLowerCase()) || '';
    if (
      form
      && form.querySelector(
        'input[type="search"], input[name*="search" i], input[name="q" i], '
        + 'input[placeholder*="search" i]'
      )
    ) {
      const isDirectSearchCtrl =
        ['INPUT', 'TEXTAREA', 'SELECT', 'BUTTON'].includes(tag) || roleAttr === 'button';
      const isLoneSearchLink =
        tag === 'A'
        && el.parentElement
        && el.parentElement.querySelectorAll('a[href]').length <= 1;
      if (isDirectSearchCtrl || isLoneSearchLink) {
        return 'search';
      }
    }
    const insideMain = Boolean(el.closest && el.closest('main, article, [role="main"]'));
    if (el.closest && el.closest('header, footer, aside, [role="banner"], [role="contentinfo"]')) {
      return 'chrome';
    }
    if (!insideMain && el.closest && el.closest('nav, [role="navigation"]')) {
      return 'chrome';
    }
    if (insideMain) {
      return 'main';
    }
    return 'other';
  }

  function getContext(el, label, region) {
    if (region === 'chrome' || !el.closest) return '';
    const dlg = el.closest('dialog[open], [role="dialog"], [aria-modal="true"]');
    if (dlg) {
      const dlgLbl = (dlg.getAttribute('aria-label') || '').trim();
      if (dlgLbl && dlgLbl.toLowerCase() !== label.toLowerCase()) return dlgLbl.slice(0, 80);
      const h = dlg.querySelector('h1, h2, h3, h4, [role="heading"]');
      const ht = h ? (h.textContent || '').replace(/\s+/g, ' ').trim() : '';
      if (ht && ht.toLowerCase() !== label.toLowerCase()) return ht.slice(0, 80);
    }
    const fs = el.closest('fieldset');
    if (fs) {
      const lg = fs.querySelector('legend');
      const lt = lg ? (lg.textContent || '').replace(/\s+/g, ' ').trim() : '';
      if (lt && lt.toLowerCase() !== label.toLowerCase()) return lt.slice(0, 80);
    }
    let cur = el.parentElement;
    for (let depth = 0; depth < 6 && cur; depth++, cur = cur.parentElement) {
      const cTag = (cur.tagName || '').toUpperCase();
      if (cTag === 'BODY' || cTag === 'MAIN' || cTag === 'FORM') break;
      const cRole = (cur.getAttribute('role') || '').toLowerCase();
      const isItem = ['ARTICLE', 'LI', 'TR'].includes(cTag) || cRole === 'listitem';
      const ctrlCount = cur.querySelectorAll
        ? cur.querySelectorAll('a[href], button, [role="button"], input, select').length
        : 0;
      if (ctrlCount > 8) break;
      if (!isItem && !cur.querySelector) continue;
      const heading = cur.querySelector('h1, h2, h3, h4, h5, [role="heading"]');
      const hText = heading ? (heading.textContent || '').replace(/\\s+/g, ' ').trim() : '';
      const partsTxt = [];
      const tw = document.createTreeWalker(cur, NodeFilter.SHOW_TEXT);
      let tn;
      while ((tn = tw.nextNode())) {
        const pt = tn.parentElement ? tn.parentElement.tagName : '';
        if (pt === 'SCRIPT' || pt === 'STYLE') continue;
        const tv = (tn.nodeValue || '').trim();
        if (tv) partsTxt.push(tv);
      }
      const rawText = partsTxt.join(' ').replace(/\\s+/g, ' ').trim();
      const priceMatch = rawText.match(_PRICE_OR_STOCK_RE);
      const parts = [];
      if (hText && hText.toLowerCase() !== label.toLowerCase()) parts.push(hText.slice(0, 52));
      if (priceMatch && (!hText || !hText.includes(priceMatch[0]))) parts.push(priceMatch[0]);
      if (parts.length > 0) return parts.join(' | ').slice(0, 80);
      if (isItem && rawText && rawText.length <= 120) {
        if (rawText.toLowerCase() !== label.toLowerCase()) return rawText.slice(0, 80);
      }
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

    let extraSelected = null;
    let extraPressed = null;

    if (canEmit && tag !== 'OPTION') {
      const isBtn = tag === 'BUTTON' || tag === 'SUMMARY' || roleAttr === 'button';
      const isCustomCombo =
        isCustomReadonlyCombo(el)
        || (
          !['SELECT', 'INPUT', 'TEXTAREA'].includes(tag)
          && ['combobox', 'listbox'].includes(roleAttr)
        );
      const isInputBtn = tag === 'INPUT' && ['button', 'submit', 'reset'].includes(type);
      if (isBtn || isInputBtn || isCustomCombo) {
        role = 'button';
        interactive = true;
        if (tag === 'SUMMARY') {
          const parentDetails = el.closest && el.closest('details');
          if (parentDetails) expanded = Boolean(parentDetails.open);
        } else if (el.hasAttribute('aria-expanded')) {
          expanded = el.getAttribute('aria-expanded') === 'true';
        }
        if (el.hasAttribute('aria-pressed')) {
          extraPressed = el.getAttribute('aria-pressed') === 'true' ? 'true' : 'false';
        }
      } else if (tag === 'A' && el.hasAttribute('href')) {
        role = 'link';
        interactive = true;
        value = el.getAttribute('href');
      } else if (roleAttr === 'link' && tag !== 'A') {
        role = 'link';
        interactive = true;
        value = el.getAttribute('href') || null;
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
        const isReqSelect =
          el.hasAttribute('required') || el.getAttribute('aria-required') === 'true';
        options = Array.from(el.options)
          .filter(o => !o.disabled && !(isReqSelect && (o.value || '').trim() === ''))
          .map(o => o.text.trim() || o.value.trim())
          .filter(Boolean);
        const selOpt = el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
        if (!selOpt || selOpt.disabled || (isReqSelect && (selOpt.value || '').trim() === '')) {
          value = '';
        } else {
          value = (selOpt.text || selOpt.value || '').trim();
        }
      } else if (['checkbox', 'switch', 'menuitemcheckbox'].includes(roleAttr)) {
        role = 'checkbox';
        interactive = true;
        const ac = el.getAttribute('aria-checked');
        checked = ac === 'true' ? true : (ac === 'false' ? false : null);
      } else if (['radio', 'menuitemradio'].includes(roleAttr)) {
        role = 'radio';
        interactive = true;
        const ac = el.getAttribute('aria-checked');
        checked = ac === 'true' ? true : (ac === 'false' ? false : null);
      } else if (['option', 'tab', 'menuitem'].includes(roleAttr)) {
        role = 'menuitem';
        interactive = true;
        if (el.hasAttribute('aria-selected')) {
          extraSelected = el.getAttribute('aria-selected') === 'true' ? 'true' : 'false';
        }
        if (el.hasAttribute('aria-expanded')) {
          expanded = el.getAttribute('aria-expanded') === 'true';
        }
      } else if (
        el.isContentEditable
        && (!el.parentElement || !el.parentElement.isContentEditable)
      ) {
        role = 'input';
        interactive = true;
        value = (el.innerText || '').trim();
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
      const label = getLabel(el);
      const region = classifyRegion(el, tag, type);
      const ctx = getContext(el, label, region);
      const attrs = {};
      if (btnAttrType) attrs.type = btnAttrType;
      if (el.readOnly) attrs.readonly = 'true';
      if (roleAttr && ['combobox', 'listbox', 'option', 'tab', 'switch'].includes(roleAttr)) {
        attrs.aria_role = roleAttr;
      }
      if (extraSelected !== null) attrs.selected = extraSelected;
      if (extraPressed !== null) attrs.pressed = extraPressed;
      if (el.getAttribute('aria-invalid') === 'true') attrs.invalid = 'true';
      attrs.region = region;
      if (ctx) attrs.ctx = ctx;

      elements.push({
        id: merlinId,
        role: role,
        label: label,
        value: value,
        options: options,
        required: el.hasAttribute('required') || el.getAttribute('aria-required') === 'true',
        enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true',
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


_JS_WINDOW_META_SCRIPT = """
() => {
  if (!document.body) return [];
  const out = [];
  const seen = new Set();
  const isVisible = (el) => {
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  let dialogs = 0;
  document.querySelectorAll('dialog[open], [role="dialog"], [aria-modal="true"]').forEach(el => {
    if (dialogs >= 2 || !isVisible(el)) return;
    let t = (el.getAttribute('aria-label') || '').trim();
    if (!t) {
      const h = el.querySelector('h1, h2, h3, h4, [role="heading"]');
      t = h ? (h.textContent || '').replace(/\\s+/g, ' ').trim() : '';
    }
    if (t && !seen.has('d:' + t)) {
      seen.add('d:' + t);
      out.push(['dialog', t.slice(0, 120)]);
      dialogs++;
    }
  });
  let alerts = 0;
  document.querySelectorAll('[role="alert"], [aria-live="assertive"], [aria-live="polite"]')
    .forEach(el => {
      if (alerts >= 3 || !isVisible(el)) return;
      const t = (el.textContent || '').replace(/\\s+/g, ' ').trim();
      if (t && !seen.has('a:' + t)) {
        seen.add('a:' + t);
        out.push(['alert', t.slice(0, 120)]);
        alerts++;
      }
    });
  return out;
}
"""


async def observe_web_page(page: Page) -> CompactPageState:
    """Extract page state and return inbound CompactPageState (DOM-05)."""
    title = await page.title()
    url = page.url
    elements = await extract_dom_elements(page)
    raw_meta: list[Any] = await page.evaluate(_JS_WINDOW_META_SCRIPT)
    window_meta = tuple(
        (str(pair[0]), str(pair[1]))
        for pair in raw_meta
        if isinstance(pair, list) and len(pair) == 2
    )
    return CompactPageState(
        title=title,
        url=url,
        mode="dom",
        elements=tuple(elements),
        window_metadata=window_meta,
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