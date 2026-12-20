"""Public model pool contracts, adapters, buckets, router, ledger, and discovery."""

from merlin.pool.bucket import AsyncProviderBucket, BucketRegistry, BucketSnapshot
from merlin.pool.discovery import DiscoveredModel, discover_models
from merlin.pool.gemini import GeminiAdapter
from merlin.pool.ledger import CallLedger, LedgerEntry, ProviderStats
from merlin.pool.mock import DeterministicMockProvider, MockStep
from merlin.pool.models import (
    AdapterKind,
    AllProvidersFailedError,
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
from merlin.pool.router import (
    CascadeHop,
    ModelRouter,
    RouteTrace,
    build_default_adapter,
    estimate_request_tokens,
)
from merlin.pool.structured import chat_json, chat_structured, extract_json_text

__all__ = [
    "DEFAULT_PROVIDERS_PATH",
    "AdapterKind",
    "AllProvidersFailedError",
    "AsyncProviderBucket",
    "BucketRegistry",
    "BucketSnapshot",
    "CallLedger",
    "CascadeHop",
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
    "ModelRouter",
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
    "RouteTrace",
    "Tier",
    "TransientProviderError",
    "build_default_adapter",
    "chat_json",
    "chat_structured",
    "discover_models",
    "estimate_request_tokens",
    "extract_json_text",
    "load_pool_config",
]