"""Pydantic contracts, config schemas, and typed errors for MERLIN's model pool."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Tier = Literal["small", "large", "vision"]
Role = Literal["decide", "extract", "compact", "long_context", "plan", "replan", "vision"]
MessageRole = Literal["system", "user", "assistant"]
AdapterKind = Literal["mock", "openai_compat", "gemini"]

_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_REQUIRED_ROLES: frozenset[str] = frozenset(
    {"decide", "extract", "compact", "plan", "replan", "vision"}
)


class PoolError(Exception):
    """Base error for model pool operations."""


class ProviderConfigError(PoolError):
    """Raised when providers.yaml is missing, malformed, or invalid."""


class ProviderAuthError(PoolError):
    """Raised when credentials are missing or rejected (401/403)."""


class RateLimitError(PoolError):
    """Raised on HTTP 429 or local token-bucket exhaustion."""

    def __init__(self, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class TransientProviderError(PoolError):
    """Raised on retryable upstream failures (5xx, timeout, network)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ModelUnavailableError(PoolError):
    """Raised on HTTP 404 when a configured model ID is retired or unavailable."""


class MalformedOutputError(PoolError):
    """Raised when structured output fails validation after repair retry."""


class AllProvidersFailedError(PoolError):
    """Raised when every enabled provider in the target tier failed or hit limits."""

    def __init__(self, tier: Tier, attempts: tuple[tuple[str, str], ...]) -> None:
        summary = "; ".join(f"{pid}: {err}" for pid, err in attempts)
        super().__init__(f"All providers in tier {tier!r} failed: {summary}")
        self.tier = tier
        self.attempts = attempts


ImageMimeType = Literal["image/png", "image/jpeg", "image/webp"]


class ImageAttachment(BaseModel):
    """Inline image payload for vision-tier calls (OCRV-02, INV-7)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mime_type: ImageMimeType = "image/png"
    data_base64: str = Field(min_length=1)


class ChatMessage(BaseModel):
    """Single message in a provider-neutral conversation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: MessageRole
    content: str = Field(min_length=1)
    images: tuple[ImageAttachment, ...] = ()


class ChatRequest(BaseModel):
    """Provider-neutral LLM call specification."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    messages: tuple[ChatMessage, ...] = Field(min_length=1)
    role: Role
    request_id: str = Field(min_length=1)
    json_mode: bool = False
    max_tokens: int | None = Field(default=None, gt=0)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)


class ChatUsage(BaseModel):
    """Normalized token counts returned by a provider."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)


class ChatResponse(BaseModel):
    """Provider-neutral LLM result with hard $0.00 cost invariant (NFR-5)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    content: str
    usage: ChatUsage
    latency_ms: float = Field(ge=0.0)
    request_id: str = Field(min_length=1)
    cost_usd: float = Field(default=0.0, ge=0.0, le=0.0)
    stop_reason: str | None = None


class RateLimits(BaseModel):
    """Per-model free-tier ceilings; nullable when vendor hides limits."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rpm: int | None = Field(default=None, gt=0)
    rpd: int | None = Field(default=None, gt=0)
    tpm: int | None = Field(default=None, gt=0)
    tpd: int | None = Field(default=None, gt=0)


class ProviderConfig(BaseModel):
    """Single config-driven model endpoint entry (no literal secrets allowed)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    adapter: AdapterKind
    base_url: str | None = None
    api_key_env: str
    model: str = Field(min_length=1)
    tier: Tier
    roles: tuple[Role, ...] = Field(min_length=1)
    priority: int = Field(ge=1)
    enabled: bool = True
    supports_json_mode: bool = True
    supports_vision: bool = False
    max_output_tokens: int | None = Field(default=None, gt=0)
    timeout_s: float = Field(default=30.0, gt=0.0)
    http_retries: int = Field(default=2, ge=0, le=5)
    limits: RateLimits = Field(default_factory=RateLimits)

    @model_validator(mode="after")
    def validate_env_name_and_url(self) -> ProviderConfig:
        if not _ENV_VAR_RE.match(self.api_key_env):
            raise ValueError(
                f"api_key_env must be an UPPER_SNAKE_CASE env var name, not {self.api_key_env!r}"
            )
        if self.adapter == "openai_compat" and not self.base_url:
            raise ValueError(f"openai_compat provider {self.id!r} requires base_url")
        return self


class PoolConfig(BaseModel):
    """Top-level providers.yaml schema."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    role_to_tier: dict[Role, Tier]
    providers: tuple[ProviderConfig, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unique_ids_and_roles(self) -> PoolConfig:
        seen: set[str] = set()
        for entry in self.providers:
            if entry.id in seen:
                raise ValueError(f"Duplicate provider id: {entry.id!r}")
            seen.add(entry.id)
        missing_roles = _REQUIRED_ROLES - set(self.role_to_tier.keys())
        if missing_roles:
            missing_str = ", ".join(sorted(missing_roles))
            raise ValueError(f"role_to_tier missing required roles: {missing_str}")
        return self

    def enabled_for_tier(self, tier: Tier) -> tuple[ProviderConfig, ...]:
        """Return enabled providers in a tier ordered by ascending priority."""
        matches = [p for p in self.providers if p.enabled and p.tier == tier]
        return tuple(sorted(matches, key=lambda p: (p.priority, p.id)))