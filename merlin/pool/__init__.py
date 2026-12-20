"""Public model pool contracts and deterministic mock provider."""

from merlin.pool.mock import DeterministicMockProvider, MockStep
from merlin.pool.models import (
    AdapterKind,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ChatUsage,
    MalformedOutputError,
    PoolConfig,
    PoolError,
    ProviderAuthError,
    ProviderConfig,
    ProviderConfigError,
    RateLimitError,
    RateLimits,
    Role,
    Tier,
    TransientProviderError,
)
from merlin.pool.protocol import LLMProvider
from merlin.pool.registry import DEFAULT_PROVIDERS_PATH, load_pool_config

__all__ = [
    "DEFAULT_PROVIDERS_PATH",
    "AdapterKind",
    "ChatMessage",
    "ChatRequest",
    "ChatResponse",
    "ChatUsage",
    "DeterministicMockProvider",
    "LLMProvider",
    "MalformedOutputError",
    "MockStep",
    "PoolConfig",
    "PoolError",
    "ProviderAuthError",
    "ProviderConfig",
    "ProviderConfigError",
    "RateLimitError",
    "RateLimits",
    "Role",
    "Tier",
    "TransientProviderError",
    "load_pool_config",
]