"""SAEIV (Bordeaux Métropole XtraData) enrichment source.

SAEIV is Keolis' internal vehicle-tracking system (Système d'Aide à
l'Exploitation et à l'Information Voyageurs). Bordeaux Métropole exposes a
read-only slice of it as GeoJSON through the XtraData API
(:data:`infotbm_mcp.config.SAEIV_BASE`), gated by an optional API key
(:attr:`infotbm_mcp.config.Settings.saeiv_token`).

This module is a pure bonus layer: the server is fully functional on GTFS-RT
and SIRI-Lite alone, and every function here degrades to a silent no-op when
no token is configured, or to a logged warning and the original data when the
upstream call fails. Nothing in this module ever raises to its caller.

The one genuine difficulty is the join with GTFS: SAEIV identifies a line by
its own ``gid``/``ident`` pair, which is unrelated to the GTFS ``route_id``
produced by the static feed. The only trustworthy join key across the two
systems is the human-readable line name, so :func:`enrich_vehicles` matches
on a normalised line label plus geographic proximity, and returns ``None``
(by leaving the input unchanged) rather than guessing when a match is not
convincing. See the module-level docstring of ``_libelle_matches_short_name``
for what "convincing" means and where it breaks down.
"""

from __future__ import annotations

import functools
import json
import logging
import re
import unicodedata
from collections import defaultdict
from math import atan2, cos, radians, sin, sqrt
from typing import Any

import httpx

from infotbm_mcp.cache import TTLCache, get_shared_client
from infotbm_mcp.config import SAEIV_BASE, Settings
from infotbm_mcp.models import VehiclePosition

logger = logging.getLogger("infotbm_mcp.sources.saeiv")

# XtraData layer names, as published by Bordeaux Métropole's WFS-derived API.
_VEHICLES_LAYER = "SV_VEHIC_P"
_LINES_LAYER = "SV_LIGNE_A"
_DEVIATIONS_LAYER = "SV_DEVIA_L"

# Maximum distance, in metres, tolerated between a GTFS-RT vehicle and a
# SAEIV candidate on the same line for the pairing to be trusted. Chosen
# generously above typical urban bus speed (~14 m/s) times a plausible
# refresh gap between the two feeds (tens of seconds), so that two feeds
# reporting the very same vehicle a few seconds apart still match, while a
# second vehicle further down the same line does not.
_MAX_MATCH_DISTANCE_M = 500.0

# Line labels ("Lianes 11", "Tram A") change on the timescale of a schedule
# change, not minute to minute like vehicle positions, so SV_LIGNE_A is
# cached far longer than anything else in this module.
_LINES_TTL_SECONDS = 3600.0

_cache = TTLCache()


class _EmptyLinesLayer(Exception):
    """Internal signal that SV_LIGNE_A came back empty and must not be cached."""


def is_enabled(settings: Settings) -> bool:
    """Report whether SAEIV enrichment can run at all.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.

    Returns
    -------
    bool
        True when a Bordeaux Métropole XtraData token (``BM_API_TOKEN``) is
        configured. Every public function in this module treats a False
        result as "do nothing", since the token is optional by design.
    """
    return settings.saeiv_token is not None


def _normalize_line_name(name: str) -> str:
    """Normalise a line label for tolerant, accent- and case-insensitive comparison.

    Parameters
    ----------
    name : str
        Raw label, either a SAEIV ``libelle`` (for example ``"Tram A"``) or a
        GTFS route short name (for example ``"11"``).

    Returns
    -------
    str
        Lowercase, accent-stripped form with runs of whitespace collapsed to
        a single space. Used purely for comparison, never for display.
    """
    decomposed = unicodedata.normalize("NFKD", name)
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii")
    return " ".join(ascii_only.lower().split())


@functools.lru_cache(maxsize=256)
def _short_name_pattern(normalized_short_name: str) -> re.Pattern[str] | None:
    """Return the cached compiled pattern matching a normalised short name.

    :func:`_libelle_matches_short_name` used to compile this pattern afresh
    for every (GTFS-RT vehicle, SAEIV vehicle) pair it was asked to compare,
    which is ~100x100 regex compiles per :func:`enrich_vehicles` call even
    though there are only a handful of distinct short names in play. Caching
    by the already-normalised short name turns that into one compile per
    distinct short name, ever.

    Parameters
    ----------
    normalized_short_name : str
        A short name already passed through :func:`_normalize_line_name`.

    Returns
    -------
    re.Pattern or None
        A pattern matching a label ending with this short name on a
        whitespace boundary, or ``None`` when the short name is empty (there
        is nothing a label could match).
    """
    if not normalized_short_name:
        return None
    return re.compile(rf"(?:^|\s){re.escape(normalized_short_name)}$")


def _libelle_matches_short_name(libelle: str, short_name: str) -> bool:
    """Decide whether a SAEIV line label denotes the same line as a GTFS short name.

    SAEIV labels a line as ``"<category> <short name>"`` — for example
    ``"Lianes 11"``, ``"Tram A"``, ``"Directe 54"`` or ``"Ligne 39 Est"`` — but
    the category word is not a small, closed set worth hard-coding: it was
    observed to include at least "Lianes", "Directe", "Principale", "Locale",
    "Corol", "Ligne" and "Navette Tram" in the live feed on 2026-09-18, and
    nothing guarantees that list is exhaustive or stable.

    Rather than enumerate categories, this checks that the label ENDS with
    the short name on a whitespace boundary: the short name must be preceded
    by either the start of the string or a space. That rules out the obvious
    false positive of short name ``"5"`` matching label ``"Lianes 15"``,
    while still accepting a multi-word short name such as ``"39 Est"``
    against label ``"Ligne 39 Est"``.

    This heuristic is known to fail honestly (return False) for lines whose
    SAEIV label carries no trace of the short name at all, for example
    ``"Navette Stade Atlantique"`` for GTFS short name ``"18"`` — observed
    live in the same feed. Callers must treat a False result as "unknown",
    never as "this line does not exist".

    Parameters
    ----------
    libelle : str
        SAEIV ``libelle`` field, e.g. ``"Lianes 11"``.
    short_name : str
        GTFS-style short name, e.g. ``"11"``.

    Returns
    -------
    bool
        True when the short name is a whole trailing word (or word group) of
        the label, once both are normalised.
    """
    norm_libelle = _normalize_line_name(libelle)
    pattern = _short_name_pattern(_normalize_line_name(short_name))
    if pattern is None:
        return False
    return pattern.search(norm_libelle) is not None


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute the great-circle distance between two WGS84 points.

    Parameters
    ----------
    lat1, lon1 : float
        Latitude and longitude of the first point, in degrees.
    lat2, lon2 : float
        Latitude and longitude of the second point, in degrees.

    Returns
    -------
    float
        Distance between the two points, in metres.
    """
    earth_radius_m = 6_371_000.0
    phi1, phi2 = radians(lat1), radians(lat2)
    delta_phi = radians(lat2 - lat1)
    delta_lambda = radians(lon2 - lon1)
    a = sin(delta_phi / 2) ** 2 + cos(phi1) * cos(phi2) * sin(delta_lambda / 2) ** 2
    return 2 * earth_radius_m * atan2(sqrt(a), sqrt(1 - a))


async def _fetch_layer(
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
        XtraData layer name, for example ``"SV_VEHIC_P"``.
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
        logger.warning("SAEIV request to %s failed: %s", layer, exc)
        return []

    try:
        data = response.json()
    except ValueError:
        logger.warning(
            "SAEIV request to %s returned a non-JSON body (HTTP %d)",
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
            "SAEIV rejected the request to %s (HTTP %d): %s",
            layer,
            response.status_code,
            data["error"],
        )
        return []

    if response.status_code >= 400:
        logger.warning("SAEIV request to %s failed with HTTP %d", layer, response.status_code)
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


async def _lines_layer(settings: Settings, client: httpx.AsyncClient) -> list[dict[str, Any]]:
    """Return the SV_LIGNE_A layer, cached for :data:`_LINES_TTL_SECONDS`.

    Parameters
    ----------
    settings : Settings
        Runtime configuration; also used to key the cache entry, so distinct
        tokens never share a cached layer.
    client : httpx.AsyncClient
        Shared HTTP client to fetch with on a cache miss.

    Returns
    -------
    list of dict
        The lines layer, as :func:`_fetch_layer` returns it. An empty result
        (any upstream failure) is returned but never cached, so the next call
        retries instead of running without line labels for a whole hour.
    """

    async def fetch() -> list[dict[str, Any]]:
        rows = await _fetch_layer(settings, client, _LINES_LAYER)
        if not rows:
            # _fetch_layer folds every failure into []. Caching that would let
            # one timeout disable enrichment for the full TTL; raising instead
            # is the one way to make TTLCache skip the store.
            raise _EmptyLinesLayer
        return rows

    try:
        return await _cache.get_or_set(
            f"saeiv:lines:{settings.saeiv_token}", _LINES_TTL_SECONDS, fetch
        )
    except _EmptyLinesLayer:
        return []


async def fetch_vehicles(settings: Settings, line_name: str | None = None) -> list[dict[str, Any]]:
    """Fetch live SAEIV vehicle positions, normalised, optionally filtered to one line.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    line_name : str, optional
        GTFS-style short name (for example ``"11"`` or ``"A"``) to restrict
        the result to. Matching is done via :func:`_libelle_matches_short_name`
        against SAEIV's own line labels; when nothing matches, this returns
        an empty list rather than the unfiltered set.

    Returns
    -------
    list of dict
        One entry per vehicle in SAEIV's own vocabulary (``gid``, ``etat``,
        ``retard``, ``vitesse``, ``vehicule``, ``pmr``, ``lat``, ``lon``, ...)
        plus a resolved ``line_libelle`` key joined in from ``SV_LIGNE_A`` via
        ``rs_sv_ligne_a``. Empty when SAEIV is disabled, unreachable, or
        rejects the configured token — never raises.
    """
    if not is_enabled(settings):
        return []

    client = await get_shared_client()
    lines = await _lines_layer(settings, client)
    line_by_gid = {line["gid"]: line for line in lines if "gid" in line}

    matching_gids: set[int] | None = None
    if line_name is not None:
        matching_gids = {
            gid
            for gid, line in line_by_gid.items()
            if _libelle_matches_short_name(line.get("libelle", ""), line_name)
        }
        if not matching_gids:
            # Honest failure: no SAEIV line label matches this short
            # name, so there is nothing to return rather than a guess.
            return []

    # Push the filter server-side when it resolves to a single line;
    # with several candidate gids the XtraData filter syntax for "in a
    # set" is not documented, so fetch everything and filter locally.
    vehicle_filter = (
        {"rs_sv_ligne_a": next(iter(matching_gids))}
        if matching_gids is not None and len(matching_gids) == 1
        else None
    )
    vehicles = await _fetch_layer(settings, client, _VEHICLES_LAYER, filter_=vehicle_filter)

    for vehicle in vehicles:
        line = line_by_gid.get(vehicle.get("rs_sv_ligne_a"))
        vehicle["line_libelle"] = line.get("libelle") if line else None

    if matching_gids is not None and vehicle_filter is None:
        vehicles = [v for v in vehicles if v.get("rs_sv_ligne_a") in matching_gids]

    return vehicles


async def enrich_vehicles(
    settings: Settings, vehicles: list[VehiclePosition]
) -> list[VehiclePosition]:
    """Add SAEIV delay and wheelchair-accessibility data to GTFS-RT vehicle positions.

    Matching a GTFS-RT :class:`~infotbm_mcp.models.VehiclePosition` to a SAEIV
    vehicle is a two-stage, best-effort process: candidates are first
    restricted to SAEIV vehicles whose resolved line label matches the
    GTFS-RT vehicle's ``line_name`` (see
    :func:`_libelle_matches_short_name`), then the closest candidate within
    :data:`_MAX_MATCH_DISTANCE_M` is picked greedily, in input order, and
    removed from the pool so the same SAEIV vehicle is never reused for two
    different GTFS-RT vehicles.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    vehicles : list of VehiclePosition
        Vehicle positions already produced by the GTFS-RT source.

    Returns
    -------
    list of VehiclePosition
        Exactly one output entry per input entry, in the same order. Entries
        with a confident SAEIV match get ``delay_seconds`` and
        ``wheelchair_accessible`` filled in (as a copy; the input is never
        mutated); every other entry — including all of them when SAEIV is
        disabled, unreachable, or returns nothing — is passed through
        unchanged. The output is never shorter or longer than the input.
    """
    if not is_enabled(settings) or not vehicles:
        return vehicles

    saeiv_vehicles = await fetch_vehicles(settings)
    if not saeiv_vehicles:
        return vehicles

    # Group usable candidates (known gid, label and position) by their
    # normalised line label once, up front: matching every GTFS-RT vehicle
    # against every SAEIV vehicle individually re-normalised and re-tested
    # ~100x100 label pairs per call. Grouping first means each SAEIV vehicle
    # is normalised exactly once, and a GTFS-RT vehicle's candidate pool is
    # then a handful of dict lookups (one per matching label) instead of a
    # full scan.
    candidates_by_line: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sv in saeiv_vehicles:
        gid = sv.get("gid")
        libelle = sv.get("line_libelle")
        if gid is not None and libelle and sv.get("lat") is not None and sv.get("lon") is not None:
            candidates_by_line[_normalize_line_name(libelle)].append(sv)

    # Which distinct labels match a given short name is itself only worth
    # computing once per short name, not once per vehicle: several GTFS-RT
    # vehicles typically share the same line.
    matching_labels_cache: dict[str, list[str]] = {}

    def _matching_labels(short_name: str) -> list[str]:
        cached = matching_labels_cache.get(short_name)
        if cached is None:
            cached = [
                label
                for label in candidates_by_line
                if _libelle_matches_short_name(label, short_name)
            ]
            matching_labels_cache[short_name] = cached
        return cached

    enriched: list[VehiclePosition] = []
    used_gids: set[int] = set()
    matched_count = 0

    for vehicle in vehicles:
        best: dict[str, Any] | None = None
        best_distance: float | None = None

        if vehicle.line_name and vehicle.lat is not None and vehicle.lon is not None:
            for label in _matching_labels(vehicle.line_name):
                for sv in candidates_by_line[label]:
                    gid = sv["gid"]
                    if gid in used_gids:
                        continue
                    distance = _haversine_m(vehicle.lat, vehicle.lon, sv["lat"], sv["lon"])
                    if distance <= _MAX_MATCH_DISTANCE_M and (
                        best_distance is None or distance < best_distance
                    ):
                        best, best_distance = sv, distance

        if best is None:
            enriched.append(vehicle)
            continue

        used_gids.add(best["gid"])
        matched_count += 1
        updates: dict[str, Any] = {}
        if best.get("retard") is not None:
            updates["delay_seconds"] = best["retard"]
        if best.get("pmr") is not None:
            updates["wheelchair_accessible"] = bool(best["pmr"])
        enriched.append(vehicle.model_copy(update=updates) if updates else vehicle)

    logger.debug(
        "SAEIV enrichment matched %d/%d vehicles across %d candidate lines",
        matched_count,
        len(vehicles),
        len(candidates_by_line),
    )
    return enriched


async def fetch_deviations(
    settings: Settings, line_name: str | None = None
) -> list[dict[str, Any]]:
    """Fetch currently active SAEIV deviations.

    Intended as a future complement to GTFS-RT service alerts, since SAEIV
    surfaces operational reroutes that Keolis has not necessarily pushed
    through GTFS-RT yet.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    line_name : str, optional
        Requested line, kept for API symmetry with :func:`fetch_vehicles`.
        **Not actually usable as a filter today**: live inspection of
        ``SV_DEVIA_L`` on 2026-09-18 shows its ``libelle`` field is a
        stop-to-stop description of the detour (for example ``"Déviation
        Mairie de Lormont <=> Rond Point Marie Fel"``), and neither this
        layer nor ``SV_ARRET_P`` carries any line identifier to join on.
        There is no honest way to filter by line with the fields SAEIV
        exposes, so this parameter currently only triggers a warning log and
        the full active list is returned — silently guessing which line a
        free-text stop-to-stop label belongs to would be worse than not
        filtering at all.

    Returns
    -------
    list of dict
        One entry per active deviation (``gid``, ``libelle``, ``ident``,
        ``debut``, ``fin``, ``type``, ``sens``, ...). Empty when SAEIV is
        disabled, unreachable, or rejects the configured token.
    """
    if not is_enabled(settings):
        return []

    if line_name is not None:
        logger.warning(
            "SAEIV deviations carry no line identifier; ignoring line_name=%r "
            "and returning all active deviations",
            line_name,
        )

    client = await get_shared_client()
    return await _fetch_layer(settings, client, _DEVIATIONS_LAYER, filter_={"actif": True})
