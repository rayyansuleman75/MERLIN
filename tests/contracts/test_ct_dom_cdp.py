"""CT-DOM and CT-CDP contract test suites encoding Doc 1 FS-5, FS-8, and Doc 5 §4.2."""

from __future__ import annotations

from pathlib import Path

from merlin.adapters.action.cdp import WebActuator, register_web_executors
from merlin.adapters.perception.dom import (
    PlaywrightManager,
    extract_dom_elements,
    scroll_virtual_list,
)
from merlin.core.audit import ArtifactStore
from merlin.core.dsl import ActionDispatcher, ClickAction, parse_action

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "web"


async def test_ct_dom_pierces_shadow_dom_and_same_origin_iframe() -> None:
    """CT-DOM #2: Shadow DOM piercing + same-origin iframe traversal finds elements."""
    fixture_url = (FIXTURES_DIR / "shadow_iframe.html").as_uri()
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.goto(fixture_url)
        elements = await extract_dom_elements(page)

        labels = [e.label for e in elements]
        # Host button
        assert "Host Button" in labels
        # Shadow root controls pierced
        assert "Shadow Button" in labels
        assert "Shadow input" in labels
        # Iframe controls pierced
        assert "Iframe Button" in labels
        assert "Iframe text" in labels
    finally:
        await mgr.close()


async def test_ct_dom_excludes_decorative_nodes() -> None:
    """CT-DOM #1: Interactive elements captured; decorative paragraph nodes excluded."""
    fixture_url = (FIXTURES_DIR / "simple_form.html").as_uri()
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.goto(fixture_url)
        elements = await extract_dom_elements(page)

        # All captured elements must have an interactive role
        assert all(e.interactive for e in elements)
        labels = [e.label for e in elements]
        assert not any("decorative descriptive text" in lbl.lower() for lbl in labels)
    finally:
        await mgr.close()


async def test_ct_cdp_screenshot_capture_and_wait_until(tmp_path: Path) -> None:
    """CT-CDP #3 & #4: wait_until + full/region screenshots saved in run-scoped store."""
    fixture_url = (FIXTURES_DIR / "simple_form.html").as_uri()
    store = ArtifactStore(tmp_path / "audit")
    mgr = PlaywrightManager(headless=True)
    try:
        actuator = WebActuator(mgr, artifact_store=store, run_id="run-ct-cdp")
        dispatcher = ActionDispatcher()
        register_web_executors(dispatcher, actuator)

        await dispatcher.execute(parse_action(f'navigate("{fixture_url}")'))

        r_wait = await dispatcher.execute(parse_action('wait_until("#btn-submit", 5.0)'))
        assert r_wait.success is True

        # Full screenshot stored under run-scoped AUD-02 dir
        r_shot = await dispatcher.execute(parse_action('screenshot("audit checkpoint")'))
        assert r_shot.success is True
        shot_path = Path(r_shot.artifacts["screenshot"])
        assert shot_path.is_file()
        assert shot_path.parent.name == "run-ct-cdp"
        full_size = shot_path.stat().st_size
        assert full_size > 0

        # Region-cropped screenshot (CDP-04)
        r_crop = await dispatcher.execute(
            parse_action({"verb": "screenshot", "note": "crop", "region": [0, 0, 120, 80]})
        )
        assert r_crop.success is True
        crop_path = Path(r_crop.artifacts["screenshot"])
        assert crop_path.is_file()
        assert crop_path.stat().st_size > 0
        assert len(store.list_run_artifacts("run-ct-cdp")) == 2
    finally:
        await mgr.close()


async def test_ct_cdp_actuates_inside_same_origin_iframe() -> None:
    """Iframe elements stamped by DOM walker can be clicked and typed via page.frames."""
    fixture_url = (FIXTURES_DIR / "shadow_iframe.html").as_uri()
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.goto(fixture_url)
        elements = await extract_dom_elements(page)
        iframe_input = next(e for e in elements if e.label == "Iframe text")
        iframe_btn = next(e for e in elements if e.label == "Iframe Button")
        in_id = int(iframe_input.selector_hint.split('"')[1])  # type: ignore[union-attr]
        btn_id = int(iframe_btn.selector_hint.split('"')[1])  # type: ignore[union-attr]

        actuator = WebActuator(mgr)
        dispatcher = ActionDispatcher()
        register_web_executors(dispatcher, actuator)

        r_type = await dispatcher.execute(parse_action(f'type({in_id}, "inside iframe")'))
        assert r_type.success is True
        r_read = await dispatcher.execute(parse_action(f"read({in_id})"))
        assert r_read.output["value"] == "inside iframe"
        r_click = await dispatcher.execute(parse_action(f"click({btn_id})"))
        assert r_click.success is True
    finally:
        await mgr.close()


async def test_ct_dom04_virtualized_list_row_200_addressable() -> None:
    """DOM-04: True virtualized list mounts row 200 after incremental scroll + re-observe."""
    fixture_url = (FIXTURES_DIR / "virtual_list.html").as_uri()
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.goto(fixture_url)

        initial = await extract_dom_elements(page)
        assert not any(e.label == "Row 200" for e in initial)

        state, found = await scroll_virtual_list(
            page,
            lambda st: any(e.label == "Row 200" for e in st.elements),
            container_selector="#list-container",
            step_px=400,
            max_scrolls=40,
            settle_s=0.05,
        )
        assert found is True
        row_200 = next(e for e in state.elements if e.label == "Row 200")
        row_id = int(row_200.selector_hint.split('"')[1])  # type: ignore[union-attr]

        actuator = WebActuator(mgr)
        res = await actuator.scroll_into_view(parse_action(f"scroll_into_view({row_id})"))  # type: ignore[arg-type]
        assert res["scrolled_n"] == row_id
        assert res["element_count"] > 0
    finally:
        await mgr.close()


async def test_ct_cdp02_and_cdp03_spa_waits_and_download_interception(tmp_path: Path) -> None:
    """CDP-02/03: All 4 wait_until conditions (url/title/element/value) + file download."""
    fixture_url = (FIXTURES_DIR / "spa_async.html").as_uri()
    dl_dir = tmp_path / "downloads"
    saved_events: list[dict[str, object]] = []
    mgr = PlaywrightManager(headless=True)
    try:
        actuator = WebActuator(
            mgr,
            download_dir=dl_dir,
            on_download=lambda info: saved_events.append(info),
        )
        dispatcher = ActionDispatcher()
        register_web_executors(dispatcher, actuator)

        await dispatcher.execute(parse_action(f'navigate("{fixture_url}")'))
        elements = await extract_dom_elements(await mgr.page())
        id_for = {
            e.label: int(e.selector_hint.split('"')[1])  # type: ignore[union-attr]
            for e in elements
        }

        await dispatcher.execute(parse_action(f'click({id_for["Navigate Hash"]})'))
        r_url = await dispatcher.execute(parse_action('wait_until("url:#/dashboard", 5.0)'))
        assert r_url.success is True

        await dispatcher.execute(parse_action(f'click({id_for["Update Title"]})'))
        r_title = await dispatcher.execute(parse_action('wait_until("title:SPA Ready", 5.0)'))
        assert r_title.success is True

        await dispatcher.execute(parse_action(f'click({id_for["Mount Banner"]})'))
        r_elem = await dispatcher.execute(
            parse_action('wait_until("element:#async-banner", 5.0)')
        )
        assert r_elem.success is True

        await dispatcher.execute(parse_action(f'click({id_for["Update Status"]})'))
        r_val = await dispatcher.execute(
            parse_action('wait_until("value:#status-field=COMPLETE", 5.0)')
        )
        assert r_val.success is True

        # CDP-02 deterministic download + collision auto-rename (FR-ACT-07)
        d1 = await actuator.click_and_download(ClickAction(n=id_for["Download Report"]))
        d2 = await actuator.click_and_download(ClickAction(n=id_for["Download Report"]))
        p1 = Path(d1["download"]["path"])
        p2 = Path(d2["download"]["path"])
        assert p1.is_file() and p1.name == "report.csv"
        assert p2.is_file() and p2.name == "report_1.csv"
        assert p1.stat().st_size > 0
        assert len(saved_events) == 2
    finally:
        await mgr.close()