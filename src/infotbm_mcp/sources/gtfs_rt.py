"""GTFS-RT (protobuf) client for the Mecatran Bordeaux Métropole feed.

Three independent feeds live under ``/gtfsfeed/`` on
:data:`infotbm_mcp.config.MECATRAN_BASE`, all authenticated with an
``apiKey`` query parameter (unlike the SIRI-Lite endpoints in
:mod:`infotbm_mcp.sources.siri`, which use ``AccountKey`` for the same
credential):

- ``vehicles``: live vehicle positions, ~80-100 entities, refreshed
  continuously. ``occupancy_status`` was checked live and is never
  populated: this feed carries no notion of how full a vehicle is.
- ``realtime``: trip updates (per-stop delay predictions), ~150-250
  entities, several times the size of the vehicles feed since each entity
  carries one ``StopTimeUpdate`` per remaining stop of the trip.
- ``alerts``: service disruptions, ~100 entities, French text only.
  ``informed_entity`` was checked live and always carries a ``route_id``,
  never a ``stop_id``: disruptions are scoped to lines, not individual
  stops. ``service_alerts`` still parses a ``stop_id`` when present, since
  the GTFS-RT specification allows one; server-side stop filtering widens
  to the lines serving a stop to cover the case actually seen live.

All three are parsed with :mod:`google.transit.gtfs_realtime_pb2` from the
``gtfs-realtime-bindings`` package.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

import httpx
from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2

from ..cache import TTLCache, get_shared_client, upstream_get
from ..config import MECATRAN_BASE, Settings
from ..errors import SourceError, http_failure
from ..models import FeedHealth, ServiceAlert, VehiclePosition
from ..source_quality import (
    QualityList,
    SourceQuality,
    publish_source,
    record_source,
    source_status,
)

logger = logging.getLogger("infotbm_mcp.sources.gtfs_rt")

FeedName = Literal["vehicles", "trip_updates", "alerts"]
"""Valid feed identifiers accepted by :func:`feed_health` and used as cache keys."""

_FEED_PATHS: dict[FeedName, str] = {
    "vehicles": "/gtfsfeed/vehicles/bordeaux",
    "trip_updates": "/gtfsfeed/realtime/bordeaux",
    "alerts": "/gtfsfeed/alerts/bordeaux",
}

_cache = TTLCache()

# Maps the protobuf VehicleStopStatus enum to the lowercase strings the
# VehiclePosition model documents (for example "in_transit_to").
_STOP_STATUS_NAMES: dict[int, str] = {
    gtfs_realtime_pb2.VehiclePosition.INCOMING_AT: "incoming_at",
    gtfs_realtime_pb2.VehiclePosition.STOPPED_AT: "stopped_at",
    gtfs_realtime_pb2.VehiclePosition.IN_TRANSIT_TO: "in_transit_to",
}

# Maps the protobuf Alert.Cause enum to a lowercase, human-scale name.
_CAUSE_NAMES: dict[int, str] = {
    value: name.lower() for name, value in gtfs_realtime_pb2.Alert.Cause.items()
}

# Maps the protobuf Alert.Effect enum to a lowercase, human-scale name.
_EFFECT_NAMES: dict[int, str] = {
    value: name.lower() for name, value in gtfs_realtime_pb2.Alert.Effect.items()
}


class GtfsRtError(SourceError):
    """Raised when a GTFS-RT feed cannot be fetched or decoded.

    Covers network failures, non-2xx responses, and payloads that are not
    valid GTFS-RT protobuf. Callers (MCP tools) are expected to catch this
    and turn it into a clean error message instead of letting the server
    crash.
    """


def _feed_ttl(settings: Settings, feed: FeedName) -> float:
    """Return the cache TTL, in seconds, appropriate for a given feed.

    Parameters
    ----------
    settings : Settings
        Runtime configuration carrying the two configured TTLs.
    feed : FeedName
        Feed identifier.

    Returns
    -------
    float
        :attr:`Settings.vehicles_ttl` for ``vehicles`` and ``trip_updates``,
        since both describe vehicles currently moving through the network,
        and :attr:`Settings.alerts_ttl` for ``alerts``, which change far less
        often.
    """
    if feed == "alerts":
        return settings.alerts_ttl
    return settings.vehicles_ttl


async def _fetch_bytes(settings: Settings, feed: FeedName) -> bytes:
    """Download the raw protobuf body of a GTFS-RT feed, through the cache.

    Parameters
    ----------
    settings : Settings
        Runtime configuration; :attr:`Settings.api_key` is sent as
        ``apiKey`` and :attr:`Settings.http_timeout` bounds the request.
    feed : FeedName
        Feed identifier.

    Returns
    -------
    bytes
        The raw ``FeedMessage`` payload. Raw bytes, rather than a parsed
        message, are what gets cached: protobuf messages are mutable, and
        caching bytes means every caller parses its own fresh copy instead
        of risking one caller's mutation leaking into another's.

    Raises
    ------
    GtfsRtError
        If the HTTP request fails or the response status is not successful.
    """
    path = _FEED_PATHS[feed]
    url = f"{MECATRAN_BASE}{path}"

    async def fetch() -> tuple[bytes, SourceQuality]:
        try:
            client = await get_shared_client()
            response = await upstream_get(
                client, url, source=f"gtfsrt:{feed}",
                params={"apiKey": settings.api_key}, timeout=settings.http_timeout
            )
            response.raise_for_status()
            message = gtfs_realtime_pb2.FeedMessage()
            try:
                message.ParseFromString(response.content)
            except DecodeError:
                raise GtfsRtError(f"gtfsrt:{feed}", "invalid_protobuf") from None
            if not message.IsInitialized():
                raise GtfsRtError(f"gtfsrt:{feed}", "invalid_protobuf")
            try:
                observed_at = (
                    datetime.fromtimestamp(message.header.timestamp, UTC)
                    if message.header.HasField("timestamp") else None
                )
            except (ValueError, OverflowError, OSError):
                raise GtfsRtError(f"gtfsrt:{feed}", "invalid_timestamp") from None
            quality = record_source(
                f"gtfsrt:{feed}", observed_at=observed_at, empty=not message.entity,
                stale_after_seconds=300 if feed == "alerts" else 120,
            )
            return response.content, quality
        except httpx.HTTPError as exc:
            error = GtfsRtError(f"gtfsrt:{feed}", *http_failure(exc))
            record_source(error.source, unavailable=True, detail=str(error))
            raise error from None
        except GtfsRtError as exc:
            record_source(exc.source, unavailable=True, detail=str(exc))
            raise

    raw, quality = await _cache.get_or_set(
        f"gtfsrt:{feed}:{settings.api_key}", _feed_ttl(settings, feed), fetch
    )
    publish_source(quality)
    return raw


async def _fetch_feed_message(
    settings: Settings, feed: FeedName
) -> gtfs_realtime_pb2.FeedMessage:
    """Fetch and parse a GTFS-RT feed into a protobuf ``FeedMessage``.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    feed : FeedName
        Feed identifier.

    Returns
    -------
    google.transit.gtfs_realtime_pb2.FeedMessage
        The parsed message.

    Raises
    ------
    GtfsRtError
        If the bytes cannot be fetched (see :func:`_fetch_bytes`) or do not
        decode as valid GTFS-RT protobuf.
    """
    raw = await _fetch_bytes(settings, feed)
    message = gtfs_realtime_pb2.FeedMessage()
    try:
        message.ParseFromString(raw)
    except DecodeError:
        raise GtfsRtError(f"gtfsrt:{feed}", "invalid_protobuf") from None
    return message


def _entity_translation(translated_string: gtfs_realtime_pb2.TranslatedString) -> str | None:
    """Pick the French text out of a GTFS-RT ``TranslatedString``.

    Parameters
    ----------
    translated_string : google.transit.gtfs_realtime_pb2.TranslatedString
        A field such as ``Alert.header_text``, holding one translation per
        language.

    Returns
    -------
    str or None
        The ``fr`` translation when present (Bordeaux only ever publishes
        French, confirmed live), otherwise the first translation available,
        or ``None`` if the field carries no translation at all.
    """
    translations = translated_string.translation
    if not translations:
        return None
    for translation in translations:
        if translation.language == "fr":
            return translation.text
    return translations[0].text


async def vehicle_positions(
    settings: Settings,
    line: str | None = None,
    bbox: tuple[float, float, float, float] | None = None,
    route_names: dict[str, str] | None = None,
    stop_names: dict[str, str] | None = None,
) -> list[VehiclePosition]:
    """Return the live position of every vehicle currently in service.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    line : str, optional
        Short line name to filter on (``"B"``, ``"11"``), matched
        case-insensitively. Only effective when ``route_names`` resolves the
        vehicle's GTFS route_id to that short name; without ``route_names``,
        matching falls back to the raw route_id, so filtering by a name like
        ``"B"`` returns nothing while filtering by the raw id (``"60"``)
        still works.
    bbox : tuple of (float, float, float, float), optional
        ``(min_lon, min_lat, max_lon, max_lat)`` bounding box; vehicles
        outside it are dropped.
    route_names : dict of str to str, optional
        Maps GTFS route_id to a human-readable line name. Without it,
        :attr:`VehiclePosition.line_name` falls back to the raw route_id.
    stop_names : dict of str to str, optional
        Maps GTFS stop_id to a human-readable stop name. Without it,
        :attr:`VehiclePosition.current_stop` falls back to the raw stop_id.

    Returns
    -------
    list of VehiclePosition
        One entry per vehicle entity carrying a position, in feed order.

    Raises
    ------
    GtfsRtError
        If the feed cannot be fetched or decoded.
    """
    message = await _fetch_feed_message(settings, "vehicles")

    positions: list[VehiclePosition] = []
    for entity in message.entity:
        if not entity.HasField("vehicle") or not entity.vehicle.HasField("position"):
            continue
        vehicle = entity.vehicle
        position = vehicle.position

        route_id = vehicle.trip.route_id or None
        line_name = (route_names.get(route_id, route_id) if route_names else route_id) if (
            route_id
        ) else None

        if line is not None and (line_name is None or line_name.lower() != line.lower()):
            continue

        lat, lon = position.latitude, position.longitude
        if bbox is not None:
            min_lon, min_lat, max_lon, max_lat = bbox
            if not (min_lon <= lon <= max_lon and min_lat <= lat <= max_lat):
                continue

        stop_id = vehicle.stop_id or None
        current_stop = (
            (stop_names.get(stop_id, stop_id) if stop_names else stop_id) if stop_id else None
        )

        positions.append(
            VehiclePosition(
                vehicle_id=vehicle.vehicle.id or entity.id,
                label=vehicle.vehicle.label or None,
                line_name=line_name,
                line_id=route_id,
                destination=None,
                lat=lat,
                lon=lon,
                bearing=position.bearing if position.HasField("bearing") else None,
                # The feed reports speed in metres per second; convert to
                # the km/h a passenger actually thinks in.
                speed_kmh=(position.speed * 3.6) if position.HasField("speed") else None,
                status=_STOP_STATUS_NAMES.get(vehicle.current_status),
                current_stop=current_stop,
                next_stop=None,
                timestamp=(
                    datetime.fromtimestamp(vehicle.timestamp, tz=UTC)
                    if vehicle.timestamp
                    else None
                ),
            )
        )

    quality = source_status("gtfsrt:vehicles")
    return QualityList(positions, quality=quality) if quality else positions


async def service_alerts(
    settings: Settings,
    line: str | None = None,
    route_names: dict[str, str] | None = None,
    active_only: bool = True,
) -> list[ServiceAlert]:
    """Return published service disruptions.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    line : str, optional
        Short line name to filter on (``"B"``, ``"11"``), matched
        case-insensitively against any of the alert's resolved line names.
        Like :func:`vehicle_positions`, this only matches short names when
        ``route_names`` is supplied; otherwise it matches raw route_ids.
    route_names : dict of str to str, optional
        Maps GTFS route_id to a human-readable line name, used to populate
        :attr:`ServiceAlert.line_names`. Without it, line names fall back to
        the raw route_ids.
    active_only : bool, default=True
        When ``True``, drop alerts whose ``active_period`` list is non-empty
        and does not currently include ``now``. An alert with no
        ``active_period`` at all is always considered active, per the
        GTFS-RT specification.

    Returns
    -------
    list of ServiceAlert
        Disruptions with French text extracted from their
        ``TranslatedString`` fields. Every alert observed live scopes to
        lines only (``informed_entity`` never carries a ``stop_id`` in
        practice), so this only filters by line; stop-level filtering is
        layered on top by callers, in :mod:`infotbm_mcp.server`, using the
        ``stop_id`` this still records on :attr:`ServiceAlert.stop_ids`
        plus the routes serving that stop.

    Raises
    ------
    GtfsRtError
        If the feed cannot be fetched or decoded.
    """
    message = await _fetch_feed_message(settings, "alerts")
    now = datetime.now(tz=UTC)

    alerts: list[ServiceAlert] = []
    for entity in message.entity:
        if not entity.HasField("alert"):
            continue
        alert = entity.alert

        if active_only and alert.active_period and not _is_active(alert, now):
            continue

        route_ids = [ie.route_id for ie in alert.informed_entity if ie.route_id]
        line_names = [route_names.get(rid, rid) if route_names else rid for rid in route_ids]
        stop_ids = [ie.stop_id for ie in alert.informed_entity if ie.stop_id]

        if line is not None and not any(name.lower() == line.lower() for name in line_names):
            continue

        starts_at, ends_at = _active_period_bounds(alert)

        alerts.append(
            ServiceAlert(
                id=entity.id,
                header=_entity_translation(alert.header_text) or "",
                description=_entity_translation(alert.description_text),
                effect=_EFFECT_NAMES.get(alert.effect),
                cause=_CAUSE_NAMES.get(alert.cause),
                line_ids=route_ids,
                line_names=line_names,
                stop_ids=stop_ids,
                starts_at=starts_at,
                ends_at=ends_at,
                url=_entity_translation(alert.url),
            )
        )

    quality = source_status("gtfsrt:alerts")
    return QualityList(alerts, quality=quality) if quality else alerts


def _is_active(alert: gtfs_realtime_pb2.Alert, now: datetime) -> bool:
    """Check whether ``now`` falls inside any of an alert's active periods.

    Parameters
    ----------
    alert : google.transit.gtfs_realtime_pb2.Alert
        The alert to check; assumed to have at least one ``active_period``.
    now : datetime
        Timezone-aware timestamp to test.

    Returns
    -------
    bool
        ``True`` if any period covers ``now``. A period with no ``start`` is
        open-ended in the past and one with no ``end`` is open-ended in the
        future, per the GTFS-RT specification.
    """
    now_ts = now.timestamp()
    for period in alert.active_period:
        start_ok = not period.HasField("start") or period.start <= now_ts
        end_ok = not period.HasField("end") or now_ts <= period.end
        if start_ok and end_ok:
            return True
    return False


def _active_period_bounds(
    alert: gtfs_realtime_pb2.Alert,
) -> tuple[datetime | None, datetime | None]:
    """Return the overall start and end of an alert's active periods.

    Parameters
    ----------
    alert : google.transit.gtfs_realtime_pb2.Alert
        The alert to summarise.

    Returns
    -------
    tuple of (datetime or None, datetime or None)
        The earliest ``start`` and latest ``end`` across all periods, or
        ``None`` for either bound that is absent or open-ended.
    """
    if not alert.active_period:
        return None, None

    starts = [p.start for p in alert.active_period if p.HasField("start")]
    ends = [p.end for p in alert.active_period if p.HasField("end")]

    starts_at = datetime.fromtimestamp(min(starts), tz=UTC) if starts else None
    ends_at = datetime.fromtimestamp(max(ends), tz=UTC) if ends else None
    return starts_at, ends_at


async def trip_updates(settings: Settings) -> dict[str, int]:
    """Return the current delay, in seconds, for each trip with a prediction.

    Kept deliberately simple: for every trip, this reads the delay of the
    first ``StopTimeUpdate`` that carries one (checking arrival before
    departure), rather than aggregating across a trip's whole remaining
    stop sequence. A trip's delay is typically stable or slowly changing
    across its stops, so the first available figure is a fair summary; a
    caller wanting the delay at one particular stop should read
    ``stop_time_update`` directly instead of using this helper.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.

    Returns
    -------
    dict of str to int
        Mapping from trip_id to delay in seconds (positive means late).
        Trips with no delay information anywhere in their stop_time_update
        list are omitted.

    Raises
    ------
    GtfsRtError
        If the feed cannot be fetched or decoded.
    """
    message = await _fetch_feed_message(settings, "trip_updates")

    delays: dict[str, int] = {}
    for entity in message.entity:
        if not entity.HasField("trip_update"):
            continue
        update = entity.trip_update
        trip_id = update.trip.trip_id
        if not trip_id:
            continue

        for stop_update in update.stop_time_update:
            if stop_update.HasField("arrival") and stop_update.arrival.HasField("delay"):
                delays[trip_id] = stop_update.arrival.delay
                break
            if stop_update.HasField("departure") and stop_update.departure.HasField("delay"):
                delays[trip_id] = stop_update.departure.delay
                break

    return delays


@dataclass(frozen=True)
class StopDelay:
    """A stop prediction or explicitly labelled trip-level delay estimate."""

    delay_seconds: int
    is_estimate: bool = False


@dataclass
class StopTripUpdates:
    """Index realtime delay predictions by trip and stop identifier or sequence."""

    by_stop: dict[tuple[str, str], int] = field(default_factory=dict)
    by_sequence: dict[tuple[str, int], int] = field(default_factory=dict)
    by_trip: dict[str, int] = field(default_factory=dict)
    quality: SourceQuality | None = None

    def for_stop(
        self, trip_id: str, stop_id: str | None = None, stop_sequence: int | None = None
    ) -> StopDelay | None:
        """Prefer the exact stop update, falling back to a labelled trip estimate."""
        if stop_sequence is not None and (trip_id, stop_sequence) in self.by_sequence:
            return StopDelay(self.by_sequence[trip_id, stop_sequence])
        if stop_id is not None and (trip_id, stop_id) in self.by_stop:
            return StopDelay(self.by_stop[trip_id, stop_id])
        if trip_id in self.by_trip:
            return StopDelay(self.by_trip[trip_id], is_estimate=True)
        return None


async def stop_trip_updates(settings: Settings) -> StopTripUpdates:
    """Fetch an indexed stop-specific complement to the legacy trip summary.

    Departure predictions take precedence over arrival predictions for a stop.
    The trip fallback retains the legacy first arrival/departure summary and is
    marked as an estimate whenever the requested stop has no own prediction.
    """
    message = await _fetch_feed_message(settings, "trip_updates")
    result = StopTripUpdates(quality=source_status("gtfsrt:trip_updates"))
    for entity in message.entity:
        if not entity.HasField("trip_update") or not entity.trip_update.trip.trip_id:
            continue
        trip = entity.trip_update
        trip_id = trip.trip.trip_id
        for update in trip.stop_time_update:
            arrival = (
                update.arrival.delay
                if update.HasField("arrival") and update.arrival.HasField("delay") else None
            )
            departure = (
                update.departure.delay
                if update.HasField("departure") and update.departure.HasField("delay") else None
            )
            delay = departure if departure is not None else arrival
            if delay is None:
                continue
            result.by_trip.setdefault(trip_id, arrival if arrival is not None else delay)
            if update.stop_id:
                result.by_stop[trip_id, update.stop_id] = delay
            if update.HasField("stop_sequence"):
                result.by_sequence[trip_id, update.stop_sequence] = delay
    return result


async def feed_health(settings: Settings, feed: FeedName) -> FeedHealth:
    """Report the freshness of one GTFS-RT feed, for the ``feed_status`` tool.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    feed : FeedName
        Feed identifier: ``"vehicles"``, ``"trip_updates"`` or ``"alerts"``.

    Returns
    -------
    FeedHealth
        ``available=True`` with the header timestamp, its age in seconds and
        the entity count when the feed could be fetched and decoded;
        ``available=False`` with a ``detail`` message otherwise. This never
        raises: a broken feed is reported, not propagated, since
        ``feed_status`` needs to describe every feed even when one is down.
    """
    try:
        message = await _fetch_feed_message(settings, feed)
    except GtfsRtError as exc:
        return FeedHealth(name=feed, available=False, detail=str(exc))

    last_updated = (
        datetime.fromtimestamp(message.header.timestamp, tz=UTC)
        if message.header.HasField("timestamp")
        else None
    )
    age_seconds = (
        (datetime.now(tz=UTC) - last_updated).total_seconds() if last_updated is not None else None
    )

    return FeedHealth(
        name=feed,
        available=True,
        last_updated=last_updated,
        age_seconds=age_seconds,
        entity_count=len(message.entity),
    )
