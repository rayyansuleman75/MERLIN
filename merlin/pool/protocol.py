"""Abstract provider protocol implemented by mock and live adapters."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from merlin.pool.models import ChatRequest, ChatResponse


@runtime_checkable
class LLMProvider(Protocol):
    """Single chat() abstraction across every model provider (Doc 1 FS-15)."""

    @property
    def provider_id(self) -> str: ...

    @property
    def model(self) -> str: ...

    async def chat(self, request: ChatRequest) -> ChatResponse: ...