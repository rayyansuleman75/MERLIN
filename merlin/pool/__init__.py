"""Public model pool contracts, adapters, ledger, and discovery helpers."""

from merlin.pool.discovery import DiscoveredModel, discover_models
from merlin.pool.gemini import GeminiAdapter
from merlin.pool.ledger import CallLedger, LedgerEntry, ProviderStats
from merlin.pool.mock import DeterministicMockProvider, MockStep
from merlin.pool.models import (
    AdapterKind,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ChatUsage,
    MalformedOutputError,
    ModelUnavailableError,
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
from merlin.pool.openai_compat import OpenAICompatAdapter
from merlin.pool.protocol import LLMProvider
from merlin.pool.registry import DEFAULT_PROVIDERS_PATH, load_pool_config

__all__ = [
    "DEFAULT_PROVIDERS_PATH",
    "AdapterKind",
    "CallLedger",
    "ChatMessage",
    "ChatRequest",
    "ChatResponse",
    "ChatUsage",
    "DeterministicMockProvider",
    "DiscoveredModel",
    "GeminiAdapter",
    "LLMProvider",
    "LedgerEntry",
    "MalformedOutputError",
    "MockStep",
    "ModelUnavailableError",
    "OpenAICompatAdapter",
    "PoolConfig",
    "PoolError",
    "ProviderAuthError",
    "ProviderConfig",
    "ProviderConfigError",
    "ProviderStats",
    "RateLimitError",
    "RateLimits",
    "Role",
    "Tier",
    "TransientProviderError",
    "discover_models",
    "load_pool_config",
]