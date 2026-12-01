"""Async token-bucket rate limiter and exponential backoff retry helper."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx

from flacify.exceptions import RateLimitError

logger = logging.getLogger(__name__)
T = TypeVar("T")

DEFAULT_RETRYABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    httpx.TransportError,
    httpx.TimeoutException,
    RateLimitError,
    TimeoutError,
    ConnectionError,
    OSError,
)


class AsyncRateLimiter:
    """Token-bucket rate limiter safe for concurrent asyncio tasks."""

    def __init__(self, rate_per_sec: float, capacity: int | None = None) -> None:
        if rate_per_sec <= 0:
            raise ValueError("rate_per_sec must be positive")
        self.rate_per_sec = float(rate_per_sec)
        self.capacity = float(capacity if capacity is not None else max(1, int(rate_per_sec)))
        self._tokens = self.capacity
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        """Wait until at least one token is available, then consume it."""
        while True:
            wait_time = 0.0
            async with self._lock:
                now = time.monotonic()
                elapsed = now - self._last_refill
                self._tokens = min(self.capacity, self._tokens + elapsed * self.rate_per_sec)
                self._last_refill = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                wait_time = (1.0 - self._tokens) / self.rate_per_sec
            await asyncio.sleep(wait_time)


async def retry_with_backoff(
    coro_fn: Callable[[], Awaitable[T]],
    *,
    max_retries: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    jitter: float = 0.2,
    retryable_exceptions: tuple[type[BaseException], ...] = DEFAULT_RETRYABLE_EXCEPTIONS,
    on_retry: Callable[[int, BaseException, float], None] | None = None,
) -> T:
    """Execute an async callable with up to `max_retries` retries and exponential backoff."""
    attempt = 0
    while True:
        try:
            return await coro_fn()
        except retryable_exceptions as exc:
            if attempt >= max_retries:
                raise
            attempt += 1
            if isinstance(exc, RateLimitError) and exc.retry_after is not None:
                delay = min(max_delay, max(0.0, float(exc.retry_after)))
            else:
                exp_delay = base_delay * (2 ** (attempt - 1))
                jitter_amt = random.uniform(0.0, jitter * exp_delay) if jitter > 0 else 0.0
                delay = min(max_delay, exp_delay + jitter_amt)
            logger.warning(
                "Retry %d/%d after error (%s). Waiting %.2fs.",
                attempt,
                max_retries,
                exc,
                delay,
            )
            if on_retry is not None:
                on_retry(attempt, exc, delay)
            await asyncio.sleep(delay)
