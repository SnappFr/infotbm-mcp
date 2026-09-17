"""Minimal in-memory TTL cache for upstream real-time responses.

The real-time sources (SIRI-Lite, GTFS-RT) are polled far more often by an
MCP client than the upstream feeds actually change: GTFS-RT vehicle
positions refresh every 15 seconds, alerts every 30. Without a cache, two
tool calls a second apart would both hit Mecatran; with a plain
``dict[str, (value, expiry)]`` cache, two *concurrent* calls landing while
the entry is stale would both trigger the same HTTP request, doubling load
for no benefit. :class:`TTLCache` fixes the second problem by coalescing
concurrent misses for the same key behind a per-key lock, so only one
request is ever in flight per key at a time.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass
class _Entry[T]:
    """A single cached value together with its expiry time.

    Attributes
    ----------
    value : T
        The cached payload.
    expires_at : float
        :func:`time.monotonic` timestamp after which the entry is stale.
    """

    value: T
    expires_at: float


class TTLCache:
    """Async-safe, in-memory cache where each entry carries its own TTL.

    The cache has no eviction policy beyond expiry: entries are only
    replaced, never proactively removed, since the sources in this package
    use a small, fixed set of keys (one per upstream feed or stop). This is
    intentional; a general-purpose cache with size limits or LRU eviction
    would be speculative generality this codebase does not need.
    """

    def __init__(self) -> None:
        """Initialise an empty cache with no cached entries or locks."""
        self._entries: dict[str, _Entry] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()

    async def get_or_set[T](
        self,
        key: str,
        ttl: float,
        fetch: Callable[[], Awaitable[T]],
    ) -> T:
        """Return the cached value for ``key``, refreshing it if stale.

        Parameters
        ----------
        key : str
            Cache key identifying the value, for example the feed name or a
            stop identifier.
        ttl : float
            Number of seconds the freshly fetched value stays valid.
        fetch : Callable[[], Awaitable[T]]
            Coroutine factory producing a fresh value on a cache miss. It is
            only called while holding this key's lock, so concurrent callers
            that miss at the same time still only trigger one call.

        Returns
        -------
        T
            The cached or freshly fetched value.

        Notes
        -----
        A fast, unlocked check runs first so a cache hit, the common case,
        never pays for lock acquisition. On a miss, the per-key lock is
        acquired and the cache is checked again: another coroutine may have
        already refreshed the entry while this one was waiting for the lock,
        in which case that fresher value is reused instead of fetching twice.
        """
        entry = self._entries.get(key)
        if entry is not None and entry.expires_at > time.monotonic():
            return entry.value

        lock = await self._lock_for(key)
        async with lock:
            # Re-check: whoever held the lock before us may have already
            # populated a fresh entry, making our own fetch unnecessary.
            entry = self._entries.get(key)
            if entry is not None and entry.expires_at > time.monotonic():
                return entry.value

            value = await fetch()
            self._entries[key] = _Entry(value=value, expires_at=time.monotonic() + ttl)
            return value

    async def _lock_for(self, key: str) -> asyncio.Lock:
        """Return the per-key lock used to coalesce concurrent fetches.

        Parameters
        ----------
        key : str
            Cache key the lock guards.

        Returns
        -------
        asyncio.Lock
            A lock private to this key, created on first use and reused for
            the lifetime of the cache.
        """
        async with self._locks_guard:
            lock = self._locks.setdefault(key, asyncio.Lock())
        return lock
