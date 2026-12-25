"""Unit tests for PR #24 full-stack MultiBodyRuntime and live_adapter wiring."""

from __future__ import annotations

from pathlib import Path

from merlin.adapters.action.fsops import QuarantineStore
from merlin.adapters.perception.escalation import PerceptionEscalator
from merlin.adapters.perception.ocr import OcrLine, OcrResult
from merlin.adapters.perception.profiles import AppProfile, AppProfileStore
from merlin.core.audit import ArtifactStore
from merlin.core.dsl import FsAction, NavigateAction
from merlin.core.verify import FileExistsSpec, UrlContainsSpec, ValueMatchesSpec
from merlin.evals.live_adapter import build_live_runtime, step_expect_from_spec
from merlin.evals.schema import TaskStepSpec
from merlin.runtime import MultiBodyRuntime


async def test_runtime_routes_fs_tools_and_blocks_demoted_profiles(tmp_path: Path) -> None:
    blocked = AppProfile(
        id="blocked-site",
        display_name="Blocked",
        kind="web",
        match_patterns=("blocked.example",),
        tree_quality="rich",
        preferred_perception="dom",
        demoted=True,
    )
    notified: list[tuple[str, str]] = []

    def _notify(user: str, text: str) -> bool:
        notified.append((user, text))
        return True

    rt = MultiBodyRuntime(
        headless=True,
        artifact_store=ArtifactStore(tmp_path / "audit"),
        quarantine=QuarantineStore(quarantine_root=tmp_path / ".merlin_trash"),
        profile_store=AppProfileStore((blocked,)),
        notify_fn=_notify,
        run_id="rt-test",
    )
    try:
        # Demoted profile returns explicit failed ResultEnvelope (SFR-4)
        nav = await rt.act(NavigateAction(url="https://blocked.example/login"), 0)
        assert nav.success is False
        assert "demoted" in (nav.error or "").lower()

        # fs.* routes through FsOperator without changing active body
        src = tmp_path / "a.txt"
        dst = tmp_path / "b.txt"
        src.write_text("hi", encoding="utf-8")
        res_cp = await rt.act(FsAction(op="copy", src=str(src), dst=str(dst)), 1)
        assert res_cp.success is True
        assert dst.read_text(encoding="utf-8") == "hi"

        # Non-GUI tool executor routes cleanly
        res_nt = await rt.execute_tool("notify", {"user": "op", "text": "hello"}, step_index=2)
        assert res_nt.success is True
        assert notified == [("op", "hello")]

        res_unk = await rt.execute_tool("missing.tool", {}, step_index=3)
        assert res_unk.success is False
        assert "No executor" in (res_unk.error or "")

        # Desktop probe before any window is focused returns empty context cleanly
        rt._active_body = "desktop"
        obs = await rt.probe()
        assert obs.url is None
        assert obs.elements == {}
    finally:
        await rt.close()


async def test_runtime_perceive_escalates_when_tree_quality_none(tmp_path: Path) -> None:
    class _StubOcr:
        def recognize_image(
            self,
            _p: Path,
            *,
            offset: tuple[int, int] = (0, 0),
            language_tag: str | None = None,
            timeout_s: float = 15.0,
        ) -> OcrResult:
            _ = offset, language_tag, timeout_s
            return OcrResult(
                language="en-US",
                text="Canvas Button",
                lines=(OcrLine(text="Canvas Button", bounds=(10, 10, 90, 40)),),
                latency_ms=5.0,
            )

    escalator = PerceptionEscalator(ocr=_StubOcr())
    rt = MultiBodyRuntime(
        headless=True,
        artifact_store=ArtifactStore(tmp_path / "audit"),
        escalator=escalator,
        run_id="rt-esc",
    )
    try:
        page = await rt._pw.start()
        await page.set_content("<html><title>Canvas</title><body><p>Empty</p></body></html>")
        state = await rt.perceive()
        assert state.mode == "ocr"
        assert state.elements[0].label == "Canvas Button"
        assert escalator.counter.tier2_steps == 1
        assert escalator.counter.tier3_steps == 0
    finally:
        await rt.close()


async def test_build_live_runtime_and_step_expect_helpers(tmp_path: Path) -> None:
    stack = build_live_runtime(
        db_path=tmp_path / "live.db",
        artifacts_dir=tmp_path / "audit",
        quarantine_root=tmp_path / ".merlin_trash",
    )
    try:
        assert len(stack.profiles.list_all()) == 11
        stack.runtime.set_run_id("run-42")
        assert stack.runtime.escalation_counter is not None
    finally:
        await stack.runtime.close()

    s_url = TaskStepSpec(
        step_index=0,
        description="nav",
        tool="browser.navigate",
        args={"url": "https://the-internet.herokuapp.com/login"},
        expect_kind="url_contains",
    )
    exp_url = step_expect_from_spec(s_url, {})
    assert isinstance(exp_url, UrlContainsSpec)
    assert exp_url.substring == "the-internet.herokuapp.com/login"

    s_file = TaskStepSpec(
        step_index=1,
        description="copy",
        tool="fs.copy",
        args={"dst": "$row.out"},
        expect_kind="file_exists",
    )
    exp_file = step_expect_from_spec(s_file, {"out": str(tmp_path / "out.csv")})
    assert isinstance(exp_file, FileExistsSpec)

    s_val = TaskStepSpec(
        step_index=2,
        description="type",
        tool="uia.type",
        args={"text": "$row.msg"},
        expect_kind="value_matches",
    )
    exp_val = step_expect_from_spec(s_val, {"msg": "مرلن ٹیسٹ"})
    assert isinstance(exp_val, ValueMatchesSpec)
    assert exp_val.expected == "مرلن ٹیسٹ"

    # Unbound param stays None rather than emitting fake literal expectation
    assert step_expect_from_spec(s_val, {}) is None


async def test_runtime_skips_escalation_on_unloaded_blank_tab(tmp_path: Path) -> None:
    calls: list[str] = []

    class _FailIfCalledOcr:
        def recognize_image(
            self,
            _p: Path,
            *,
            offset: tuple[int, int] = (0, 0),
            language_tag: str | None = None,
            timeout_s: float = 15.0,
        ) -> OcrResult:
            _ = offset, language_tag, timeout_s
            calls.append("ocr")
            raise AssertionError("OCR must not run on an unloaded about:blank tab")

    escalator = PerceptionEscalator(ocr=_FailIfCalledOcr())
    rt = MultiBodyRuntime(
        headless=True,
        artifact_store=ArtifactStore(tmp_path / "audit"),
        escalator=escalator,
        run_id="rt-blank",
    )
    try:
        state = await rt.perceive()
        assert state.elements == ()
        assert calls == []
        assert escalator.counter.tier2_steps == 0
        assert escalator.counter.tier3_steps == 0
    finally:
        await rt.close()
