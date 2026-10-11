"""Single-owner GTFS refresh with bounded retries and warm-cache reads."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Callable
from datetime import datetime
from time import monotonic

from sqlalchemy import Engine


class CacheUnavailableError(RuntimeError):
    """The cache has no usable dataset and cannot be refreshed yet."""


class FeedRuntime:
    """Own one engine, one refresh task and the cache's readiness state."""

    def __init__(self, engine: Engine, *, clock=monotonic, ready: bool = False) -> None:
        """Initialize process-local refresh state for an existing engine.

        Parameters
        ----------
        engine : Engine
            Database engine owned by this runtime.
        clock : Callable
            Monotonic clock, injectable for retry tests.
        ready : bool
            Whether a previously validated dataset is already available.
        """
        self.engine = engine
        self.clock = clock
        self.ready = ready
        self.next_check_at: float | None = None
        self.imported_at: datetime | None = None
        self.generation: str | None = None
        self.task: asyncio.Task | None = None
        self.last_error: str | None = None
        self.failures = 0
        self.refresh_attempts = 0
        self.refresh_seconds = 0.0
        self.last_import_seconds: float | None = None
        self.lock = asyncio.Lock()

    async def get(
        self,
        check: Callable,
        *,
        interval: float,
        retry_seconds: float,
        on_complete: Callable | None = None,
    ) -> Engine:
        """Return warm data immediately or await the single cold importer.

        Parameters
        ----------
        check : Callable
            Blocking check returning stats, import timestamp and readiness.
        interval : float
            Freshness interval after a successful check.
        retry_seconds : float
            Initial failed-check backoff, doubled up to fifteen minutes.
        on_complete : Callable, optional
            Callback after refresh or failure for generation invalidation.

        Returns
        -------
        Engine
            Engine with a complete dataset.
        """
        async with self.lock:
            active = self.task is not None and not self.task.done()
            due = self.next_check_at is None or self.clock() >= self.next_check_at
            if not active and due:
                self.task = asyncio.create_task(
                    self._refresh(check, interval, retry_seconds, on_complete)
                )
            task = self.task
            ready = self.ready
        if ready:
            return self.engine
        if task is not None:
            await asyncio.shield(task)
        if not self.ready:
            raise CacheUnavailableError("GTFS cache unavailable; retry after the refresh backoff")
        return self.engine

    async def _refresh(
        self, check: Callable, interval: float, retry_seconds: float, on_complete: Callable | None
    ) -> None:
        """Check in a worker and always record a safe next-attempt deadline.

        Parameters
        ----------
        check : Callable
            Blocking refresh work.
        interval : float
            Successful check interval.
        retry_seconds : float
            Failure delay before exponential backoff.
        on_complete : Callable or None
            Generation callback invoked on the event loop.
        """
        stats = None
        started = monotonic()
        self.refresh_attempts += 1
        try:
            stats, imported_at, ready = await asyncio.to_thread(check)
            if not ready:
                raise CacheUnavailableError("No complete GTFS dataset is available")
            self.imported_at = imported_at
            self.ready = True
            self.last_error = None
            self.failures = 0
            if stats is not None:
                self.last_import_seconds = stats.duration_seconds
            self.next_check_at = self.clock() + interval
        except Exception as exc:
            # Exception text can contain an upstream URL or a database password.
            self.last_error = type(exc).__name__
            self.failures += 1
            delay = min(900.0, retry_seconds * 2 ** min(self.failures - 1, 5))
            self.next_check_at = self.clock() + min(900.0, delay * random.uniform(0.9, 1.1))
        finally:
            self.refresh_seconds += monotonic() - started
            if on_complete is not None:
                on_complete(self, stats)

    async def wait(self) -> None:
        """Wait for the owned refresh, including at orderly process shutdown."""
        if self.task is not None:
            await asyncio.shield(self.task)
