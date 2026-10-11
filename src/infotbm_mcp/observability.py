"""Bounded, process-local counters without user identifiers or credentials."""

from __future__ import annotations

from functools import wraps
from time import monotonic

_tools: dict[str, dict[str, float | int]] = {}


def measured(function):
    """Measure one registered asynchronous tool using its fixed name.

    Parameters
    ----------
    function : Callable
        Tool implementation to instrument.

    Returns
    -------
    Callable
        Wrapped tool retaining its public signature.
    """

    @wraps(function)
    async def wrapped(*args, **kwargs):
        """Record count, latency and raised failures for the tool invocation."""
        record = _tools.setdefault(function.__name__, {"calls": 0, "failures": 0, "seconds": 0.0})
        started = monotonic()
        record["calls"] += 1
        try:
            from .resolve import AmbiguousStopError
            from .responses import result
            from .runtime import CacheUnavailableError

            try:
                response = await function(*args, **kwargs)
            except AmbiguousStopError as exc:
                candidates = [
                    {"name": group.name, "stop_id": group.primary.id} for group in exc.candidates
                ]
                alternatives = ", ".join(f"{c['name']} ({c['stop_id']})" for c in candidates)
                response = result(
                    f"Several stops match {exc.reference!r}: {alternatives}. "
                    "Choose a stop identifier to continue.",
                    candidates,
                    status="ambiguous",
                )
            except CacheUnavailableError:
                response = result(
                    "GTFS data is temporarily unavailable. Retry after the refresh backoff.",
                    status="unavailable",
                )
            payload = getattr(response, "structured_content", None) or {}
            if payload.get("fallback_reason"):
                record["fallbacks"] = record.get("fallbacks", 0) + 1
            if payload.get("status") in {"unavailable", "partial", "stale"}:
                record["degraded"] = record.get("degraded", 0) + 1
            return result(response) if isinstance(response, str) else response
        except Exception:
            record["failures"] += 1
            raise
        finally:
            record["seconds"] += monotonic() - started

    return wrapped


def tool_metrics() -> dict:
    """Return a snapshot of tool counts and aggregate duration.

    Returns
    -------
    dict
        Counters indexed only by registered tool names.
    """
    return {name: dict(values) for name, values in _tools.items()}
