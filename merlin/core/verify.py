"""Postcondition schemas and async poll verification engine (VER-01, VER-02, Doc 1 §6.5)."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

DEFAULT_POLL_INTERVAL_S = 0.25
DEFAULT_POLL_TIMEOUT_S = 10.0
_HASH_CHUNK_BYTES = 65536

HashAlgorithm = Literal["sha256", "sha1", "md5"]
ClockFn = Callable[[], float]
SleepFn = Callable[[float], Awaitable[None]]


class _SpecBase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class UrlContainsSpec(_SpecBase):
    kind: Literal["url_contains"] = "url_contains"
    substring: str = Field(min_length=1)


class ValueMatchesSpec(_SpecBase):
    kind: Literal["value_matches"] = "value_matches"
    expected: str
    element_n: int | None = Field(default=None, ge=1)
    exact: bool = True
    case_sensitive: bool = True


class ElementStateSpec(_SpecBase):
    kind: Literal["element_state"] = "element_state"
    element_n: int = Field(ge=1)
    exists: bool = True
    enabled: bool | None = None
    checked: bool | None = None
    expanded: bool | None = None


class FileExistsSpec(_SpecBase):
    kind: Literal["file_exists"] = "file_exists"
    path: str = Field(min_length=1)
    min_size_bytes: int = Field(default=0, ge=0)


class FileHashSpec(_SpecBase):
    kind: Literal["hash"] = "hash"
    path: str = Field(min_length=1)
    expected_hex: str = Field(min_length=1)
    algorithm: HashAlgorithm = "sha256"


class ProcessExitSpec(_SpecBase):
    kind: Literal["process_exit"] = "process_exit"
    expected_code: int = 0


Postcondition = Annotated[
    UrlContainsSpec
    | ValueMatchesSpec
    | ElementStateSpec
    | FileExistsSpec
    | FileHashSpec
    | ProcessExitSpec,
    Field(discriminator="kind"),
]


class ObservedElement(BaseModel):
    """Target-blind snapshot of one observed UI element for postcondition checks."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = True
    checked: bool | None = None
    expanded: bool | None = None
    value: str | None = None
    text: str | None = None


class ObservationContext(BaseModel):
    """State snapshot supplied by adapters to the verifier."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str | None = None
    elements: dict[int, ObservedElement] = Field(default_factory=dict)
    last_value: str | None = None
    process_exit_code: int | None = None


class VerificationResult(BaseModel):
    """Structured outcome returned by evaluate_postcondition and poll_postcondition."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    kind: str
    reason: str
    attempts: int = Field(default=1, ge=1)
    elapsed_ms: float = Field(default=0.0, ge=0.0)


def _compute_file_hash(file_path: Path, algorithm: HashAlgorithm) -> str:
    hasher = hashlib.new(algorithm)
    with file_path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            hasher.update(chunk)
    return hasher.hexdigest()


def evaluate_postcondition(spec: Postcondition, ctx: ObservationContext) -> VerificationResult:
    """Evaluate a single postcondition deterministically against an observation snapshot."""
    if isinstance(spec, UrlContainsSpec):
        if ctx.url is None:
            return VerificationResult(passed=False, kind=spec.kind, reason="url missing")
        ok = spec.substring in ctx.url
        msg = "url matched" if ok else f"url {ctx.url!r} missing {spec.substring!r}"
        return VerificationResult(passed=ok, kind=spec.kind, reason=msg)

    if isinstance(spec, ValueMatchesSpec):
        if spec.element_n is not None:
            elem = ctx.elements.get(spec.element_n)
            if elem is None:
                return VerificationResult(
                    passed=False,
                    kind=spec.kind,
                    reason=f"element [{spec.element_n}] not found",
                )
            actual = elem.value if elem.value is not None else elem.text
        else:
            actual = ctx.last_value
        if actual is None:
            return VerificationResult(passed=False, kind=spec.kind, reason="value missing")
        lhs = actual if spec.case_sensitive else actual.lower()
        rhs = spec.expected if spec.case_sensitive else spec.expected.lower()
        ok = (lhs == rhs) if spec.exact else (rhs in lhs)
        msg = "value matched" if ok else f"value {actual!r} != expected {spec.expected!r}"
        return VerificationResult(passed=ok, kind=spec.kind, reason=msg)

    if isinstance(spec, ElementStateSpec):
        elem = ctx.elements.get(spec.element_n)
        if not spec.exists:
            ok = elem is None
            msg = "element absent" if ok else f"element [{spec.element_n}] still present"
            return VerificationResult(passed=ok, kind=spec.kind, reason=msg)
        if elem is None:
            return VerificationResult(
                passed=False,
                kind=spec.kind,
                reason=f"element [{spec.element_n}] missing",
            )
        mismatches: list[str] = []
        if spec.enabled is not None and elem.enabled != spec.enabled:
            mismatches.append(f"enabled={elem.enabled}")
        if spec.checked is not None and elem.checked != spec.checked:
            mismatches.append(f"checked={elem.checked}")
        if spec.expanded is not None and elem.expanded != spec.expanded:
            mismatches.append(f"expanded={elem.expanded}")
        ok = not mismatches
        msg = "element state matched" if ok else f"mismatch: {', '.join(mismatches)}"
        return VerificationResult(passed=ok, kind=spec.kind, reason=msg)

    if isinstance(spec, FileExistsSpec):
        target = Path(spec.path)
        if not target.is_file():
            return VerificationResult(
                passed=False,
                kind=spec.kind,
                reason=f"file missing: {spec.path}",
            )
        size = target.stat().st_size
        ok = size >= spec.min_size_bytes
        msg = (
            f"file present ({size} bytes)"
            if ok
            else f"file too small ({size} < {spec.min_size_bytes})"
        )
        return VerificationResult(passed=ok, kind=spec.kind, reason=msg)

    if isinstance(spec, FileHashSpec):
        target = Path(spec.path)
        if not target.is_file():
            return VerificationResult(
                passed=False,
                kind=spec.kind,
                reason=f"file missing for hash: {spec.path}",
            )
        actual_hex = _compute_file_hash(target, spec.algorithm)
        ok = actual_hex.lower() == spec.expected_hex.lower()
        msg = (
            f"{spec.algorithm} matched"
            if ok
            else f"{spec.algorithm} mismatch ({actual_hex} != {spec.expected_hex})"
        )
        return VerificationResult(passed=ok, kind=spec.kind, reason=msg)

    # ProcessExitSpec
    if ctx.process_exit_code is None:
        return VerificationResult(passed=False, kind=spec.kind, reason="process still running")
    ok = ctx.process_exit_code == spec.expected_code
    msg = (
        f"exit code {ctx.process_exit_code} matched"
        if ok
        else f"exit code {ctx.process_exit_code} != {spec.expected_code}"
    )
    return VerificationResult(passed=ok, kind=spec.kind, reason=msg)


async def poll_postcondition(
    spec: Postcondition,
    probe: Callable[[], Awaitable[ObservationContext]],
    *,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    clock: ClockFn = time.perf_counter,
    sleeper: SleepFn = asyncio.sleep,
) -> VerificationResult:
    """Poll probe() at poll_interval_s until spec passes or timeout_s elapses (VER-02)."""
    if poll_interval_s <= 0.0:
        raise ValueError("poll_interval_s must be > 0")
    if timeout_s < 0.0:
        raise ValueError("timeout_s must be >= 0")

    start = clock()
    attempts = 0
    last_result = VerificationResult(passed=False, kind=spec.kind, reason="not evaluated")

    while True:
        attempts += 1
        ctx = await probe()
        last_result = evaluate_postcondition(spec, ctx)
        elapsed_s = max(0.0, clock() - start)
        if last_result.passed:
            return VerificationResult(
                passed=True,
                kind=last_result.kind,
                reason=last_result.reason,
                attempts=attempts,
                elapsed_ms=round(elapsed_s * 1000.0, 2),
            )
        remaining = timeout_s - elapsed_s
        if remaining <= 0.0:
            return VerificationResult(
                passed=False,
                kind=last_result.kind,
                reason=f"timeout after {timeout_s:.2f}s: {last_result.reason}",
                attempts=attempts,
                elapsed_ms=round(elapsed_s * 1000.0, 2),
            )
        await sleeper(min(poll_interval_s, remaining))


LadderStage = Literal["retry", "escalate", "replan", "exhausted"]
LadderFinal = Literal["passed", "replan", "exhausted"]


class LadderHop(BaseModel):
    """Single logged hop inside the VER-03 retry -> escalate -> replan ladder."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: LadderStage
    attempt: int = Field(ge=0)
    detail: str
    backoff_s: float = Field(default=0.0, ge=0.0)


class FailureLadderOutcome(BaseModel):
    """Complete auditable result of walking the VER-03 verification failure ladder."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    final_stage: LadderFinal
    hops: tuple[LadderHop, ...]
    last_result: VerificationResult


def requires_unverifiable_confirmation(
    expect: Postcondition | None,
    *,
    irreversible: bool = False,
) -> bool:
    """FR-VER-04: Non-irreversible actions without postconditions require ask_user confirmation."""
    return expect is None and not irreversible


async def run_failure_ladder(
    attempt_fn: Callable[[int], Awaitable[VerificationResult]],
    *,
    max_retries: int = 2,
    backoff_base_s: float = 0.2,
    escalate_fn: Callable[[VerificationResult], Awaitable[VerificationResult | None]]
    | None = None,
    replan_fn: Callable[[VerificationResult, tuple[LadderHop, ...]], Awaitable[bool]]
    | None = None,
    sleeper: SleepFn = asyncio.sleep,
) -> FailureLadderOutcome:
    """Walk retry (<=2 w/ backoff) -> perception escalation -> replan, logging every hop."""
    if max_retries < 0 or max_retries > 2:
        raise ValueError("max_retries must be in [0, 2] per FR-VER-03")
    if backoff_base_s < 0.0:
        raise ValueError("backoff_base_s must be >= 0")

    hops: list[LadderHop] = []
    last_res = await attempt_fn(0)
    if last_res.passed:
        return FailureLadderOutcome(
            passed=True,
            final_stage="passed",
            hops=tuple(hops),
            last_result=last_res,
        )

    for retry_idx in range(1, max_retries + 1):
        delay = backoff_base_s * (2 ** (retry_idx - 1))
        hops.append(
            LadderHop(
                stage="retry",
                attempt=retry_idx,
                detail=last_res.reason,
                backoff_s=round(delay, 4),
            )
        )
        if delay > 0.0:
            await sleeper(delay)
        last_res = await attempt_fn(retry_idx)
        if last_res.passed:
            return FailureLadderOutcome(
                passed=True,
                final_stage="passed",
                hops=tuple(hops),
                last_result=last_res,
            )

    if escalate_fn is not None:
        hops.append(
            LadderHop(
                stage="escalate",
                attempt=max_retries + 1,
                detail=f"Escalating perception after retries failed: {last_res.reason}",
            )
        )
        esc_res = await escalate_fn(last_res)
        if esc_res is not None:
            last_res = esc_res
            if last_res.passed:
                return FailureLadderOutcome(
                    passed=True,
                    final_stage="passed",
                    hops=tuple(hops),
                    last_result=last_res,
                )

    if replan_fn is not None:
        hops.append(
            LadderHop(
                stage="replan",
                attempt=max_retries + 2,
                detail=f"Triggering replan after escalation failed: {last_res.reason}",
            )
        )
        replanned = await replan_fn(last_res, tuple(hops))
        if replanned:
            return FailureLadderOutcome(
                passed=False,
                final_stage="replan",
                hops=tuple(hops),
                last_result=last_res,
            )

    hops.append(
        LadderHop(
            stage="exhausted",
            attempt=max_retries + 3,
            detail=f"Verification ladder exhausted: {last_res.reason}",
        )
    )
    return FailureLadderOutcome(
        passed=False,
        final_stage="exhausted",
        hops=tuple(hops),
        last_result=last_res,
    )