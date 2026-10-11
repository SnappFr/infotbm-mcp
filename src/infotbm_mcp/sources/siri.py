"""SIRI-Lite 2.0 client for the Mecatran Bordeaux Métropole feed.

SIRI-Lite is the real-time departure protocol: it answers "what is coming to
this stop, and when". Every endpoint under ``/siri/2.0/bordeaux/`` on
:data:`infotbm_mcp.config.MECATRAN_BASE` authenticates with an ``AccountKey``
query parameter, unlike the GTFS-RT endpoints in
:mod:`infotbm_mcp.sources.gtfs_rt` which use ``apiKey`` for the same
credential. This is not a typo; it is genuinely how the two services differ.

The JSON payload is deeply nested and several levels use one-item lists where
a scalar would do (a SIRI-Lite convention to accommodate the multilingual
``TranslatedString`` shape elsewhere in the standard, even where Bordeaux
only ever publishes French). Every accessor here reads that shape
defensively with ``.get()`` and short-circuiting rather than assuming a key
exists, because a live probe of ``stop-monitoring`` across several stops
showed fields that are simply absent when there is nothing to report (for
example ``AimedArrivalTime`` is missing, not null, on a visit already at its
stop).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

import httpx

from ..cache import TTLCache, get_shared_client, upstream_get
from ..config import MECATRAN_BASE, Settings
from ..errors import SourceError, http_failure
from ..models import Departure
from ..source_quality import (
    QualityDict,
    QualityList,
    parse_observation,
    publish_source,
    record_source,
)

logger = logging.getLogger("infotbm_mcp.sources.siri")

# Stop-monitoring reflects vehicles in motion, so it is treated like any
# other fast-changing real-time feed; there is no dedicated Settings field
# for it because, unlike the two GTFS-RT feeds, SIRI has only one endpoint
# that needs this cadence.
_STOP_MONITORING_TTL_SECONDS = 15.0

# Line short names ("B", "11") almost never change, so the discovery lookup
# is cached far longer than any real-time payload to avoid re-fetching a
# ~57 KB document on every departure lookup.
_LINE_DISCOVERY_TTL_SECONDS = 3600.0

_cache = TTLCache()

# A SIRI LineRef looks like "bordeaux:Line:16:LOC"; the middle segment is the
# bare GTFS route_id, confirmed by cross-checking it against lines-discovery
# and the static GTFS feed.
_LINE_REF_PATTERN = re.compile(r"^bordeaux:Line:(?P<route_id>[^:]+):LOC$")


class SiriError(SourceError):
    """Raised when a SIRI-Lite call fails or returns an unusable payload.

    Covers network failures, non-2xx responses, invalid JSON, and JSON that
    parses but does not have the expected top-level structure. Callers (MCP
    tools) are expected to catch this and turn it into a clean error message
    for the model instead of letting the server crash.
    """


def _line_ref_to_route_id(line_ref: str | None) -> str | None:
    """Extract the bare GTFS route_id from a SIRI ``LineRef`` value.

    Parameters
    ----------
    line_ref : str or None
        Raw value such as ``"bordeaux:Line:16:LOC"``, or ``None`` when the
        field was absent from the payload.

    Returns
    -------
    str or None
        The route_id segment (``"16"``), or the original string unchanged if
        it does not match the expected pattern, or ``None`` if the input was
        ``None``. Falling back to the raw string rather than raising keeps a
        format change in a future Mecatran release from breaking departures
        entirely.
    """
    if not line_ref:
        return None
    match = _LINE_REF_PATTERN.match(line_ref)
    return match.group("route_id") if match else line_ref


def _first_value(items: list[dict[str, Any]] | None) -> str | None:
    """Return the ``value`` field of the first entry in a SIRI text list.

    SIRI-Lite represents most human-readable text (``DestinationName``,
    ``DirectionName``, ``StopPointName``, ...) as a list of
    ``{"value": ..., "lang": ...}`` objects, one per language, even though
    Bordeaux only ever publishes French. This helper picks the first one.

    Parameters
    ----------
    items : list of dict or None
        The raw SIRI list field, or ``None``/empty when absent.

    Returns
    -------
    str or None
        The first item's ``value``, or ``None`` if there is nothing to read.
    """
    if not items:
        return None
    first = items[0]
    if isinstance(first, dict):
        return first.get("value")
    return None


def _parse_timestamp(value: str | None) -> datetime | None:
    """Parse a SIRI ISO-8601 timestamp into a timezone-aware ``datetime``.

    Parameters
    ----------
    value : str or None
        A timestamp such as ``"2026-09-17T23:19:37Z"``, or ``None``.

    Returns
    -------
    datetime or None
        The parsed, timezone-aware timestamp, or ``None`` when ``value`` is
        ``None`` or is not a recognisable ISO-8601 string. A malformed
        timestamp is logged and treated as absent rather than raised,
        because one bad field should not fail an entire departures list.
    """
    if not value:
        return None
    try:
        # datetime.fromisoformat only accepts "+00:00", not the "Z" suffix
        # SIRI actually sends.
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        logger.warning("Could not parse SIRI timestamp")
        return None


def _is_cancelled(monitored_call: dict[str, Any], journey: dict[str, Any]) -> bool:
    """Best-effort detection of a cancelled SIRI visit.

    SIRI-Lite does not define a single universal cancellation flag; different
    producers use different field names, and a live probe of several
    high-traffic Bordeaux stops showed none of them set. This checks every
    commonly used spelling defensively, so a cancellation is picked up if a
    future upstream change starts reporting one, without ever raising on the
    (currently universal) case where none of these fields are present.

    Parameters
    ----------
    monitored_call : dict
        The ``MonitoredCall`` object of a visit.
    journey : dict
        The ``MonitoredVehicleJourney`` object of a visit.

    Returns
    -------
    bool
        ``True`` if any recognised cancellation indicator is set.
    """
    for source in (monitored_call, journey):
        for key in ("Cancellation", "Cancelled", "IsCancelled"):
            if source.get(key) is True:
                return True
    return monitored_call.get("ArrivalStatus") == "cancelled" or (
        monitored_call.get("DepartureStatus") == "cancelled"
    )


async def _get_json(
    settings: Settings,
    endpoint: str,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Call one SIRI-Lite endpoint and return its parsed JSON body.

    Parameters
    ----------
    settings : Settings
        Runtime configuration; :attr:`Settings.api_key` is sent as
        ``AccountKey`` and :attr:`Settings.http_timeout` bounds the request.
    endpoint : str
        Endpoint name without extension, for example ``"stop-monitoring"``.
    params : dict of str to str, optional
        Extra query parameters beyond ``AccountKey``, for example
        ``{"MonitoringRef": ...}``.

    Returns
    -------
    dict
        The decoded JSON body.

    Raises
    ------
    SiriError
        If the HTTP request fails, the response status is not successful, or
        the body is not valid JSON.
    """
    url = f"{MECATRAN_BASE}/siri/2.0/bordeaux/{endpoint}.json"
    query = {"AccountKey": settings.api_key, **(params or {})}
    source = f"siri:{endpoint}"
    if endpoint == "stop-monitoring" and params:
        source += ":" + params.get("MonitoringRef", "").removeprefix(
            "bordeaux:StopPoint:BP:"
        ).removesuffix(":LOC")
    try:
        client = await get_shared_client()
        response = await upstream_get(
            client, url, source=source, params=query, timeout=settings.http_timeout
        )
        response.raise_for_status()
        data = response.json()
    except httpx.HTTPError as exc:
        error = SiriError(source, *http_failure(exc))
        record_source(source, unavailable=True, detail=str(error))
        raise error from None
    except ValueError:
        # response.json() raises a ValueError subclass on malformed JSON.
        error = SiriError(source, "invalid_json")
        record_source(source, unavailable=True, detail=str(error))
        raise error from None
    if not isinstance(data, dict) or not isinstance(data.get("Siri"), dict):
        error = SiriError(source, "invalid_payload")
        record_source(source, unavailable=True, detail=str(error))
        raise error
    envelope = data["Siri"]
    delivery = envelope.get("ServiceDelivery") or envelope.get("CheckStatusDelivery") or envelope
    if not isinstance(delivery, dict):
        error = SiriError(source, "invalid_payload")
        record_source(source, unavailable=True, detail=str(error))
        raise error
    visits = delivery.get("StopMonitoringDelivery")
    if endpoint == "stop-monitoring" and (
        not isinstance(visits, list) or not all(isinstance(d, dict) for d in visits)
    ):
        error = SiriError(source, "invalid_payload")
        record_source(source, unavailable=True, detail=str(error))
        raise error
    if endpoint == "check-status" and not isinstance(envelope.get("CheckStatusDelivery"), dict):
        error = SiriError(source, "invalid_payload")
        record_source(source, unavailable=True, detail=str(error))
        raise error
    if endpoint == "stop-monitoring" and any(
        d.get("Status") is False or d.get("ErrorCondition") for d in visits
    ):
        error = SiriError(source, "upstream_status")
        record_source(source, unavailable=True, detail=str(error))
        raise error
    empty = isinstance(visits, list) and not any(d.get("MonitoredStopVisit") for d in visits)
    unavailable = endpoint == "check-status" and not delivery.get("Status", False)
    quality = record_source(
        source, observed_at=parse_observation(delivery.get("ResponseTimestamp")), empty=empty,
        unavailable=unavailable, detail="SIRI feed reports Status: false" if unavailable else None,
    )
    return QualityDict(data, quality=quality)


async def _line_codes(settings: Settings) -> dict[str, str]:
    """Return a cached mapping of GTFS route_id to short line code.

    Calls ``lines-discovery`` once per :data:`_LINE_DISCOVERY_TTL_SECONDS`
    window and builds ``{"16": "16", "60": "B", ...}`` from its
    ``AnnotatedLineRef`` entries, since the short code shown to passengers
    (``LineCode``) is not derivable from the numeric route_id alone: tram
    line B is GTFS route_id ``60``, not ``"B"``.

    Parameters
    ----------
    settings : Settings
        Runtime configuration used for the underlying request and as part of
        the cache key, so distinct API keys do not share a cached mapping.

    Returns
    -------
    dict of str to str
        Mapping from GTFS route_id to the short line code. Entries with a
        missing route_id or line code are skipped rather than stored with a
        placeholder.
    """

    async def fetch() -> dict[str, str]:
        data = await _get_json(settings, "lines-discovery")
        annotated = (
            data.get("Siri", {}).get("LinesDelivery", {}).get("AnnotatedLineRef", []) or []
        )
        codes: dict[str, str] = {}
        for line in annotated:
            route_id = _line_ref_to_route_id(line.get("LineRef", {}).get("value"))
            code = line.get("LineCode", {}).get("value")
            if route_id and code:
                codes[route_id] = code
        return codes

    return await _cache.get_or_set(
        f"siri:lines:{settings.api_key}", _LINE_DISCOVERY_TTL_SECONDS, fetch
    )


async def next_departures(
    settings: Settings,
    stop_id: str,
    line: str | None = None,
    limit: int = 10,
) -> list[Departure]:
    """Return the next real-time departures at a stop.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    stop_id : str
        GTFS stop_id, for example ``"9196"``. Wrapped into the SIRI
        ``MonitoringRef`` format (``bordeaux:StopPoint:BP:<stop_id>:LOC``)
        internally; callers pass the plain GTFS identifier.
    line : str, optional
        Short line name to filter on (``"B"``, ``"11"``), matched
        case-insensitively against the resolved line code. ``None`` (the
        default) returns departures for every line serving the stop.
    limit : int, default=10
        Maximum number of departures to return, applied after filtering.

    Returns
    -------
    list of Departure
        Departures ordered as returned by upstream (soonest first in
        practice), each with :attr:`Departure.realtime` set to ``True``.

    Raises
    ------
    SiriError
        If the upstream request fails or the response does not have the
        expected ``Siri.ServiceDelivery.StopMonitoringDelivery`` shape.
    """
    monitoring_ref = f"bordeaux:StopPoint:BP:{stop_id}:LOC"

    async def fetch() -> dict[str, Any]:
        return await _get_json(settings, "stop-monitoring", {"MonitoringRef": monitoring_ref})

    data = await _cache.get_or_set(
        f"siri:stop-monitoring:{stop_id}:{settings.api_key}", _STOP_MONITORING_TTL_SECONDS, fetch
    )
    quality = data.quality if isinstance(data, QualityDict) else None
    if quality is not None:
        publish_source(quality)

    try:
        deliveries = data["Siri"]["ServiceDelivery"]["StopMonitoringDelivery"]
    except (KeyError, TypeError):
        error = SiriError(f"siri:stop-monitoring:{stop_id}", "invalid_payload")
        record_source(error.source, unavailable=True, detail=str(error))
        raise error from None

    visits: list[dict[str, Any]] = []
    for delivery in deliveries:
        visits.extend(delivery.get("MonitoredStopVisit") or [])

    line_codes = await _line_codes(settings)

    departures: list[Departure] = []
    for visit in visits:
        journey = visit.get("MonitoredVehicleJourney") or {}
        call = journey.get("MonitoredCall") or {}

        route_id = _line_ref_to_route_id(journey.get("LineRef", {}).get("value"))
        line_name = line_codes.get(route_id, route_id) if route_id else "?"

        if line is not None and line_name.lower() != line.lower():
            continue

        # SIRI sometimes omits the departure time for a visit already at its
        # final stop; fall back to the arrival time in that case.
        scheduled = _parse_timestamp(
            call.get("AimedDepartureTime") or call.get("AimedArrivalTime")
        )
        expected = _parse_timestamp(
            call.get("ExpectedDepartureTime") or call.get("ExpectedArrivalTime")
        )

        # The delay is derived rather than trusted from a dedicated field:
        # SIRI-Lite has no standard delay field, only the two timestamps.
        delay_seconds: int | None = None
        if scheduled is not None and expected is not None:
            delay_seconds = round((expected - scheduled).total_seconds())

        departures.append(
            Departure(
                line_name=line_name,
                line_id=route_id,
                destination=_first_value(journey.get("DestinationName")),
                scheduled=scheduled,
                expected=expected,
                delay_seconds=delay_seconds,
                cancelled=_is_cancelled(call, journey),
                realtime=True,
            )
        )
        if len(departures) >= limit:
            break

    return QualityList(departures, quality=quality) if quality else departures


async def check_status(settings: Settings) -> tuple[bool, str | None]:
    """Check whether the SIRI-Lite feed is reachable and reporting data.

    Used by the ``feed_status`` MCP tool to report SIRI health alongside the
    two GTFS-RT feeds.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.

    Returns
    -------
    tuple of (bool, str or None)
        ``(True, None)`` when ``check-status`` responds with
        ``Status: true``; otherwise ``(False, <reason>)`` describing why the
        feed is considered unavailable.
    """
    try:
        async def fetch() -> dict[str, Any]:
            """Fetch SIRI availability inside the coalescing cache."""
            return await _get_json(settings, "check-status")

        data = await _cache.get_or_set(f"siri:check-status:{settings.api_key}", 20, fetch)
        if isinstance(data, QualityDict):
            publish_source(data.quality)
    except SiriError as exc:
        return False, str(exc)

    try:
        delivery = data["Siri"]["CheckStatusDelivery"]
    except (KeyError, TypeError):
        record_source(
            "siri:check-status", unavailable=True, detail="Malformed check-status response"
        )
        return False, "Malformed check-status response: missing CheckStatusDelivery"

    if not delivery.get("Status", False):
        return False, "SIRI feed reports Status: false"
    return True, None
