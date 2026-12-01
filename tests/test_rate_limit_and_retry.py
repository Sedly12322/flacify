"""Tests for AsyncRateLimiter and retry_with_backoff."""

import time

import httpx
import pytest

from flacify.core.rate_limit import AsyncRateLimiter, retry_with_backoff
from flacify.exceptions import RateLimitError


async def test_rate_limiter_paces_bursts():
    limiter = AsyncRateLimiter(rate_per_sec=20.0, capacity=2)
    t0 = time.monotonic()
    await limiter.acquire()
    await limiter.acquire()
    await limiter.acquire()  # Needs ~0.05s refill
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.04


async def test_retry_with_backoff_succeeds_on_third_retry():
    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise httpx.ConnectTimeout("network hiccup")
        return "ok"

    res = await retry_with_backoff(flaky, max_retries=3, base_delay=0.01, jitter=0.0)
    assert res == "ok"
    assert calls == 3


async def test_retry_with_backoff_exhausts_and_raises():
    calls = 0

    async def always_fail() -> None:
        nonlocal calls
        calls += 1
        raise RateLimitError("429", retry_after=0.01)

    with pytest.raises(RateLimitError):
        await retry_with_backoff(always_fail, max_retries=3, base_delay=0.01, jitter=0.0)
    assert calls == 4  # initial + 3 retries
