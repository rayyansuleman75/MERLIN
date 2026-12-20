"""Per-provider async sliding-window RPM/RPD and token-bucket TPM limiter (POOL-07)."""

from __future__ import annotations

import asyncio
import bisect
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from merlin.pool.models import PoolConfig, ProviderConfig, RateLimitError, RateLimits

ClockFn = Callable[[], float]
SleepFn = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class BucketSnapshot:
    """Point-in-time bucket utilization snapshot for diagnostics and tests."""

    provider_id: str
    active_minute_requests: int
    active_day_requests: int
    available_tpm: float | None


class AsyncProviderBucket:
    """Enforces per-provider RPM, RPD, and TPM caps across concurrent coroutines."""

    def __init__(
        self,
        provider_id: str,
        limits: RateLimits,
        *,
        window_s: float = 60.0,
        day_s: float = 86400.0,
        clock: ClockFn = time.perf_counter,
        sleeper: SleepFn = asyncio.sleep,
    ) -> None:
        self.provider_id = provider_id
        self._limits = limits
        self._window_s = window_s
        self._day_s = day_s
        self._clock = clock
        self._sleeper = sleeper
        self._lock = asyncio.Lock()

        self._minute_slots: list[float] = []
        self._day_slots: list[float] = []
        self._tpm_tokens: float | None = float(limits.tpm) if limits.tpm is not None else None
        self._last_tpm_ts: float = clock()

    def _prune(self, now: float) -> None:
        min_cutoff = now - self._window_s
        while self._minute_slots and self._minute_slots[0] <= min_cutoff:
            self._minute_slots.pop(0)

        day_cutoff = now - self._day_s
        while self._day_slots and self._day_slots[0] <= day_cutoff:
            self._day_slots.pop(0)

        if self._limits.tpm is not None and self._tpm_tokens is not None:
            elapsed = max(0.0, now - self._last_tpm_ts)
            refill = elapsed * (self._limits.tpm / self._window_s)
            self._tpm_tokens = min(float(self._limits.tpm), self._tpm_tokens + refill)
            self._last_tpm_ts = now

    async def acquire(self, *, est_tokens: int = 1, max_wait_s: float | None = None) -> float:
        """Reserve a request/token slot, queuing cleanly outside the lock if needed."""
        if est_tokens < 0:
            raise ValueError("est_tokens must be >= 0")

        async with self._lock:
            now = self._clock()
            self._prune(now)

            if self._limits.rpd is not None and len(self._day_slots) >= self._limits.rpd:
                retry_after = max(0.0, (self._day_slots[0] + self._day_s) - now)
                raise RateLimitError(
                    f"{self.provider_id} reached daily RPD limit ({self._limits.rpd})",
                    retry_after_s=retry_after,
                )

            if self._limits.tpm is not None and est_tokens > self._limits.tpm:
                raise RateLimitError(
                    f"{self.provider_id} request ({est_tokens} tok) exceeds TPM {self._limits.tpm}"
                )

            rpm_ready = now
            if self._limits.rpm is not None and len(self._minute_slots) >= self._limits.rpm:
                rpm_ready = max(now, self._minute_slots[-self._limits.rpm] + self._window_s)

            tpm_ready = now
            if (
                self._limits.tpm is not None
                and self._tpm_tokens is not None
                and est_tokens > self._tpm_tokens
            ):
                deficit = est_tokens - self._tpm_tokens
                rate = self._limits.tpm / self._window_s
                tpm_ready = max(now, now + (deficit / rate))

            scheduled_at = max(now, rpm_ready, tpm_ready)
            wait_s = max(0.0, scheduled_at - now)
            if max_wait_s is not None and wait_s > max_wait_s:
                raise RateLimitError(
                    f"{self.provider_id} bucket wait {wait_s:.2f}s exceeds max_wait_s={max_wait_s}",
                    retry_after_s=wait_s,
                )

            if self._limits.rpm is not None:
                bisect.insort(self._minute_slots, scheduled_at)
            if self._limits.rpd is not None:
                bisect.insort(self._day_slots, scheduled_at)
            if self._tpm_tokens is not None:
                self._tpm_tokens -= float(est_tokens)

        if wait_s > 0.0:
            while True:
                remaining = scheduled_at - self._clock()
                if remaining <= 1e-9:
                    break
                await self._sleeper(remaining)
        return wait_s

    async def snapshot(self) -> BucketSnapshot:
        async with self._lock:
            now = self._clock()
            self._prune(now)
            return BucketSnapshot(
                provider_id=self.provider_id,
                active_minute_requests=len(self._minute_slots),
                active_day_requests=len(self._day_slots),
                available_tpm=self._tpm_tokens,
            )


class BucketRegistry:
    """Holds one AsyncProviderBucket per configured provider."""

    def __init__(
        self,
        providers: tuple[ProviderConfig, ...],
        *,
        window_s: float = 60.0,
        clock: ClockFn = time.perf_counter,
        sleeper: SleepFn = asyncio.sleep,
    ) -> None:
        self._buckets: dict[str, AsyncProviderBucket] = {
            p.id: AsyncProviderBucket(
                p.id, p.limits, window_s=window_s, clock=clock, sleeper=sleeper
            )
            for p in providers
        }

    @classmethod
    def from_config(
        cls,
        config: PoolConfig,
        *,
        window_s: float = 60.0,
        clock: ClockFn = time.perf_counter,
        sleeper: SleepFn = asyncio.sleep,
    ) -> BucketRegistry:
        return cls(config.providers, window_s=window_s, clock=clock, sleeper=sleeper)

    def get(self, provider_id: str) -> AsyncProviderBucket:
        if provider_id not in self._buckets:
            raise KeyError(f"No bucket registered for provider {provider_id!r}")
        return self._buckets[provider_id]