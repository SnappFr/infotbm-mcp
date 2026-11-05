"""Shared plumbing for Bordeaux Métropole's XtraData GeoJSON API.

``saeiv`` (Keolis vehicle tracking) and ``bm_opendata`` (VCub bike stations,
park-and-ride occupancy) are both thin GeoJSON layers of the very same
XtraData family, published at :data:`infotbm_mcp.config.SAEIV_BASE` and gated
behind the same optional ``BM_API_TOKEN``. This module holds what every layer
needs in common — the token gate and the request/error-handling plumbing —
so a new layer does not have to reinvent XtraData's undocumented
invalid-key detection. It is private to :mod:`infotbm_mcp.sources` (leading
underscore): nothing outside this package imports it directly.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from ..cache import upstream_get
from ..config import SAEIV_BASE, Settings
from ..errors import XtraDataError, http_failure
from ..source_quality import QualityList, parse_observation, record_source

logger = logging.getLogger("infotbm_mcp.sources._xtradata")


def is_enabled(settings: Settings) -> bool:
    """Report whether any XtraData layer can be queried at all.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.

    Returns
    -------
    bool
        True when a Bordeaux Métropole XtraData token (``BM_API_TOKEN``) is
        configured. Every public function built on this module treats a
        False result as "do nothing", since the token is optional by design.
    """
    return settings.saeiv_token is not None


async def fetch_layer(
    settings: Settings,
    client: httpx.AsyncClient,
    layer: str,
    *,
    filter_: dict[str, Any] | None = None,
    observed_at_field: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch and validate one XtraData GeoJSON layer.

    Centralises the query parameters, the invalid-key detection and the
    error handling shared by every layer, so callers only ever deal with a
    list of feature properties with source quality. Failures raise a sanitized
    typed error, so public adapters can return an unavailable QualityList.

    Parameters
    ----------
    settings : Settings
        Runtime configuration. Callers must have already checked
        :func:`is_enabled`; ``settings.saeiv_token`` is sent as-is.
    client : httpx.AsyncClient
        Shared HTTP client for the batch of calls this function is part of.
    layer : str
        XtraData layer name, for example ``"SV_VEHIC_P"`` or ``"CI_VCUB_P"``.
    filter_ : dict, optional
        XtraData filter object. It is JSON-encoded into the ``filter`` query
        parameter as the API expects — this is a small ad hoc JSON dialect,
        not CQL.
    observed_at_field : str, optional
        Name of a feature property verified to be a feed refresh time (ISO
        8601). The newest parseable value becomes the quality's
        ``observed_at``; missing or unparseable values are ignored. Leave
        unset for layers whose date is a per-record edit date.

    Returns
    -------
    list of dict
        One dict per feature, merging its ``properties`` with ``lat``/``lon``
        keys taken from the geometry when it is a ``Point``. An empty successful
        layer is distinct from an unavailable layer, which raises XtraDataError.
    """
    params: dict[str, Any] = {"key": settings.saeiv_token, "crs": "epsg:4326"}
    if filter_ is not None:
        params["filter"] = json.dumps(filter_, separators=(",", ":"))

    try:
        response = await upstream_get(
            client, f"{SAEIV_BASE}/{layer}", source=f"xtradata:{layer}",
            params=params, timeout=settings.http_timeout
        )
    except httpx.HTTPError as exc:
        error = XtraDataError(f"xtradata:{layer}", *http_failure(exc))
        record_source(error.source, unavailable=True, detail=str(error))
        logger.warning("%s", error)
        raise error from None

    try:
        data = response.json()
    except ValueError:
        logger.warning(
            "XtraData request to %s returned a non-JSON body (HTTP %d)",
            layer,
            response.status_code,
        )
        error = XtraDataError(f"xtradata:{layer}", "invalid_json", response.status_code)
        record_source(error.source, unavailable=True, detail=str(error))
        raise error from None

    # The documented trap is an invalid key answering HTTP 200 with a JSON
    # error body instead of a FeatureCollection. Live testing on 2026-09-18
    # actually observed HTTP 403 with the same body for an invalid key, and
    # HTTP 400 for a missing one — so the error body is checked regardless of
    # status code, which covers both the documented and the observed shape.
    if isinstance(data, dict) and "error" in data:
        logger.warning(
            "XtraData rejected the request to %s (HTTP %d)",
            layer,
            response.status_code,
        )
        error = XtraDataError(f"xtradata:{layer}", "authentication", response.status_code)
        record_source(error.source, unavailable=True, detail=str(error))
        raise error

    if response.status_code >= 400:
        logger.warning("XtraData request to %s failed with HTTP %d", layer, response.status_code)
        error = XtraDataError(f"xtradata:{layer}", "http_error", response.status_code)
        record_source(error.source, unavailable=True, detail=str(error))
        raise error

    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        error = XtraDataError(f"xtradata:{layer}", "invalid_payload")
        record_source(error.source, unavailable=True, detail=str(error))
        raise error
    features = data["features"]
    rows: list[dict[str, Any]] = []
    for feature in features:
        if not isinstance(feature, dict) or not isinstance(feature.get("properties", {}), dict):
            error = XtraDataError(f"xtradata:{layer}", "invalid_payload")
            record_source(error.source, unavailable=True, detail=str(error))
            raise error
        row = dict(feature.get("properties", {}))
        geometry = feature.get("geometry") or {}
        if not isinstance(geometry, dict):
            error = XtraDataError(f"xtradata:{layer}", "invalid_payload")
            record_source(error.source, unavailable=True, detail=str(error))
            raise error
        if geometry.get("type") == "Point":
            coordinates = geometry.get("coordinates") or []
            if not isinstance(coordinates, list):
                error = XtraDataError(f"xtradata:{layer}", "invalid_payload")
                record_source(error.source, unavailable=True, detail=str(error))
                raise error
            if len(coordinates) >= 2:
                row["lon"], row["lat"] = coordinates[0], coordinates[1]
        rows.append(row)
    # Only layers whose date field was verified as a feed refresh time opt in
    # via observed_at_field (CI_VCUB_P ``mdate``). Per-record edit dates
    # (ST_PARK_P ``mdate``) and geometry must not imply live occupancy age.
    observed_at = None
    if observed_at_field is not None:
        parsed = [
            t for row in rows if (t := parse_observation(row.get(observed_at_field))) is not None
        ]
        observed_at = max(parsed, default=None)
    quality = record_source(
        f"xtradata:{layer}", empty=not rows, observed_at=observed_at,
        stale_after_seconds=120 if layer == "SV_VEHIC_P" else 300,
    )
    return QualityList(rows, quality=quality)
