"""Role-based tier router, token-bucket enforcement, and failure cascade (POOL-05..07)."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from merlin.pool.bucket import BucketRegistry, ClockFn
from merlin.pool.gemini import GeminiAdapter
from merlin.pool.ledger import CallLedger
from merlin.pool.mock import DeterministicMockProvider
from merlin.pool.models import (
    AllProvidersFailedError,
    ChatRequest,
    ChatResponse,
    MalformedOutputError,
    ModelUnavailableError,
    PoolConfig,
    PoolError,
    ProviderAuthError,
    ProviderConfig,
    RateLimitError,
    TransientProviderError,
)
from merlin.pool.openai_compat import OpenAICompatAdapter
from merlin.pool.protocol import LLMProvider

QualityValidator = Callable[[ChatResponse], bool]


@dataclass(frozen=True)
class CascadeHop:
    """Single failed attempt recorded during tier cascade."""

    provider: str
    model: str
    error_type: str
    message: str


@dataclass(frozen=True)
class RouteTrace:
    """Final response together with any cascade hops taken."""

    response: ChatResponse
    hops: tuple[CascadeHop, ...]


def build_default_adapter(config: ProviderConfig) -> LLMProvider:
    """Instantiate a concrete adapter purely from ProviderConfig data."""
    if config.adapter == "openai_compat":
        return OpenAICompatAdapter(config)
    if config.adapter == "gemini":
        return GeminiAdapter(config)
    if config.adapter == "mock":
        return DeterministicMockProvider((), provider_id=config.id, model=config.model)
    raise ValueError(f"Unsupported adapter kind: {config.adapter!r}")


_EST_TOKENS_PER_IMAGE = 258


def estimate_request_tokens(request: ChatRequest) -> int:
    """Conservative token estimate (~4 chars/token + inline image tiles) for TPM budgeting."""
    char_count = sum(len(msg.content) for msg in request.messages)
    image_count = sum(len(msg.images) for msg in request.messages)
    return max(1, (char_count + 3) // 4 + image_count * _EST_TOKENS_PER_IMAGE)


class ModelRouter:
    """Single chat() entry point routing by role, buckets, health, and tier cascade."""

    def __init__(
        self,
        config: PoolConfig,
        ledger: CallLedger,
        *,
        adapters: Mapping[str, LLMProvider] | None = None,
        buckets: BucketRegistry | None = None,
        clock: ClockFn = time.perf_counter,
        max_bucket_wait_s: float | None = 5.0,
        rate_limit_cooldown_s: float = 60.0,
        transient_cooldown_s: float = 15.0,
        unavailable_ttl_s: float = 86400.0,
    ) -> None:
        self._config = config
        self._ledger = ledger
        self._clock = clock
        self._max_bucket_wait_s = max_bucket_wait_s
        self._rate_limit_cooldown_s = rate_limit_cooldown_s
        self._transient_cooldown_s = transient_cooldown_s
        self._unavailable_ttl_s = unavailable_ttl_s

        self._adapters: dict[str, LLMProvider] = dict(adapters) if adapters is not None else {
            p.id: build_default_adapter(p) for p in config.providers if p.enabled
        }
        self._buckets = buckets or BucketRegistry.from_config(config, clock=clock)
        self._cooldown_until: dict[str, float] = {}

    @property
    def ledger(self) -> CallLedger:
        return self._ledger

    def _is_healthy(self, provider_id: str) -> bool:
        until = self._cooldown_until.get(provider_id)
        if until is None:
            return True
        if self._clock() >= until:
            del self._cooldown_until[provider_id]
            return True
        return False

    def _mark_cooldown(self, provider_id: str, exc: PoolError) -> None:
        now = self._clock()
        if isinstance(exc, RateLimitError):
            wait = (
                exc.retry_after_s
                if exc.retry_after_s is not None and exc.retry_after_s > 0.0
                else self._rate_limit_cooldown_s
            )
            self._cooldown_until[provider_id] = now + wait
        elif isinstance(exc, (ModelUnavailableError, ProviderAuthError)):
            self._cooldown_until[provider_id] = now + self._unavailable_ttl_s
        elif isinstance(exc, TransientProviderError):
            self._cooldown_until[provider_id] = now + self._transient_cooldown_s

    async def chat_with_trace(
        self,
        request: ChatRequest,
        *,
        quality_check: QualityValidator | None = None,
    ) -> RouteTrace:
        if request.role not in self._config.role_to_tier:
            raise KeyError(f"Role {request.role!r} missing from role_to_tier")
        tier = self._config.role_to_tier[request.role]
        candidates = self._config.enabled_for_tier(tier)
        if not candidates:
            raise AllProvidersFailedError(tier, (("<none>", "No enabled providers in tier"),))

        needs_vision = any(msg.images for msg in request.messages)
        est_tokens = estimate_request_tokens(request)
        hops: list[CascadeHop] = []

        for cfg in candidates:
            if needs_vision and not cfg.supports_vision:
                hops.append(
                    CascadeHop(
                        cfg.id,
                        cfg.model,
                        "NoVisionSupport",
                        "Provider does not accept image attachments",
                    )
                )
                continue
            if not self._is_healthy(cfg.id):
                hops.append(
                    CascadeHop(
                        cfg.id,
                        cfg.model,
                        "CooldownActive",
                        "Skipped due to active cooldown",
                    )
                )
                continue

            adapter = self._adapters.get(cfg.id)
            if adapter is None:
                hops.append(
                    CascadeHop(cfg.id, cfg.model, "MissingAdapter", "No adapter registered")
                )
                continue

            t0 = time.perf_counter()
            try:
                await self._buckets.get(cfg.id).acquire(
                    est_tokens=est_tokens,
                    max_wait_s=self._max_bucket_wait_s,
                )
                response = await adapter.chat(request)
                if not response.content.strip():
                    raise MalformedOutputError(f"{cfg.id} returned empty response content")
                if quality_check is not None and not quality_check(response):
                    raise MalformedOutputError(f"{cfg.id} failed caller quality check")
            except PoolError as exc:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self._ledger.record_error(
                    request_id=request.request_id,
                    provider=cfg.id,
                    model=cfg.model,
                    role=request.role,
                    latency_ms=elapsed_ms,
                    error_type=type(exc).__name__,
                )
                self._mark_cooldown(cfg.id, exc)
                hops.append(CascadeHop(cfg.id, cfg.model, type(exc).__name__, str(exc)))
                continue

            self._ledger.record_success(response, role=request.role)
            return RouteTrace(response=response, hops=tuple(hops))

        attempts = tuple((h.provider, f"{h.error_type}: {h.message}") for h in hops)
        raise AllProvidersFailedError(tier, attempts)

    async def chat(
        self,
        request: ChatRequest,
        *,
        quality_check: QualityValidator | None = None,
    ) -> ChatResponse:
        """Route a chat request to the configured tier, cascading across failures."""
        trace = await self.chat_with_trace(request, quality_check=quality_check)
        return trace.response