"""CT-OCRV contract tests encoding Doc 1 FS-7, NFR-6, INV-7, and Doc 5 §4.2."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from merlin.adapters.perception.dom import PlaywrightManager
from merlin.adapters.perception.escalation import (
    EscalationCounter,
    EscalationExhaustedError,
    PerceptionEscalator,
)
from merlin.adapters.perception.ocr import (
    OcrLine,
    OcrResult,
    OcrUnavailableError,
    WindowsOcrEngine,
    ocr_result_to_elements,
)
from merlin.adapters.perception.vision import EgressAuditStore, RemoteVisionEscalator
from merlin.core.audit import ArtifactStore
from merlin.core.compact import ElementRecord
from merlin.pool.gemini import GeminiAdapter
from merlin.pool.ledger import CallLedger
from merlin.pool.mock import DeterministicMockProvider, MockStep
from merlin.pool.models import (
    ChatMessage,
    ChatRequest,
    ImageAttachment,
    PoolConfig,
    ProviderConfig,
)
from merlin.pool.router import ModelRouter


def _make_pool_config(*, include_non_vision_first: bool = False) -> PoolConfig:
    providers: list[ProviderConfig] = []
    if include_non_vision_first:
        providers.append(
            ProviderConfig(
                id="text-only",
                adapter="mock",
                api_key_env="MOCK_KEY",
                model="mock-text",
                tier="vision",
                roles=("vision",),
                priority=1,
                supports_vision=False,
            )
        )
    providers.append(
        ProviderConfig(
            id="mock-vision",
            adapter="mock",
            api_key_env="MOCK_KEY",
            model="mock-vis",
            tier="vision",
            roles=("vision",),
            priority=2,
            supports_vision=True,
        )
    )
    return PoolConfig(
        role_to_tier={
            "decide": "small",
            "extract": "small",
            "compact": "small",
            "plan": "large",
            "replan": "large",
            "vision": "vision",
        },
        providers=tuple(providers),
    )


async def test_ct_ocrv01_windows_media_ocr_returns_text_boxes_and_pseudo_records(
    tmp_path: Path,
) -> None:
    """CT-OCRV #1: Real Windows.Media.Ocr extracts text, boxes, and offset pseudo-records."""
    if sys.platform != "win32":
        pytest.skip("Windows.Media.Ocr is Windows-only")

    img_path = tmp_path / "ocr_fixture.png"
    mgr = PlaywrightManager(headless=True)
    try:
        page = await mgr.start()
        await page.set_content(
            '<html><body style="background:#fff;margin:20px;">'
            '<div style="font-family:Arial;font-size:48px;color:#000;">MERLIN OCR 2026</div>'
            "</body></html>"
        )
        await page.screenshot(path=str(img_path))
    finally:
        await mgr.close()

    engine = WindowsOcrEngine()
    try:
        result = engine.recognize_image(img_path, offset=(100, 50))
    except OcrUnavailableError as exc:
        pytest.skip(f"No OCR language pack on runner: {exc}")

    assert "MERLIN" in result.text.upper()
    assert len(result.lines) > 0
    assert result.latency_ms >= 0.0
    elems = ocr_result_to_elements(result)
    assert elems[0].bounds is not None
    assert elems[0].bounds[0] >= 100
    assert elems[0].bounds[1] >= 50
    assert elems[0].selector_hint == "ocr:id=1"


async def test_ct_ocrv02_gemini_inline_image_and_router_skips_non_vision(tmp_path: Path) -> None:
    """CT-OCRV #2: GeminiAdapter emits inlineData; ModelRouter skips non-vision providers."""
    captured: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": '{"elements": []}'}]}}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
                "modelVersion": "gemini-test",
            },
        )

    cfg = ProviderConfig(
        id="gemini-vision",
        adapter="gemini",
        api_key_env="GEMINI_API_KEY",
        model="gemini-test",
        tier="vision",
        roles=("vision",),
        priority=1,
        supports_vision=True,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        adapter = GeminiAdapter(cfg, api_key="test-key", client=client)
        req = ChatRequest(
            role="vision",
            request_id="vis-1",
            messages=(
                ChatMessage(role="system", content="JSON only"),
                ChatMessage(
                    role="user",
                    content="Find buttons",
                    images=(ImageAttachment(mime_type="image/png", data_base64="AAAA"),),
                ),
            ),
        )
        await adapter.chat(req)

    parts = captured["body"]["contents"][0]["parts"]
    assert parts[1] == {"inlineData": {"mimeType": "image/png", "data": "AAAA"}}

    # System message with image is rejected explicitly
    with pytest.raises(ValueError, match="systemInstruction"):
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
            adapter = GeminiAdapter(cfg, api_key="test-key", client=client)
            await adapter.chat(
                ChatRequest(
                    role="vision",
                    request_id="vis-bad",
                    messages=(
                        ChatMessage(
                            role="system",
                            content="sys",
                            images=(ImageAttachment(mime_type="image/png", data_base64="AA"),),
                        ),
                    ),
                )
            )

    # ModelRouter skips supports_vision=False provider and logs NoVisionSupport hop
    ledger = CallLedger(tmp_path / "pool.db")
    vis_mock = DeterministicMockProvider(
        [MockStep(content='{"elements": []}')],
        provider_id="mock-vision",
        model="mock-vis",
    )
    router = ModelRouter(
        _make_pool_config(include_non_vision_first=True),
        ledger,
        adapters={"mock-vision": vis_mock},
    )
    trace = await router.chat_with_trace(req)
    assert trace.response.provider == "mock-vision"
    assert trace.hops[0].error_type == "NoVisionSupport"


async def test_ct_ocrv03_escalation_order_egress_audit_and_nfr6(tmp_path: Path) -> None:
    """CT-OCRV #3: Strict structure->OCR->vision ladder, INV-7 egress log, NFR-6 <5% check."""
    shot = tmp_path / "canvas.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    class _FakeOcr:
        def __init__(self, lines: tuple[OcrLine, ...]) -> None:
            self._lines = lines

        def recognize_image(
            self,
            _image_path: Path,
            *,
            offset: tuple[int, int] = (0, 0),
            language_tag: str | None = None,
            timeout_s: float = 15.0,
        ) -> OcrResult:
            _ = offset, language_tag, timeout_s
            return OcrResult(language="en-US", text="ok", lines=self._lines, latency_ms=10.0)

    db_path = tmp_path / "egress.db"
    artifacts = ArtifactStore(tmp_path / "audit")
    egress = EgressAuditStore(db_path)
    vis_payload = json.dumps(
        {"elements": [{"role": "button", "label": "Canvas Save", "bounds": [10, 20, 90, 60]}]}
    )
    mock_vis = DeterministicMockProvider(
        [MockStep(content=vis_payload)],
        provider_id="mock-vision",
        model="mock-vis",
    )
    router = ModelRouter(
        _make_pool_config(),
        CallLedger(db_path),
        adapters={"mock-vision": mock_vis},
    )
    vision = RemoteVisionEscalator(router, artifacts, egress)

    # 1. Structure sufficient -> neither OCR nor vision called
    counter = EscalationCounter()
    esc_struct = PerceptionEscalator(
        ocr=_FakeOcr(()),
        vision=vision,
        counter=counter,
    )
    r1 = await esc_struct.resolve(
        structure_elements=(ElementRecord(role="button", label="OK"),),
        run_id="run-1",
        step_index=0,
    )
    assert r1.tier == "structure"
    assert egress.list_entries() == []

    # 2. Structure empty, OCR non-empty -> stops at Tier-2 (zero egress!)
    esc_ocr = PerceptionEscalator(
        ocr=_FakeOcr((OcrLine(text="Submit", bounds=(1, 2, 50, 20)),)),
        vision=vision,
        counter=counter,
    )
    r2 = await esc_ocr.resolve(
        structure_elements=(),
        run_id="run-1",
        step_index=1,
        screenshot_path=shot,
    )
    assert r2.tier == "ocr"
    assert r2.elements[0].label == "Submit"
    assert egress.list_entries() == []

    # 3. Structure empty AND OCR empty -> escalates to Tier-3 with INV-7 egress row
    r3 = await esc_struct.resolve(
        structure_elements=(),
        run_id="run-1",
        step_index=2,
        screenshot_path=shot,
        tree_quality="none",
        ambiguity_reason="canvas_only",
    )
    assert r3.tier == "vision"
    assert r3.elements[0].label == "Canvas Save"
    rows = egress.list_entries(run_id="run-1")
    assert len(rows) == 1
    assert rows[0].reason == "canvas_only;ocr_empty"
    assert Path(rows[0].artifact_path).is_file()
    assert egress.count_missing_reason() == 0

    # Empty reason rejected explicitly (INV-7)
    with pytest.raises(ValueError, match="INV-7"):
        await vision.analyze_image(shot, run_id="run-1", step_index=3, reason="   ")

    # NFR-6 rate check: 1/3 = 33.3% breaches <5%
    assert counter.tier3_steps == 1
    assert counter.nfr6_ok is False
    for idx in range(3, 21):
        counter.record(
            run_id="run-1", step_index=idx, tier="structure", reason="ok", element_count=1
        )
    # 1/21 = 4.76% < 5%
    assert counter.nfr6_ok is True

    # No vision backend wired -> fails loudly instead of silently returning []
    esc_none = PerceptionEscalator(ocr=_FakeOcr(()), vision=None)
    with pytest.raises(EscalationExhaustedError, match="ocr_empty"):
        await esc_none.resolve(
            structure_elements=(),
            run_id="run-1",
            step_index=22,
            screenshot_path=shot,
        )


def test_ct_ocrv04_hosting_adr_recorded() -> None:
    """OCRV-04: Hosting decision memo exists in docs/DECISIONS.md."""
    text = Path("docs/DECISIONS.md").read_text(encoding="utf-8")
    assert "ADR-028" in text
    assert "OmniParser" in text
    assert "gemini-3.5-flash-lite" in text