"""Credential-free errors at the boundary between upstreams and tools."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx

from .source_quality import SourceQuality


class SourceError(Exception):
    """Describe an upstream failure without retaining its URL or response body."""

    def __init__(
        self, source: str, category: str = "unavailable", status_code: int | None = None
    ) -> None:
        """Store safe diagnostic fields and build a bounded public message."""
        self.source = source
        self.category = category
        self.status_code = status_code
        detail = f"{source}: {category}"
        if status_code is not None:
            detail += f" (HTTP {status_code})"
        self.quality = SourceQuality(
            source, "unavailable", retrieved_at=datetime.now(UTC), detail=detail
        )
        super().__init__(detail)


def http_failure(exc: httpx.HTTPError) -> tuple[str, int | None]:
    """Classify an HTTP failure using fields that cannot carry credentials."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return ("authentication" if code in (401, 403) else "http_error"), code
    return ("timeout" if isinstance(exc, httpx.TimeoutException) else "transport"), None


class XtraDataError(SourceError):
    """Signal a failed XtraData layer distinctly from a valid empty layer."""
