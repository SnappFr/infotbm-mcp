"""Tests for the async TTL cache shared by every real-time source.

Timing is never left to a real ``time.sleep``: ``time.monotonic`` is
monkeypatched to a controllable fake clock, so expiry tests are exact and
instantaneous instead of flaky and slow.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from infotbm_mcp import cache as cache_module
from infotbm_mcp.cache import (
    TTLCache,
    aclose_shared_client,
    cache_metrics,
    configure_upstream,
    get_shared_client,
    upstream_get,
)


async def test_failures_are_coalesced_and_retried_after_backoff(clock) -> None:
    """An outage is retried once after a bounded negative-cache window."""
    cache = TTLCache(failure_ttl=5)
    calls = 0

    async def fetch() -> str:
        """Simulate a failed upstream request."""
        nonlocal calls
        calls += 1
        raise ValueError("unavailable")

    for _ in range(3):
        with pytest.raises(ValueError):
            await cache.get_or_set("broken", 100, fetch)
    assert calls == 1
    clock.value = 6
    with pytest.raises(ValueError):
        await cache.get_or_set("broken", 100, fetch)
    assert calls == 2


async def test_storage_and_idle_locks_are_bounded(clock) -> None:
    """Many stop identifiers cannot leave unlimited values or idle locks."""
    cache = TTLCache(max_entries=3)

    async def fetch() -> str:
        """Return a small successful payload."""
        return "value"

    for number in range(20):
        await cache.get_or_set(str(number), 10, fetch)
    assert len(cache._entries) <= 3
    assert len(cache._locks) == 0


async def test_eviction_pressure_preserves_an_inflight_keys_waiters() -> None:
    """A small cache must never replace a lock with active holders or waiters."""
    cache = TTLCache(max_entries=1)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fetch() -> str:
        """Hold one fetch until competing keys have exercised eviction."""
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "pinned"

    async def other() -> str:
        """Complete an unrelated cache key without waiting for the pinned key."""
        return "other"

    tasks = [asyncio.create_task(cache.get_or_set("pinned", 60, fetch)) for _ in range(8)]
    await started.wait()
    for number in range(4):
        await cache.get_or_set(str(number), 60, other)
    release.set()
    assert await asyncio.gather(*tasks) == ["pinned"] * 8
    assert calls == 1
    assert len(cache._entries) <= 1
    assert not cache._locks


async def test_cancelled_waiter_does_not_leak_a_lock_or_cancel_the_holder() -> None:
    """Cancelled tool calls release their reference while preserving other callers."""
    cache = TTLCache()
    release = asyncio.Event()

    async def fetch() -> int:
        """Pause one upstream operation while another caller is cancelled."""
        await release.wait()
        return 1

    holder = asyncio.create_task(cache.get_or_set("key", 10, fetch))
    waiter = asyncio.create_task(cache.get_or_set("key", 10, fetch))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    assert await holder == 1
    assert not cache._locks


async def test_concurrent_failures_coalesce_and_success_resets_backoff(clock) -> None:
    """Many failed requests produce one attempt, followed by a successful retry."""
    cache = TTLCache(failure_ttl=5)
    calls = 0

    async def fetch() -> int:
        """Fail once and then recover after the negative entry expires."""
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        if calls == 1:
            raise ValueError("outage")
        return 42

    results = await asyncio.gather(
        *(cache.get_or_set("key", 10, fetch) for _ in range(8)), return_exceptions=True
    )
    assert all(isinstance(result, ValueError) for result in results)
    assert calls == 1
    clock.value = 6
    assert await cache.get_or_set("key", 10, fetch) == 42
    assert not cache._failures
    assert calls == 2


async def test_upstream_budget_limits_different_sources_and_preserves_same_configuration() -> None:
    """The process-wide budget applies even when upstream request keys differ."""
    configure_upstream(2)
    active = 0
    peak = 0
    before = cache_metrics().get("upstream_requests", 0)

    class Client:
        """A yielding local client that measures simultaneous network operations."""

        async def get(self, url: str) -> httpx.Response:
            """Track request concurrency without performing a real network request."""
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            configure_upstream(2)
            await asyncio.sleep(0)
            active -= 1
            return httpx.Response(200)

    try:
        await asyncio.gather(
            *(upstream_get(Client(), "http://mock", source=str(n)) for n in range(10))
        )
    finally:
        configure_upstream(8)
    assert peak == 2
    assert cache_metrics()["upstream_requests"] - before == 10


class _FakeClock:
    """A controllable stand-in for ``time.monotonic``."""

    def __init__(self, start: float = 0.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value


@pytest.fixture
def clock(monkeypatch) -> _FakeClock:
    """Replace infotbm_mcp.cache's time.monotonic with a controllable fake."""
    fake = _FakeClock()
    monkeypatch.setattr("infotbm_mcp.cache.time.monotonic", fake)
    return fake


class TestExpiry:
    """A cache entry must be reused within its TTL and refreshed past it."""

    async def test_returns_the_cached_value_before_ttl_expires(self, clock) -> None:
        """A second call inside the TTL window must not invoke fetch again."""
        cache = TTLCache()
        calls = 0

        async def fetch() -> int:
            nonlocal calls
            calls += 1
            return calls

        assert await cache.get_or_set("k", 10.0, fetch) == 1
        clock.value = 5.0
        assert await cache.get_or_set("k", 10.0, fetch) == 1
        assert calls == 1

    async def test_refetches_once_the_ttl_has_elapsed(self, clock) -> None:
        """Past the TTL, the next call must trigger exactly one fresh fetch."""
        cache = TTLCache()
        calls = 0

        async def fetch() -> int:
            nonlocal calls
            calls += 1
            return calls

        assert await cache.get_or_set("k", 10.0, fetch) == 1
        clock.value = 10.0001
        assert await cache.get_or_set("k", 10.0, fetch) == 2
        assert calls == 2

    async def test_different_keys_expire_independently(self, clock) -> None:
        """One key's expiry must not affect another key's cached value."""
        cache = TTLCache()

        async def fetch_a() -> str:
            return "a"

        async def fetch_b() -> str:
            return "b"

        await cache.get_or_set("a", 5.0, fetch_a)
        await cache.get_or_set("b", 100.0, fetch_b)
        clock.value = 6.0

        calls = 0

        async def fetch_a_again() -> str:
            nonlocal calls
            calls += 1
            return "a2"

        assert await cache.get_or_set("a", 5.0, fetch_a_again) == "a2"
        assert calls == 1
        # "b" is still well within its own TTL and must not have been touched.
        assert await cache.get_or_set("b", 100.0, fetch_b) == "b"


class TestConcurrentMisses:
    """Two callers racing on a cold key must not double the upstream load."""

    async def test_concurrent_cold_misses_coalesce_into_a_single_fetch(self) -> None:
        """Ten concurrent callers on the same cold key trigger exactly one fetch."""
        cache = TTLCache()
        call_count = 0

        async def fetch() -> str:
            nonlocal call_count
            call_count += 1
            # A real upstream call takes time; without the per-key lock, every
            # concurrent caller would race in here during that window.
            await asyncio.sleep(0.02)
            return "value"

        results = await asyncio.gather(*(cache.get_or_set("k", 5.0, fetch) for _ in range(10)))

        assert call_count == 1
        assert results == ["value"] * 10

    async def test_a_second_key_does_not_wait_on_the_first_ones_lock(self) -> None:
        """Locks are per key: a slow fetch for one key must not block another key."""
        cache = TTLCache()
        order: list[str] = []

        async def slow_fetch() -> str:
            await asyncio.sleep(0.05)
            order.append("slow-done")
            return "slow"

        async def fast_fetch() -> str:
            order.append("fast-done")
            return "fast"

        slow_task = asyncio.create_task(cache.get_or_set("slow-key", 5.0, slow_fetch))
        await asyncio.sleep(0)  # let the slow task actually start and acquire its lock
        fast_result = await cache.get_or_set("fast-key", 5.0, fast_fetch)

        assert fast_result == "fast"
        assert order[0] == "fast-done"
        await slow_task


class TestSharedClient:
    """get_shared_client must reuse one client per running event loop.

    A per-request ``async with httpx.AsyncClient(...)`` was doing a fresh TLS
    handshake on every call; the fix only pays off if the client really is
    reused within a loop and safely replaced across loops (pytest-asyncio
    hands every test function its own loop, the same shape FastMCP itself
    does not hit since it only ever has one).
    """

    @pytest.fixture(autouse=True)
    def _reset_shared_client(self):
        """Start each test with no shared client, regardless of test order."""
        cache_module._shared_client = None
        cache_module._shared_client_loop = None
        yield
        cache_module._shared_client = None
        cache_module._shared_client_loop = None

    async def test_two_calls_on_the_same_loop_return_the_same_client(self) -> None:
        """Two calls inside one coroutine, hence one running loop, must share a client."""
        first = await get_shared_client()
        second = await get_shared_client()

        assert first is second
        assert isinstance(first, httpx.AsyncClient)

    def test_a_call_on_a_new_loop_returns_a_new_client(self) -> None:
        """A call from a different event loop must not reuse the old loop's client."""

        async def fetch_then_close() -> httpx.AsyncClient:
            client = await get_shared_client()
            await aclose_shared_client()
            return client

        first = asyncio.run(get_shared_client())
        second = asyncio.run(fetch_then_close())

        assert first is not second
        assert isinstance(second, httpx.AsyncClient)
        # The first client was retired by the rebind, the second by the close.
        assert first.is_closed
        assert second.is_closed

    async def test_concurrent_rebinds_share_one_new_client(self) -> None:
        """Two coroutines replacing a stale client must not each build one."""

        class _SlowToClose:
            closes = 0

            async def aclose(self) -> None:
                type(self).closes += 1
                await asyncio.sleep(0)

        cache_module._shared_client = _SlowToClose()
        cache_module._shared_client_loop = object()

        first, second = await asyncio.gather(get_shared_client(), get_shared_client())
        await aclose_shared_client()

        assert first is second
        assert _SlowToClose.closes == 1

    async def test_aclose_forgets_the_client(self) -> None:
        """After a shutdown close, the next call gets a fresh, usable client."""
        first = await get_shared_client()
        await aclose_shared_client()
        second = await get_shared_client()
        await aclose_shared_client()

        assert first.is_closed
        assert first is not second
