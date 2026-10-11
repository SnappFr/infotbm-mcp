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

:func:`get_shared_client` lives here too, small as it is, rather than in its
own module: every source module that talks HTTP already imports this module
for :class:`TTLCache`, and a per-request ``async with httpx.AsyncClient(...)``
call opens a fresh TLS connection every time, which is what turns the
six-platform SIRI fan-out in ``next_departures`` into six handshakes instead
of one connection reused six times.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

logger = logging.getLogger("infotbm_mcp.cache")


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

    Successful and failed requests have separate TTLs. Idle locks are removed
    immediately, but a lock with any holder or waiter remains registered until
    its final caller leaves, so eviction never splits one key into two flights.
    """

    def __init__(self, max_entries: int = 1024, failure_ttl: float = 5) -> None:
        """Initialise an empty cache with no cached entries or locks."""
        self._entries: dict[str, _Entry] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_users: dict[str, int] = {}
        self._failures: dict[str, _Entry[Exception]] = {}
        self.max_entries = max(1, max_entries)
        self.failure_ttl = max(0, min(failure_ttl, 30))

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
        self._prune()
        entry = self._entries.get(key)
        if entry is not None and entry.expires_at > time.monotonic():
            _metric("cache_hit")
            return entry.value
        _metric("cache_miss")
        # Register synchronously before yielding; queued users must pin the lock.
        lock = self._locks.setdefault(key, asyncio.Lock())
        self._lock_users[key] = self._lock_users.get(key, 0) + 1
        try:
            async with lock:
                # Waiters must reuse the same result, even under eviction pressure.
                entry = self._entries.get(key)
                if entry is not None and entry.expires_at > time.monotonic():
                    return entry.value
                failure = self._failures.get(key)
                if failure is not None and failure.expires_at > time.monotonic():
                    _metric("cache_negative_hit")
                    raise failure.value.with_traceback(None)
                try:
                    value = await fetch()
                except Exception as exc:
                    if self.failure_ttl:
                        self._failures[key] = _Entry(exc, time.monotonic() + self.failure_ttl)
                        self._prune()
                    raise
                self._failures.pop(key, None)
                self._entries[key] = _Entry(value=value, expires_at=time.monotonic() + ttl)
                self._prune()
                return value
        finally:
            self._lock_users[key] -= 1
            if self._lock_users[key] == 0:
                del self._lock_users[key]
                del self._locks[key]
                self._prune()

    def _prune(self) -> None:
        """Remove expired values and bound storage without removing active locks."""
        now = time.monotonic()
        for entries in (self._entries, self._failures):
            for key in tuple(entries):
                if entries[key].expires_at <= now:
                    del entries[key]
        while len(self._entries) + len(self._failures) > self.max_entries:
            candidate = next(
                ((entries, key) for entries in (self._entries, self._failures)
                 for key in entries if key not in self._lock_users), None
            )
            if candidate is None:
                # In-flight results are pinned until their last waiter returns;
                # final cleanup brings storage back within the configured bound.
                break
            entries, key = candidate
            del entries[key]


_metrics: Counter[str] = Counter()
_metrics_hook: Callable[[str, float], None] | None = None
_upstream_limit = 8
_upstream_semaphore: asyncio.Semaphore | None = None
_upstream_loop: asyncio.AbstractEventLoop | None = None


def _metric(name: str, value: float = 1) -> None:
    """Record inexpensive process counters and notify an optional observer."""
    _metrics[name] += value
    if _metrics_hook is not None:
        try:
            _metrics_hook(name, value)
        except Exception:
            logger.debug("Source metrics observer failed")


def cache_metrics() -> dict[str, float]:
    """Read upstream and cache counters without making network requests."""
    return dict(_metrics)


def configure_upstream(
    limit: int = 8, metrics_hook: Callable[[str, float], None] | None = None
) -> None:
    """Configure the process concurrency budget, preserving unchanged state."""
    global _upstream_limit, _upstream_semaphore, _metrics_hook
    limit = max(1, limit)
    if limit != _upstream_limit:
        _upstream_limit = limit
        _upstream_semaphore = None
    if metrics_hook is not None:
        _metrics_hook = metrics_hook


class _CredentialFilter(logging.Filter):
    """Remove credential query parameters from third-party HTTP logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Replace the rendered message before it reaches logging handlers."""
        message = record.getMessage()
        record.msg = re.sub(
            r"(?i)((?:apiKey|AccountKey|key|token)=)[^&\s\"']+", r"\1[redacted]", message
        )
        record.args = ()
        return True


for _logger_name in ("httpx", "httpcore"):
    logging.getLogger(_logger_name).addFilter(_CredentialFilter())


async def upstream_get(client: httpx.AsyncClient, url: str, *, source: str, **kwargs):
    """Run a GET within the process budget and record count and elapsed time."""
    global _upstream_semaphore, _upstream_loop
    loop = asyncio.get_running_loop()
    if _upstream_semaphore is None or _upstream_loop is not loop:
        _upstream_semaphore = asyncio.Semaphore(_upstream_limit)
        _upstream_loop = loop
    async with _upstream_semaphore:
        start = time.monotonic()
        _metric("upstream_requests")
        _metric(f"upstream_requests:{source.split(':')[0]}")
        try:
            response = await client.get(url, **kwargs)
            if response.status_code >= 400:
                _metric("upstream_http_errors")
            return response
        except httpx.HTTPError:
            _metric("upstream_transport_errors")
            raise
        finally:
            _metric("upstream_seconds", time.monotonic() - start)


# Module-level, not per-source: one shared client per process is the whole
# point (each source module used to open and tear down its own). Keyed on
# the running loop rather than created once at import time because
# pytest-asyncio hands each test function a fresh event loop, and FastMCP
# itself only ever has one loop per process, so this degrades to "create
# once" in production while staying correct under the tests.
_shared_client: httpx.AsyncClient | None = None
_shared_client_loop: asyncio.AbstractEventLoop | None = None


async def get_shared_client() -> httpx.AsyncClient:
    """Return the process's shared ``httpx.AsyncClient`` for the running loop.

    The client is created lazily on first use and reused across calls, so
    source modules stop paying for a fresh TLS handshake on every request.
    It keeps httpx's default 5 s timeout, which no request relies on: every
    caller passes ``timeout=settings.http_timeout`` explicitly, since
    :class:`~infotbm_mcp.config.Settings` is built per call, not once at
    import time, and baking a timeout into the client would freeze whatever
    value happened to be current when the client was first created.

    Returns
    -------
    httpx.AsyncClient
        A client bound to the currently running event loop. Calling this
        again from a different loop (a new pytest-asyncio test, or a second
        loop in the same process) transparently retires the old client and
        creates a fresh one, rather than reusing a client whose internal
        connections belong to a loop that may already be gone.
    """
    global _shared_client, _shared_client_loop
    loop = asyncio.get_running_loop()
    if _shared_client is not None and _shared_client_loop is loop:
        return _shared_client

    # Swap in the new client before the first await. Closing the stale one
    # first would yield to the loop with the stale client still published,
    # and a second coroutine arriving then would build its own client too,
    # leaking one of the two. With no await between check and store, the
    # rebind is atomic within the loop and needs no lock.
    stale = _shared_client
    client = httpx.AsyncClient()
    _shared_client, _shared_client_loop = client, loop
    if stale is not None:
        await _close_quietly(stale)
    return client


async def aclose_shared_client() -> None:
    """Close the shared client, if any, and forget it.

    Meant for server shutdown (the FastMCP lifespan calls it), so pooled
    connections are closed rather than left to the garbage collector. A later
    :func:`get_shared_client` call simply creates a new client.
    """
    global _shared_client, _shared_client_loop
    client = _shared_client
    _shared_client, _shared_client_loop = None, None
    if client is not None:
        await _close_quietly(client)


async def _close_quietly(client: httpx.AsyncClient) -> None:
    """Close a client, logging instead of raising on failure.

    Parameters
    ----------
    client : httpx.AsyncClient
        The client to close.
    """
    # A client retired from another loop owns connections and internal locks
    # of that loop, which may already be closed (pytest-asyncio closes each
    # test's loop). Closing across loops can itself raise; that must never
    # stop a fresh client from being handed back, or a shutdown from ending.
    try:
        await client.aclose()
    except Exception:
        # A transport exception may retain a credential-bearing request URL.
        logger.debug("Could not close the shared HTTP client")
