"""Deterministic scripted mock provider for L1-L3 tests and CI (Doc 5 §3.3)."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from merlin.pool.models import ChatRequest, ChatResponse, ChatUsage, PoolError


@dataclass(frozen=True)
class MockStep:
    """Scripted response or failure returned by DeterministicMockProvider."""

    content: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    stop_reason: str = "stop"
    error: PoolError | None = None


class DeterministicMockProvider:
    """Replays scripted chat responses/errors byte-identically without network I/O."""

    def __init__(
        self,
        steps: Sequence[MockStep],
        *,
        provider_id: str = "mock",
        model: str = "mock-v1",
    ) -> None:
        self._provider_id = provider_id
        self._model = model
        self._queue: deque[MockStep] = deque(steps)
        self.recorded_requests: list[ChatRequest] = []

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def model(self) -> str:
        return self._model

    async def chat(self, request: ChatRequest) -> ChatResponse:
        self.recorded_requests.append(request)
        if not self._queue:
            raise AssertionError(
                f"DeterministicMockProvider {self._provider_id!r} exhausted scripted steps"
            )
        step = self._queue.popleft()
        if step.error is not None:
            raise step.error
        usage = ChatUsage(
            prompt_tokens=step.prompt_tokens,
            completion_tokens=step.completion_tokens,
            total_tokens=step.prompt_tokens + step.completion_tokens,
        )
        return ChatResponse(
            provider=self._provider_id,
            model=self._model,
            content=step.content,
            usage=usage,
            latency_ms=step.latency_ms,
            request_id=request.request_id,
            cost_usd=0.0,
            stop_reason=step.stop_reason,
        )