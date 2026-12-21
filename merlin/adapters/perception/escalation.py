"""Structure -> local OCR -> remote vision escalation policy & NFR-6 counter (OCRV-03)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from merlin.adapters.perception.ocr import (
    OcrResult,
    OcrUnavailableError,
    ocr_result_to_elements,
)
from merlin.adapters.perception.profiles import TreeQuality
from merlin.core.compact import ElementRecord

PerceptionTier = Literal["structure", "ocr", "vision"]
NFR6_MAX_TIER3_RATE = 0.05


class OcrBackend(Protocol):
    def recognize_image(
        self,
        image_path: Path,
        *,
        offset: tuple[int, int] = (0, 0),
        language_tag: str | None = None,
        timeout_s: float = 15.0,
    ) -> OcrResult: ...


class VisionBackend(Protocol):
    async def analyze_image(
        self,
        image_path: Path,
        *,
        run_id: str,
        step_index: int,
        reason: str,
        task_hint: str = "",
        max_tokens: int = 1024,
    ) -> tuple[ElementRecord, ...]: ...


class EscalationExhaustedError(RuntimeError):
    """Raised when structure is absent/ambiguous and no fallback tier succeeded."""


@dataclass(frozen=True)
class EscalationEvent:
    run_id: str
    step_index: int
    tier: PerceptionTier
    reason: str
    element_count: int


@dataclass(frozen=True)
class EscalationResult:
    tier: PerceptionTier
    elements: tuple[ElementRecord, ...]
    reason: str


@dataclass
class EscalationCounter:
    """Tracks Tier-2 OCR and Tier-3 vision escalation rates per run/suite (FR-PER-08, NFR-6)."""

    total_steps: int = 0
    tier1_steps: int = 0
    tier2_steps: int = 0
    tier3_steps: int = 0
    events: list[EscalationEvent] = field(default_factory=list)

    def record(
        self,
        *,
        run_id: str,
        step_index: int,
        tier: PerceptionTier,
        reason: str,
        element_count: int,
    ) -> None:
        self.total_steps += 1
        if tier == "structure":
            self.tier1_steps += 1
        elif tier == "ocr":
            self.tier2_steps += 1
        else:
            self.tier3_steps += 1
        self.events.append(
            EscalationEvent(
                run_id=run_id,
                step_index=step_index,
                tier=tier,
                reason=reason,
                element_count=element_count,
            )
        )

    @property
    def tier2_rate(self) -> float:
        return (self.tier2_steps / self.total_steps) if self.total_steps > 0 else 0.0

    @property
    def tier3_rate(self) -> float:
        return (self.tier3_steps / self.total_steps) if self.total_steps > 0 else 0.0

    @property
    def nfr6_ok(self) -> bool:
        """Doc 1 NFR-6 / AC-9: Tier-3 remote vision escalation rate must remain < 5%."""
        return self.tier3_rate < NFR6_MAX_TIER3_RATE

    def summary_dict(self) -> dict[str, int | float | bool]:
        return {
            "total_steps": self.total_steps,
            "tier1_steps": self.tier1_steps,
            "tier2_steps": self.tier2_steps,
            "tier3_steps": self.tier3_steps,
            "tier2_rate": round(self.tier2_rate, 4),
            "tier3_rate": round(self.tier3_rate, 4),
            "nfr6_ok": self.nfr6_ok,
        }


class PerceptionEscalator:
    """Enforces Doc 1 Principle 2: DOM/UIA -> Windows.Media.Ocr -> remote vision."""

    def __init__(
        self,
        *,
        ocr: OcrBackend | None = None,
        vision: VisionBackend | None = None,
        counter: EscalationCounter | None = None,
    ) -> None:
        self._ocr = ocr
        self._vision = vision
        self._counter = counter if counter is not None else EscalationCounter()

    @property
    def counter(self) -> EscalationCounter:
        return self._counter

    async def resolve(
        self,
        *,
        structure_elements: Sequence[ElementRecord],
        run_id: str,
        step_index: int,
        screenshot_path: Path | None = None,
        tree_quality: TreeQuality = "rich",
        ambiguity_reason: str | None = None,
        image_offset: tuple[int, int] = (0, 0),
        task_hint: str = "",
    ) -> EscalationResult:
        """Return elements from the lowest sufficient tier; log every escalation hop."""
        if structure_elements and tree_quality != "none" and not ambiguity_reason:
            elems = tuple(structure_elements)
            self._counter.record(
                run_id=run_id,
                step_index=step_index,
                tier="structure",
                reason="structure_sufficient",
                element_count=len(elems),
            )
            return EscalationResult(
                tier="structure",
                elements=elems,
                reason="structure_sufficient",
            )

        base_reason = (
            ambiguity_reason.strip()
            if ambiguity_reason and ambiguity_reason.strip()
            else ("tree_quality_none" if tree_quality == "none" else "structure_empty")
        )
        if screenshot_path is None:
            raise EscalationExhaustedError(
                f"Cannot escalate beyond structure ({base_reason}): no screenshot_path supplied"
            )

        ocr_note = "ocr_not_configured"
        if self._ocr is not None:
            try:
                ocr_res = self._ocr.recognize_image(screenshot_path, offset=image_offset)
                ocr_elems = ocr_result_to_elements(ocr_res)
                if ocr_elems:
                    self._counter.record(
                        run_id=run_id,
                        step_index=step_index,
                        tier="ocr",
                        reason=base_reason,
                        element_count=len(ocr_elems),
                    )
                    return EscalationResult(tier="ocr", elements=ocr_elems, reason=base_reason)
                ocr_note = "ocr_empty"
            except OcrUnavailableError as exc:
                ocr_note = f"ocr_unavailable:{exc}"

        vision_reason = f"{base_reason};{ocr_note}"
        if self._vision is None:
            raise EscalationExhaustedError(
                f"Escalation exhausted at Tier-2 ({vision_reason}): no vision backend wired"
            )

        vision_elems = await self._vision.analyze_image(
            screenshot_path,
            run_id=run_id,
            step_index=step_index,
            reason=vision_reason,
            task_hint=task_hint,
        )
        self._counter.record(
            run_id=run_id,
            step_index=step_index,
            tier="vision",
            reason=vision_reason,
            element_count=len(vision_elems),
        )
        return EscalationResult(tier="vision", elements=vision_elems, reason=vision_reason)