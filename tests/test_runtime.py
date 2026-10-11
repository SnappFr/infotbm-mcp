"""Regression tests for bounded refresh retries and uninterrupted warm reads."""

import asyncio
from threading import Event

import pytest
import sqlalchemy as sa

from infotbm_mcp.runtime import CacheUnavailableError, FeedRuntime


async def test_failed_cold_refresh_is_not_retried_per_caller():
    """A failed first import retains its retry deadline for subsequent calls."""
    attempts = []

    def fail():
        """Simulate a failed import without touching upstream data."""
        attempts.append(1)
        raise RuntimeError("failure")

    state = FeedRuntime(sa.create_engine("sqlite://"), clock=lambda: 100)
    for _ in range(3):
        with pytest.raises(CacheUnavailableError):
            await state.get(fail, interval=3600, retry_seconds=30)
    assert len(attempts) == 1
    assert state.next_check_at > 100


async def test_warm_reader_does_not_wait_for_refresh():
    """The last valid dataset is usable while a refresh runs in a worker."""
    entered, release = Event(), Event()

    def check():
        """Pause refresh until the test has verified the warm read."""
        entered.set()
        assert release.wait(5)
        return None, None, True

    engine = sa.create_engine("sqlite://")
    state = FeedRuntime(engine, clock=lambda: 100, ready=True)
    try:
        assert await state.get(check, interval=3600, retry_seconds=30) is engine
        assert await asyncio.to_thread(entered.wait, 2)
        reading = state.get(check, interval=3600, retry_seconds=30)
        assert await asyncio.wait_for(reading, 0.2) is engine
    finally:
        release.set()
        await state.wait()


async def test_retry_after_deadline_restores_a_cold_cache():
    """A successful retry clears the failure state and makes data available."""
    now = [100.0]
    state = FeedRuntime(sa.create_engine("sqlite://"), clock=lambda: now[0])

    def fail():
        """Produce the initial failure."""
        raise RuntimeError("failure")

    def succeed():
        """Publish a valid dataset on the next attempt."""
        return None, None, True

    with pytest.raises(CacheUnavailableError):
        await state.get(fail, interval=3600, retry_seconds=30)
    now[0] = state.next_check_at + 1
    assert await state.get(succeed, interval=3600, retry_seconds=30) is state.engine
    assert state.ready and state.last_error is None


async def test_cancelled_cold_caller_does_not_cancel_the_import():
    """One disconnected client cannot release refresh ownership prematurely."""
    entered, release = Event(), Event()

    def check():
        """Block the single importer until client cancellation is observed."""
        entered.set()
        assert release.wait(5)
        return None, None, True

    state = FeedRuntime(sa.create_engine("sqlite://"))
    caller = asyncio.create_task(state.get(check, interval=3600, retry_seconds=30))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert state.task is not None and not state.task.done()
    finally:
        release.set()
        await state.wait()
    assert state.ready


async def test_warm_failure_retains_data_and_caps_jittered_backoff(monkeypatch):
    """Even maximum jitter cannot exceed the fifteen-minute retry ceiling."""
    monkeypatch.setattr("infotbm_mcp.runtime.random.uniform", lambda *args: 1.1)
    now = [100.0]
    state = FeedRuntime(sa.create_engine("sqlite://"), clock=lambda: now[0], ready=True)

    def fail():
        """Simulate a source failure containing information that must stay private."""
        raise RuntimeError("apiKey=synthetic-private-value")

    for attempt in range(8):
        assert await state.get(fail, interval=3600, retry_seconds=600) is state.engine
        await state.wait()
        assert state.ready
        assert 0 < state.next_check_at - now[0] <= 900
        assert state.last_error == "RuntimeError"
        assert state.refresh_attempts == attempt + 1
        now[0] = state.next_check_at + 1
