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

from ..config import SAEIV_BASE, Settings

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
) -> list[dict[str, Any]]:
    """Fetch and validate one XtraData GeoJSON layer.

    Centralises the query parameters, the invalid-key detection and the
    error handling shared by every layer, so callers only ever deal with a
    plain list of feature properties (never an exception, never a raw
    GeoJSON envelope).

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

    Returns
    -------
    list of dict
        One dict per feature, merging its ``properties`` with ``lat``/``lon``
        keys taken from the geometry when it is a ``Point``. Empty on any
        error: a bad key, a network failure, a non-2xx status, or a
        malformed body.
    """
    params: dict[str, Any] = {"key": settings.saeiv_token, "crs": "epsg:4326"}
    if filter_ is not None:
        params["filter"] = json.dumps(filter_, separators=(",", ":"))

    try:
        response = await client.get(
            f"{SAEIV_BASE}/{layer}", params=params, timeout=settings.http_timeout
        )
    except httpx.HTTPError as exc:
        logger.warning("XtraData request to %s failed: %s", layer, exc)
        return []

    try:
        data = response.json()
    except ValueError:
        logger.warning(
            "XtraData request to %s returned a non-JSON body (HTTP %d)",
            layer,
            response.status_code,
        )
        return []

    # The documented trap is an invalid key answering HTTP 200 with a JSON
    # error body instead of a FeatureCollection. Live testing on 2026-09-18
    # actually observed HTTP 403 with the same body for an invalid key, and
    # HTTP 400 for a missing one — so the error body is checked regardless of
    # status code, which covers both the documented and the observed shape.
    if isinstance(data, dict) and "error" in data:
        logger.warning(
            "XtraData rejected the request to %s (HTTP %d): %s",
            layer,
            response.status_code,
            data["error"],
        )
        return []

    if response.status_code >= 400:
        logger.warning("XtraData request to %s failed with HTTP %d", layer, response.status_code)
        return []

    features = data.get("features", []) if isinstance(data, dict) else []
    rows: list[dict[str, Any]] = []
    for feature in features:
        row = dict(feature.get("properties", {}))
        geometry = feature.get("geometry") or {}
        if geometry.get("type") == "Point":
            coordinates = geometry.get("coordinates") or []
            if len(coordinates) >= 2:
                row["lon"], row["lat"] = coordinates[0], coordinates[1]
        rows.append(row)
    return rows
