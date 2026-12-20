"""Unit tests for Playwright lifecycle, DOM walker, and CDP actuation."""

from __future__ import annotations

from pathlib import Path

from merlin.adapters.action.cdp import WebActuator, register_web_executors
from merlin.adapters.perception.dom import (
    PlaywrightManager,
    extract_dom_elements,
    observe_web_page,
)
from merlin.core.compact import render_compact_state
from merlin.core.dsl import ActionDispatcher, parse_action

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "web"


async def test_playwright_manager_lifecycle_and_launch_survives_x10() -> None:
    """DOM-01: Manager survives rapid launch and close cycles without leaking processes."""
    for _ in range(10):
        mgr = PlaywrightManager(headless=True)
        try:
            page = await mgr.start()
            assert not page.is_closed()
        finally:
            await mgr.close()


async def test_persistent_profile_stores_data(tmp_path: Path) -> None:
    """DOM-01: Persistent context preserves cookies and local storage across restarts."""
    fixture_url = (FIXTURES_DIR / "simple_form.html").as_uri()
    user_data = tmp_path / "browser_profile"

    mgr1 = PlaywrightManager(headless=True, user_data_dir=user_data)
    try:
        p1 = await mgr1.start()
        await p1.goto(fixture_url)
        await p1.evaluate("localStorage.setItem('merlin_sess', 'token_42')")
    finally:
        await mgr1.close()

    mgr2 = PlaywrightManager(headless=True, user_data_dir=user_data)
    try:
        p2 = await mgr2.start()
        await p2.goto(fixture_url)
        stored_val = await p2.evaluate("localStorage.getItem('merlin_sess')")
        assert stored_val == "token_42"
    finally:
        await mgr2.close()


async def test_dom_walker_extracts_interactive_elements_from_fixture() -> None:
    """DOM-02: Extracts inputs, selects, buttons, checkboxes; skips hidden & decorative."""
    fixture_url = (FIXTURES_DIR / "simple_form.html").as_uri()
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.goto(fixture_url)
        elements = await extract_dom_elements(page)

        # Confirm expected interactive roles
        roles = [e.role for e in elements]
        assert "input" in roles
        assert "select" in roles
        assert "checkbox" in roles
        assert "button" in roles

        # Verify password is recognized and marked
        pwd_elem = next(e for e in elements if e.automation_id == "password")
        assert pwd_elem.is_password is True
        assert pwd_elem.value == "9999"

        # Verify select options captured
        select_elem = next(e for e in elements if e.role == "select")
        assert "HBL" in select_elem.options
        assert "Meezan" in select_elem.options

        # Verify disabled button marked disabled
        disabled_btn = next(e for e in elements if e.automation_id == "btn-disabled")
        assert disabled_btn.enabled is False

        # Verify hidden element is excluded
        labels = [e.label for e in elements]
        assert "Invisible Button" not in labels

        # DOM-05: Walker feeds CompactPageState cleanly
        state = await observe_web_page(page)
        rendered = render_compact_state(state)
        assert "[PAGE]" in rendered.text
        assert 'title="MERLIN Test Portal"' in rendered.text
        assert rendered.retained_count == len(elements)
    finally:
        await mgr.close()


async def test_cdp_actuation_verbs_end_to_end_via_dispatcher() -> None:
    """CDP-01: Verifies navigate, click, type, select, read via ActionDispatcher."""
    fixture_url = (FIXTURES_DIR / "simple_form.html").as_uri()
    mgr = PlaywrightManager(headless=True)
    try:
        actuator = WebActuator(mgr)
        dispatcher = ActionDispatcher()
        register_web_executors(dispatcher, actuator)

        # 1. Navigate
        r_nav = await dispatcher.execute(parse_action(f'navigate("{fixture_url}")'))
        assert r_nav.success is True

        # Walk elements to stamp data-merlin-id
        page = await mgr.page()
        elements = await extract_dom_elements(page)
        user_elem = next(e for e in elements if e.automation_id == "username")
        amount_elem = next(e for e in elements if e.automation_id == "amount")
        bank_elem = next(e for e in elements if e.role == "select")
        submit_elem = next(e for e in elements if e.automation_id == "btn-submit")

        user_id = int(user_elem.selector_hint.split('"')[1])  # type: ignore[union-attr]
        amount_id = int(amount_elem.selector_hint.split('"')[1])  # type: ignore[union-attr]
        bank_id = int(bank_elem.selector_hint.split('"')[1])  # type: ignore[union-attr]
        submit_id = int(submit_elem.selector_hint.split('"')[1])  # type: ignore[union-attr]

        # 2. Type
        r_type = await dispatcher.execute(parse_action(f'type({user_id}, "PK-987654")'))
        assert r_type.success is True

        # 3. Read back value
        r_read = await dispatcher.execute(parse_action(f"read({user_id})"))
        assert r_read.success is True
        assert r_read.output["value"] == "PK-987654"

        # 4. Select option
        r_select = await dispatcher.execute(parse_action(f'select({bank_id}, "Meezan")'))
        assert r_select.success is True

        r_read_select = await dispatcher.execute(parse_action(f"read({bank_id})"))
        assert r_read_select.output["value"] == "Meezan"

        # 5. Type into amount
        r_amt = await dispatcher.execute(parse_action(f'type({amount_id}, "15000")'))
        assert r_amt.success is True

        # 6. Click button
        r_click = await dispatcher.execute(parse_action(f"click({submit_id})"))
        assert r_click.success is True
    finally:
        await mgr.close()