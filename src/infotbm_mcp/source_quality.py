"""Additive source observations and list-compatible quality metadata."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Literal

SourceStatus = Literal["ok", "empty", "unavailable", "stale"]


@dataclass(frozen=True)
class SourceQuality:
    """Keep upstream observation time separate from local retrieval time."""

    source: str
    status: SourceStatus
    observed_at: datetime | None = None
    retrieved_at: datetime | None = None
    age_seconds: float | None = None
    stale_after_seconds: float = 120
    detail: str | None = None

    def current(self, now: datetime | None = None) -> SourceQuality:
        """Recompute observation age without treating cache hits as retrievals."""
        now = now or datetime.now(UTC)
        age = max(0, (now - self.observed_at).total_seconds()) if self.observed_at else None
        status = self.status
        if status != "unavailable" and age is not None and age > self.stale_after_seconds:
            status = "stale"
        return replace(self, status=status, age_seconds=age)

    def as_dict(self) -> dict:
        """Return JSON-safe fields for structured MCP results and readiness."""
        result = asdict(self.current())
        for field in ("observed_at", "retrieved_at"):
            result[field] = result[field].isoformat() if result[field] else None
        return result


class QualityList[T](list[T]):
    """Preserve legacy list operations while attaching explicit source quality."""

    def __init__(self, values=(), *, quality: SourceQuality) -> None:
        """Initialise list contents and their upstream observation."""
        super().__init__(values)
        self.quality = quality.current()


class QualityDict(dict):
    """Keep a cached JSON payload paired with its original source observation."""

    def __init__(self, values=(), *, quality: SourceQuality) -> None:
        """Initialise dictionary contents and immutable retrieval metadata."""
        super().__init__(values)
        self.quality = quality


_statuses: dict[str, SourceQuality] = {}


def record_source(
    source: str,
    *,
    observed_at: datetime | None = None,
    retrieved_at: datetime | None = None,
    empty: bool = False,
    unavailable: bool = False,
    detail: str | None = None,
    stale_after_seconds: float = 120,
) -> SourceQuality:
    """Publish a source observation; callers invoke this only on actual retrieval."""
    quality = SourceQuality(
        source=source,
        status="unavailable" if unavailable else "empty" if empty else "ok",
        observed_at=observed_at,
        retrieved_at=retrieved_at or datetime.now(UTC),
        stale_after_seconds=stale_after_seconds,
        detail=detail,
    ).current()
    publish_source(quality)
    return quality


def publish_source(quality: SourceQuality) -> None:
    """Publish cached observation metadata without inventing a new retrieval time."""
    _statuses.pop(quality.source, None)
    _statuses[quality.source] = quality
    # Stop-level SIRI identifiers are user controlled, so the registry is bounded.
    while len(_statuses) > 2048:
        del _statuses[next(iter(_statuses))]


def source_status(source: str) -> SourceQuality | None:
    """Return the latest source state with freshness evaluated at read time."""
    quality = _statuses.get(source)
    return quality.current() if quality else None


def all_source_statuses() -> list[SourceQuality]:
    """Inspect source states locally without probing any upstream service."""
    return [quality.current() for quality in _statuses.values()]


def parse_observation(value: object) -> datetime | None:
    """Parse an optional upstream ISO timestamp without logging raw payloads."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
