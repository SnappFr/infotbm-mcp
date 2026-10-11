"""Readable MCP output with structured data and explicit source quality."""

from __future__ import annotations

from datetime import UTC, datetime

from fastmcp.tools import ToolResult
from pydantic import TypeAdapter

from .source_quality import SourceQuality, source_status


def result(
    text: str,
    data=None,
    *,
    sources=(),
    fallback_reason: str | None = None,
    status: str | None = None,
) -> ToolResult:
    """Keep conversational text and machine-readable data in the same result.

    Parameters
    ----------
    text : str
        Human-readable tool response.
    data : Any, optional
        Normalized transport models or primitive data.
    sources : Sequence
        Source identifiers or observations used for this answer.
    fallback_reason : str, optional
        Why predictions were replaced with scheduled data.
    status : str, optional
        Explicit overall status; otherwise derived from data and sources.

    Returns
    -------
    ToolResult
        Plain text plus structured payload with separate source timestamps.
    """
    qualities = []
    for source in sources:
        quality = source_status(source) if isinstance(source, str) else source
        if isinstance(quality, SourceQuality):
            qualities.append(quality.current())
    warnings = [quality for quality in qualities if quality.status in {"unavailable", "stale"}]
    if status is None:
        if warnings:
            status = (
                "unavailable"
                if not data and all(quality.status == "unavailable" for quality in qualities)
                else "stale"
                if all(q.status == "stale" for q in warnings)
                else "partial"
            )
        else:
            status = "empty" if data is not None and not data else "ok"
    for quality in warnings:
        age = f", observation {quality.age_seconds:.0f}s old" if quality.age_seconds else ""
        text += f"\nSource {quality.source}: {quality.status}{age}."
    if fallback_reason:
        text += f"\nFallback: {fallback_reason}."
    payload = {
        "text": text,
        "status": status,
        "data": TypeAdapter(object).dump_python(data, mode="json"),
        "sources": [quality.as_dict() for quality in qualities],
        "generated_at": datetime.now(UTC).isoformat(),
        "fallback_reason": fallback_reason,
    }
    return ToolResult(content=text, structured_content=payload)
