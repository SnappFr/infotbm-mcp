"""FastMCP server exposing the TBM network of Bordeaux Métropole.

Tools are deliberately thin: they resolve what the caller meant, delegate to a
source module, and hand the result to :mod:`infotbm_mcp.formatting`. Every tool
returns text rather than JSON, which costs roughly a third of the tokens and
reads back verbatim.

Two design choices are worth knowing before reading further:

- The GTFS cache is built lazily. The server starts instantly and the first
  tool needing static data triggers the download and import, which takes about
  half a minute once. Nothing blocks startup.
- Stop arguments accept a name as readily as an identifier. Nobody asks for
  departures at "4970", they ask for Quinconces, so every stop argument goes
  through :func:`_resolve_group`.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import os
import re
import signal
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic
from typing import Annotated

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field
from sqlalchemy import Engine, create_engine, select
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import __version__
from .cache import aclose_shared_client
from .config import Settings, load_settings, setup_logging
from .db import loader, schema
from .formatting import (
    PARIS,
    format_alert_summary,
    format_alerts,
    format_bike_stations,
    format_departures,
    format_feed_status,
    format_itineraries,
    format_line_stops,
    format_lines,
    format_park_and_ride,
    format_stops,
    format_timetable,
    format_vehicles,
)
from .models import (
    Departure,
    FeedHealth,
    FeedStatus,
    ServiceAlert,
    TransportMode,
    VehiclePosition,
    gtfs_text,
)
from .prompts import register_prompts
from .resolve import StopGroup, mode_lookup, stop_group
from .sources import bm_opendata, gtfs_rt, gtfs_static, planner, saeiv, siri

logger = setup_logging()


@asynccontextmanager
async def _lifespan(server: FastMCP) -> AsyncIterator[dict]:
    """Close the shared HTTP client when the server stops.

    Parameters
    ----------
    server : FastMCP
        The server being run; unused, but part of FastMCP's lifespan contract.

    Yields
    ------
    dict
        An empty lifespan context, as FastMCP's default lifespan yields.
    """
    try:
        yield {}
    finally:
        # The client's pooled connections belong to the server's loop, so
        # they are closed on it rather than left to the garbage collector.
        await aclose_shared_client()


mcp = FastMCP(
    name="infotbm",
    lifespan=_lifespan,
    instructions=(
        "Public transport for Bordeaux Métropole (TBM network: tram, bus and "
        "BatCub boats). Use find_stop first when the user names a place, then "
        "next_departures for real-time information or timetable for scheduled "
        "times. All times are Europe/Paris."
    ),
)

# Prompts live in their own module because they are plain text templates with
# no wiring of their own; keeping them here would double the length of the
# file for no benefit.
register_prompts(mcp)

# Path the auth middleware below always lets through, so an orchestrator's
# liveness probe never needs the bearer token.
_HEALTH_PATH = "/health"


@mcp.custom_route(_HEALTH_PATH, methods=["GET"], include_in_schema=False)
async def _health(_request: Request) -> Response:
    """Answer a liveness probe without touching the GTFS cache or the network.

    Deliberately cheap: it must stay accurate even while the database is
    mid-import or an upstream feed is down, so it reports only that the
    process itself is alive and answering HTTP.

    Parameters
    ----------
    _request : Request
        The incoming health-check request; unused.

    Returns
    -------
    Response
        ``200`` with ``{"status": "ok", "version": ...}``, always.
    """
    return JSONResponse({"status": "ok", "version": __version__})


class _BearerAuthMiddleware(BaseHTTPMiddleware):
    """Require ``Authorization: Bearer <token>`` on every request but health.

    A small ASGI middleware rather than a :class:`fastmcp.server.auth.TokenVerifier`:
    the latter wires up OAuth-style protected-resource metadata this server has
    no use for (there is one static token, not a token issuer), so it would add
    machinery without adding safety. Comparison uses :func:`hmac.compare_digest`
    so a timing attack cannot narrow the token down a character at a time.
    """

    def __init__(self, app, token: str) -> None:
        """Store the expected token.

        Parameters
        ----------
        app : ASGIApp
            The application this middleware wraps.
        token : str
            The bearer token every request but ``/health`` must present.
        """
        super().__init__(app)
        self._token = token

    async def dispatch(self, request: Request, call_next):
        """Reject a request lacking a matching bearer token.

        Parameters
        ----------
        request : Request
            The incoming request.
        call_next : Callable
            Starlette's continuation to the next handler.

        Returns
        -------
        Response
            ``401`` on a missing or wrong token, otherwise the wrapped app's
            own response.
        """
        if request.url.path == _HEALTH_PATH:
            return await call_next(request)
        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(credential, self._token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


def _http_middleware(settings: Settings) -> list[Middleware] | None:
    """Build the HTTP transport's middleware stack from settings.

    Parameters
    ----------
    settings : Settings
        Runtime configuration; only ``http_token`` matters here.

    Returns
    -------
    list of Middleware or None
        A single bearer-auth middleware when ``http_token`` is set, otherwise
        ``None`` so ``mcp.run``/``mcp.http_app`` keep their own default (no
        middleware at all).
    """
    if not settings.http_token:
        return None
    return [Middleware(_BearerAuthMiddleware, token=settings.http_token)]


def _is_loopback(host: str) -> bool:
    """Tell whether an HTTP bind address is reachable only from this machine.

    Parameters
    ----------
    host : str
        The interface passed to ``--host``/``INFOTBM_HOST``.

    Returns
    -------
    bool
        True for ``127.0.0.1``, ``::1`` or ``localhost``; False for anything
        else, including ``0.0.0.0`` and ``::``, which bind every interface.
    """
    return host in {"127.0.0.1", "::1", "localhost"}


def _annotations(title: str) -> ToolAnnotations:
    """Build the MCP annotations shared by every tool in this module.

    Every tool here only reads: none writes to the GTFS cache, SIRI, GTFS-RT
    or the Bordeaux Métropole open-data layers, so
    ``readOnlyHint``/``destructiveHint``/``idempotentHint`` are the same for
    every tool and only ``title`` varies. ``openWorldHint`` is fixed ``True``
    too: the real-time tools (next_departures, vehicle_positions,
    service_alerts, feed_status, bike_stations, park_and_ride) call live
    upstream feeds directly, and the GTFS-backed ones (find_stop, list_lines,
    line_stops, timetable, plan_trip) go through :func:`get_engine`, which can itself
    trigger a fresh HTTP download of the static feed from Mecatran. Every
    tool can therefore reach outside this process, so none is a closed-world
    tool.

    Parameters
    ----------
    title : str
        Short human-facing name shown instead of the Python function name.

    Returns
    -------
    ToolAnnotations
        Annotations to pass as ``@mcp.tool(annotations=...)``.
    """
    return ToolAnnotations(
        title=title,
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )

_settings: Settings | None = None
_engine: Engine | None = None
_engine_lock = asyncio.Lock()
# Monotonic deadline before which get_engine() skips the GTFS freshness check.
# None means "never checked in this process", so the first call always checks.
_next_check_at: float | None = None
# How soon a freshness check that could not reach Mecatran is retried. Short,
# because such a check proved nothing, but not zero, so an outage does not add
# a full http_timeout to every tool call either.
_UNVERIFIED_RETRY_S = 60.0
# GTFS service days run past midnight (this feed writes night runs as 24:xx
# up to 30:09:00), so at 00:30 the trams still running belong to yesterday's
# timetable. 04:00 is the usual transit-day boundary: the network is quietest
# then, and a caller wanting a later night run can still pass the date.
_SERVICE_DAY_ROLLOVER_HOUR = 4
# A departure scheduled a moment ago may well still be at the platform, and
# the board would rather show it as "now" than hide a tram the rider can see.
_FALLBACK_GRACE = timedelta(minutes=1)
_name_cache: tuple[dict[str, str], dict[str, str]] | None = None
_mode_cache: tuple[dict[str, TransportMode], dict[str, TransportMode]] | None = None
# feed_meta.imported_at as seen at the last freshness check. With several
# instances sharing one database, only the one that rebuilt gets ImportStats
# back; the others notice the rebuild through this timestamp moving.
_last_imported_at: datetime | None = None


def _unknown_line(line: str) -> str:
    """Return the guidance given when a line filter matches no route.

    Parameters
    ----------
    line : str
        The line reference the caller gave.

    Returns
    -------
    str
        One sentence pointing at ``list_lines``, shared by every tool taking a
        line so the wording cannot drift between them.
    """
    return f"No line matches {line!r}. Try list_lines to see what exists."


def get_settings() -> Settings:
    """Return the process-wide settings, loading them on first use.

    Returns
    -------
    Settings
        Configuration read from the environment.
    """
    global _settings
    if _settings is None:
        _settings = load_settings()
    return _settings


def _feed_imported_at(engine: Engine) -> datetime | None:
    """Read when the GTFS cache was last imported, by whichever instance.

    Parameters
    ----------
    engine : Engine
        Database holding the imported GTFS cache.

    Returns
    -------
    datetime or None
        ``feed_meta.imported_at``, or None before the first import.
    """
    with engine.connect() as conn:
        return conn.execute(
            select(schema.feed_meta.c.imported_at).where(schema.feed_meta.c.id == 1)
        ).scalar()


def _check_feed(
    engine: Engine, settings: Settings
) -> tuple[loader.ImportStats | None, datetime | None]:
    """Run the freshness check, then read the import timestamp it left.

    Both are blocking database work, so they share one worker thread.

    Parameters
    ----------
    engine : Engine
        Database holding the imported GTFS cache.
    settings : Settings
        Runtime configuration.

    Returns
    -------
    tuple of (ImportStats or None, datetime or None)
        What :func:`loader.ensure_ready` returned, and
        ``feed_meta.imported_at`` afterwards.
    """
    stats = loader.ensure_ready(engine, settings)
    return stats, _feed_imported_at(engine)


async def get_engine() -> Engine:
    """Return the database engine, importing the GTFS feed if needed.

    The import is guarded by a lock so two concurrent tool calls on a cold
    cache do not both download twenty megabytes. The freshness check itself
    (an HTTP HEAD to Mecatran) runs at most once per
    ``Settings.gtfs_check_interval``: the feed changes about once a day, and
    paying a round trip on every tool call bought nothing. A check that could
    not reach Mecatran, or that lost the build lock to another instance,
    counts for one minute only, and one that raised (a failed import) does
    not count at all, so both are retried on a later call. The route and mode
    memos are dropped whenever ``feed_meta.imported_at`` moved, whichever
    instance performed the rebuild.

    Returns
    -------
    Engine
        A ready SQLAlchemy engine whose GTFS tables are populated.
    """
    global _engine, _next_check_at, _last_imported_at, _name_cache, _mode_cache
    settings = get_settings()
    async with _engine_lock:
        if _engine is None:
            _engine = create_engine(settings.database_url, future=True)
        started = monotonic()
        if _next_check_at is not None and started < _next_check_at:
            return _engine
        # ensure_ready is synchronous and occasionally slow (download plus
        # import), so it runs in a worker thread to keep the event loop free.
        stats, imported_at = await asyncio.to_thread(_check_feed, _engine, settings)
        if stats is not None:
            logger.info("GTFS cache rebuilt: %s", stats)
        # Keyed on the shared timestamp, not on stats: another instance may
        # have rebuilt the tables under us, and our memos would otherwise
        # serve its predecessor's route names until this process restarts.
        if stats is not None or imported_at != _last_imported_at:
            _name_cache = None
            _mode_cache = None
            _last_imported_at = imported_at
        interval = settings.gtfs_check_interval
        if not loader.freshness_verified:
            interval = min(interval, _UNVERIFIED_RETRY_S)
        _next_check_at = started + interval
    return _engine


async def _name_maps() -> tuple[dict[str, str], dict[str, str]]:
    """Return lookup tables resolving route and stop identifiers to names.

    The real-time feeds speak in identifiers only. These maps let the tools
    print "Tram B towards Pessac" instead of "route 60, stop 4970".

    Returns
    -------
    tuple of dict
        ``(route_id -> short name, stop_id -> stop name)``.
    """
    global _name_cache
    if _name_cache is not None:
        return _name_cache
    engine = await get_engine()

    def _load() -> tuple[dict[str, str], dict[str, str]]:
        with engine.connect() as conn:
            routes = {
                row.route_id: row.route_short_name or row.route_id
                for row in conn.execute(
                    select(schema.routes.c.route_id, schema.routes.c.route_short_name)
                )
            }
            stops = {
                row.stop_id: row.stop_name
                for row in conn.execute(select(schema.stops.c.stop_id, schema.stops.c.stop_name))
            }
        return routes, stops

    _name_cache = await asyncio.to_thread(_load)
    return _name_cache


async def _resolve_group(reference: str) -> StopGroup | None:
    """Turn whatever the caller wrote into the platforms a passenger means.

    Parameters
    ----------
    reference : str
        A GTFS stop_id, a stop code, or a stop name such as "Quinconces".

    Returns
    -------
    StopGroup or None
        The matching platforms, busiest first, or None when nothing matches.
    """
    engine = await get_engine()
    return await asyncio.to_thread(stop_group, engine, reference)


async def _modes() -> tuple[dict[str, TransportMode], dict[str, TransportMode]]:
    """Return the route-to-mode lookups, built once per cache generation.

    Returns
    -------
    tuple of dict
        ``(route_id -> mode, line name -> mode)``.
    """
    global _mode_cache
    if _mode_cache is None:
        engine = await get_engine()
        _mode_cache = await asyncio.to_thread(mode_lookup, engine)
    return _mode_cache


def _apply_mode(item: Departure | VehiclePosition, by_id, by_name) -> None:
    """Fill in the mode of transport on a real-time item, in place.

    The real-time feeds name a line without saying what kind of vehicle runs
    it, so "B" would print as "Line B" rather than "Tram B".

    Parameters
    ----------
    item : Departure or VehiclePosition
        Item to annotate.
    by_id, by_name : dict
        Lookups from :func:`infotbm_mcp.resolve.mode_lookup`.
    """
    if item.mode is not TransportMode.UNKNOWN:
        return
    mode = by_id.get(item.line_id or "")
    if mode is None and item.line_name:
        mode = by_name.get(item.line_name.lower())
    if mode is not None:
        item.mode = mode


def _departure_key(departure: Departure) -> tuple:
    """Build a sort and deduplication key for a departure.

    Parameters
    ----------
    departure : Departure
        The departure to key.

    Returns
    -------
    tuple
        Sortable by time, with a far-future sentinel for undated entries so
        they sink to the bottom instead of raising on comparison.
    """
    moment = departure.expected or departure.scheduled
    return (
        # UTC, not PARIS: the sentinel is only ever compared, and a UTC max
        # never needs an offset shift that could overflow.
        moment or datetime.max.replace(tzinfo=UTC),
        departure.line_name,
        departure.destination or "",
    )


def _matches_direction(destination: str | None, wanted: str | None) -> bool:
    """Tell whether a destination matches what the caller asked for.

    Matching is a case-insensitive substring test, because people name a
    terminus loosely: "Pessac" should match "Pessac Centre", and typing the
    full headsign should not be required.

    Parameters
    ----------
    destination : str or None
        Headsign of the departure.
    wanted : str or None
        Direction the caller asked for. None matches everything.

    Returns
    -------
    bool
        True when the departure should be kept.
    """
    if not wanted:
        return True
    return bool(destination) and wanted.casefold() in destination.casefold()


def _filter_alerts_by_stop(
    alerts: list[ServiceAlert], group: StopGroup, route_ids: set[str]
) -> list[ServiceAlert]:
    """Keep the alerts that plausibly affect one stop group.

    An alert matches when it names one of the group's platforms or their
    parent station directly (rare in practice; see
    :mod:`infotbm_mcp.sources.gtfs_rt`), or when it names a route serving the
    group. TBM alerts are documented to always scope to a line, never a stop,
    so the route check is what actually does the work.

    Parameters
    ----------
    alerts : list of ServiceAlert
        Alerts already resolved (and, when a line filter was given, already
        narrowed to it).
    group : StopGroup
        Platforms the caller means by "this stop".
    route_ids : set of str
        route_id values serving `group`, from
        :func:`infotbm_mcp.sources.gtfs_static.routes_serving_stops`.

    Returns
    -------
    list of ServiceAlert
        The alerts affecting this stop group.
    """
    stop_ids = set(group.ids) | {s.parent_station for s in group.stops if s.parent_station}
    return [
        alert
        for alert in alerts
        if (set(alert.stop_ids) & stop_ids) or (set(alert.line_ids) & route_ids)
    ]


async def _stop_alerts(
    settings: Settings, group: StopGroup, line: str | None
) -> list[ServiceAlert]:
    """Fetch the alerts affecting one stop group, never raising.

    Feeds the "Alerts" section ``next_departures`` appends to its board. An
    alerts outage must never break that board, unlike ``service_alerts``
    (which reports a feed outage explicitly, since there a caller asked for
    alerts specifically), so every failure here -- the alerts feed itself, or
    resolving which routes serve the stop -- degrades to an empty list,
    logged as a warning, mirroring the `saeiv` enrichment convention.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    group : StopGroup
        Platforms to fetch alerts for.
    line : str or None
        Optional line filter, ANDed with the stop scope.

    Returns
    -------
    list of ServiceAlert
        The matching alerts, or an empty list on any failure (feed outage or
        GTFS cache unavailable), each logged as a warning.
    """
    try:
        route_names, _ = await _name_maps()
        alerts = await gtfs_rt.service_alerts(settings, line=line, route_names=route_names)
    except gtfs_rt.GtfsRtError as exc:
        logger.warning("Alert feed unavailable for stop %s: %s", group.name, exc)
        return []
    try:
        engine = await get_engine()
        route_ids = await asyncio.to_thread(gtfs_static.routes_serving_stops, engine, group.ids)
    except Exception as exc:  # noqa: BLE001 - alerts must never break the caller
        logger.warning("Could not resolve routes for stop %s: %s", group.name, exc)
        route_ids = set()
    return _filter_alerts_by_stop(alerts, group, route_ids)


def _timetable_for_group(engine, group: StopGroup, day, line, direction=None):
    """Merge the scheduled departures of every platform of a stop.

    Parameters
    ----------
    engine : Engine
        Database holding the imported GTFS cache.
    group : StopGroup
        Platforms to combine.
    day : datetime.date
        Service date.
    line : str or None
        Optional line filter.
    direction : str or None
        Optional terminus filter, matched as a substring of the headsign.

    Returns
    -------
    list of ScheduledDeparture
        The whole day, ordered by time. GTFS times beyond 24:00:00 sort
        correctly as text, which is exactly why they are kept as written.
        Callers slice it themselves: one query then serves the listing and
        the first/last summary alike.

    Raises
    ------
    gtfs_static.UnknownLineError
        When `line` matches no route.
    """
    merged = [
        entry
        for entry in gtfs_static.timetable(engine, group.ids, day, line, None)
        if _matches_direction(entry.destination, direction)
    ]
    merged.sort(key=lambda entry: (entry.departure_time, entry.line_name))
    return merged


def _current_service_day(now: datetime) -> date:
    """Return the GTFS service date a passenger means by "today".

    Parameters
    ----------
    now : datetime
        Current Europe/Paris time.

    Returns
    -------
    datetime.date
        The calendar date, or the previous one before
        ``_SERVICE_DAY_ROLLOVER_HOUR``, when the night service still running
        is listed under yesterday's service date.
    """
    if now.hour < _SERVICE_DAY_ROLLOVER_HOUR:
        return now.date() - timedelta(days=1)
    return now.date()


def _gtfs_instant(service_day: date, gtfs_time: str) -> datetime:
    """Turn a GTFS time on a service date into an aware UTC instant.

    GTFS measures stop times from "noon minus 12 h" of the service date, not
    from midnight: the two only differ on the two DST days, where counting
    from midnight would land an hour off (or on a wall-clock time that does
    not exist). Going through UTC keeps the arithmetic in elapsed time, and
    handles hours beyond 24 (night runs, up to 30:09:00 here) for free.

    Parameters
    ----------
    service_day : datetime.date
        Service date the time belongs to.
    gtfs_time : str
        ``HH:MM:SS`` as written in the feed, hours possibly 24 or more.

    Returns
    -------
    datetime
        The departure instant, expressed in UTC. Two Europe/Paris datetimes
        share one tzinfo, so Python compares and adds them by wall clock and
        ignores ``fold``: around the autumn change 02:50 CEST would sort
        after 02:30 CET. Callers compare and add in UTC, and formatting
        converts to local time only for display.
    """
    hours, minutes, seconds = (int(part) for part in gtfs_time.split(":"))
    noon = datetime.combine(service_day, time(12), tzinfo=PARIS)
    origin = noon.astimezone(UTC) - timedelta(hours=12)
    elapsed = timedelta(hours=hours, minutes=minutes, seconds=seconds)
    return origin + elapsed


# "8:30", "08:30", "08:30:00", or the French "8h30". Hours up to 47 so that a
# caller already speaking GTFS ("24:30" for half past midnight) is understood.
_CLOCK_RE = re.compile(r"^\s*(\d{1,2})\s*[:hH]\s*(\d{2})(?::(\d{2}))?\s*$")


def _parse_clock(text: str) -> int | None:
    """Read a requested departure time as seconds into the service day.

    Parameters
    ----------
    text : str
        A clock time such as ``"08:30"``, ``"8h30"`` or ``"24:30:00"``.

    Returns
    -------
    int or None
        Seconds since the service day's origin, or None when unreadable. A
        time before ``_SERVICE_DAY_ROLLOVER_HOUR`` is moved past 24:00:
        "01:00" on a service day is the night after it, since the service
        day itself only starts at the rollover.
    """
    match = _CLOCK_RE.match(text)
    if match is None:
        return None
    hours, minutes, seconds = int(match[1]), int(match[2]), int(match[3] or 0)
    if hours > 47 or minutes > 59 or seconds > 59:
        return None
    if hours < _SERVICE_DAY_ROLLOVER_HOUR:
        hours += 24
    return hours * 3600 + minutes * 60 + seconds


def _seconds_into_service_day(service_day: date, now: datetime) -> int:
    """Measure how far into a service day an instant lies, as GTFS counts it.

    Parameters
    ----------
    service_day : datetime.date
        The service date.
    now : datetime
        Aware instant, any timezone.

    Returns
    -------
    int
        Seconds since the service day's origin (see :func:`_gtfs_instant`),
        so 00:30 the next morning comes out as 24:30, the way the feed writes
        night runs. Negative when `now` precedes the service day.
    """
    origin = _gtfs_instant(service_day, "00:00:00")
    return int((now.astimezone(UTC) - origin).total_seconds())


def _upcoming_from_schedule(
    engine, group: StopGroup, now: datetime, line, direction, limit: int,
    delays: dict[str, int],
) -> list[Departure]:
    """Build a departure board from the timetable when real time is silent.

    Parameters
    ----------
    engine : Engine
        Database holding the imported GTFS cache.
    group : StopGroup
        Platforms to combine.
    now : datetime
        Current Europe/Paris time; only departures from about now are kept.
    line : str or None
        Optional line filter.
    direction : str or None
        Optional terminus filter, matched as a substring of the headsign.
    limit : int
        Maximum entries returned, applied after merging and sorting.
    delays : dict of str to int
        GTFS-RT delay in seconds per trip_id, possibly empty.

    Returns
    -------
    list of Departure
        Upcoming departures, soonest first. Entries carrying a GTFS-RT delay
        are marked real time; the others are flagged as scheduled only.

    Raises
    ------
    gtfs_static.UnknownLineError
        When `line` matches no route.
    """
    today = now.date()
    # Yesterday's service day still runs after midnight, as 24:xx times; only
    # that tail of it can still be ahead of us.
    candidates = [
        (_gtfs_instant(service_day, entry.departure_time), entry)
        for service_day, night_only in ((today - timedelta(days=1), True), (today, False))
        for entry in _timetable_for_group(engine, group, service_day, line, direction)
        if not night_only or entry.departure_time >= "24:00:00"
    ]
    candidates.sort(key=lambda pair: (pair[0], pair[1].line_name))

    # In UTC like every candidate: see _gtfs_instant for why local time lies.
    cutoff = now.astimezone(UTC) - _FALLBACK_GRACE
    claimed: set[str] = set()
    board: list[Departure] = []
    for scheduled, entry in candidates:
        # A trip_id runs every day its service does, but GTFS-RT only predicts
        # the run under way or about to start. The delay therefore goes to the
        # earliest run of that trip, never to tomorrow's. It is claimed even
        # when that run falls below the cutoff (an early-running trip, a run
        # that already left): otherwise the next day's run would inherit it.
        delay = delays.get(entry.trip_id) if entry.trip_id not in claimed else None
        if delay is not None:
            claimed.add(entry.trip_id)
        expected = scheduled + timedelta(seconds=delay) if delay is not None else None
        if (expected or scheduled) < cutoff:
            continue
        board.append(
            Departure(
                line_name=entry.line_name,
                line_id=entry.line_id,
                mode=entry.mode,
                destination=entry.destination,
                scheduled=scheduled,
                expected=expected,
                delay_seconds=delay,
                realtime=delay is not None,
            )
        )
    board.sort(key=_departure_key)
    return board[:limit]


@mcp.tool(annotations=_annotations("Find stop"))
async def find_stop(
    query: Annotated[
        str | None, Field(description="Stop name or code to search for, e.g. 'Quinconces'")
    ] = None,
    latitude: Annotated[float | None, Field(description="Latitude to search around")] = None,
    longitude: Annotated[float | None, Field(description="Longitude to search around")] = None,
    radius_m: Annotated[int, Field(description="Search radius in metres", ge=50, le=5000)] = 1000,
    limit: Annotated[int, Field(description="Maximum results", ge=1, le=50)] = 10,
) -> str:
    """Find a stop by name or code, or list the stops near a position.

    Start here when the user names a place: the identifiers this returns are
    what every other tool expects.
    """
    if not query and (latitude is None or longitude is None):
        return "Provide either a query, or both latitude and longitude."
    engine = await get_engine()
    stops = await asyncio.to_thread(
        gtfs_static.find_stops, engine, query, latitude, longitude, radius_m, limit
    )
    return format_stops(stops, query=query)


@mcp.tool(annotations=_annotations("Next departures"))
async def next_departures(
    stop: Annotated[str, Field(description="Stop name or GTFS stop id, e.g. 'Quinconces'")],
    line: Annotated[
        str | None, Field(description="Restrict to one line, e.g. 'B' or '11'")
    ] = None,
    direction: Annotated[
        str | None,
        Field(description="Restrict to one direction by terminus, e.g. 'Pessac'"),
    ] = None,
    limit: Annotated[int, Field(description="Maximum departures", ge=1, le=30)] = 10,
) -> str:
    """Give the next real-time departures at a stop.

    A named stop such as Quinconces covers several platforms, and the live
    feed answers per platform, so all of them are queried at once and merged.
    Falls back to the printed timetable when the live feed has nothing,
    listing what is still scheduled from now on (marked "scheduled only"),
    with GTFS-RT delays applied where that feed knows them. An "Alerts"
    section trails the board when a disruption affects this stop or the
    `line` filter given; an alerts outage never hides the board itself.
    """
    group = await _resolve_group(stop)
    if group is None:
        return f"No stop matches {stop!r}. Try find_stop to look it up."

    settings = get_settings()
    by_id, by_name = await _modes()

    async def one(stop_id: str) -> list[Departure]:
        """Fetch one platform, treating an outage as simply no departures."""
        try:
            return await siri.next_departures(settings, stop_id, line=line, limit=limit)
        except siri.SiriError as exc:
            logger.warning("SIRI unavailable for stop %s: %s", stop_id, exc)
            return []

    # Alerts are fetched alongside the SIRI calls, not after them: neither
    # depends on the other, and the alerts feed swallows its own failures
    # (see _stop_alerts), so it can never slow down or break the board.
    batches, alerts = await asyncio.gather(
        asyncio.gather(*(one(stop_id) for stop_id in group.ids)),
        _stop_alerts(settings, group, line),
    )
    alert_summary = format_alert_summary(alerts)

    # The same vehicle can be reported by two adjacent platforms of the same
    # station; keep one entry per line, destination and time.
    seen: set[tuple] = set()
    merged: list[Departure] = []
    for departure in sorted((d for batch in batches for d in batch), key=_departure_key):
        if not _matches_direction(departure.destination, direction):
            continue
        key = _departure_key(departure)
        if key in seen:
            continue
        seen.add(key)
        _apply_mode(departure, by_id, by_name)
        merged.append(departure)
        if len(merged) >= limit:
            break

    if merged:
        return (
            format_departures(merged, group.name, group.primary.id, platforms=len(group.stops))
            + alert_summary
        )

    # Nothing from SIRI: show what the timetable says is still to come rather
    # than an empty board. GTFS-RT trip updates are a separate feed that may
    # still know about delays, so they refine the schedule when available.
    engine = await get_engine()
    now = datetime.now(PARIS)
    try:
        delays = await gtfs_rt.trip_updates(settings)
    except gtfs_rt.GtfsRtError as exc:
        logger.warning("GTFS-RT trip updates unavailable: %s", exc)
        delays = {}
    try:
        upcoming = await asyncio.to_thread(
            _upcoming_from_schedule, engine, group, now, line, direction, limit, delays
        )
    except gtfs_static.UnknownLineError:
        return _unknown_line(line)
    return (
        format_departures(
            upcoming, group.name, group.primary.id, now=now, platforms=len(group.stops)
        )
        + alert_summary
    )


@mcp.tool(annotations=_annotations("List lines"))
async def list_lines(
    mode: Annotated[
        str | None, Field(description="Filter by mode: 'tram', 'bus' or 'boat'")
    ] = None,
) -> str:
    """List the lines of the network, grouped by mode of transport."""
    engine = await get_engine()
    parsed: TransportMode | None = None
    if mode:
        try:
            parsed = TransportMode(mode.lower())
        except ValueError:
            return f"Unknown mode {mode!r}. Use 'tram', 'bus' or 'boat'."
    lines = await asyncio.to_thread(gtfs_static.list_lines, engine, parsed)
    return format_lines(lines)


@mcp.tool(annotations=_annotations("Line stops"))
async def line_stops(
    line: Annotated[str, Field(description="Line short name or id, e.g. 'B' or '11'")],
    direction: Annotated[
        int | None, Field(description="GTFS direction_id, 0 or 1; omit for both", ge=0, le=1)
    ] = None,
) -> str:
    """List the stops served by a line, in order, for each direction."""
    engine = await get_engine()
    try:
        by_direction = await asyncio.to_thread(gtfs_static.line_stops, engine, line, direction)
    except gtfs_static.UnknownLineError:
        return _unknown_line(line)
    if not by_direction:
        return _unknown_line(line)

    all_lines = await asyncio.to_thread(gtfs_static.list_lines, engine, None)
    needle = line.casefold()
    described = next(
        (item for item in all_lines if needle in (item.id.casefold(), item.name.casefold())),
        None,
    )
    if described is None:
        return _unknown_line(line)

    # The source keys directions by GTFS direction_id, which means nothing to a
    # reader. Label each one by its terminus instead.
    labelled = {
        (stops[-1].name if stops else f"direction {direction_id}"): stops
        for direction_id, stops in sorted(by_direction.items())
    }
    return format_line_stops(described, labelled)


@mcp.tool(annotations=_annotations("Timetable"))
async def timetable(
    stop: Annotated[str, Field(description="Stop name or GTFS stop id")],
    service_date: Annotated[
        str | None,
        Field(
            description=(
                "Date as YYYY-MM-DD; defaults to the current service day: "
                "before 04:00 that is yesterday's date"
            )
        ),
    ] = None,
    line: Annotated[str | None, Field(description="Restrict to one line, e.g. 'B'")] = None,
    direction: Annotated[
        str | None,
        Field(description="Restrict to one direction by terminus, e.g. 'Pessac'"),
    ] = None,
    limit: Annotated[int, Field(description="Maximum entries listed", ge=1, le=200)] = 20,
) -> str:
    """Give the scheduled timetable at a stop, with the first and last departure.

    This answers questions like "what time is the last tram B towards Pessac
    on Sunday". It reads the printed timetable, not live data, so it works for
    any date the feed covers. Without a date it shows the current service
    day, which before 04:00 is still yesterday's: night runs after midnight
    belong to the previous day's timetable.
    """
    group = await _resolve_group(stop)
    if group is None:
        return f"No stop matches {stop!r}. Try find_stop to look it up."

    try:
        day = (
            date.fromisoformat(service_date)
            if service_date
            else _current_service_day(datetime.now(PARIS))
        )
    except ValueError:
        return f"Invalid date {service_date!r}. Use the YYYY-MM-DD format."

    engine = await get_engine()
    try:
        full_day = await asyncio.to_thread(
            _timetable_for_group, engine, group, day, line, direction
        )
    except gtfs_static.UnknownLineError:
        return _unknown_line(line)
    first = full_day[0] if full_day else None
    last = full_day[-1] if full_day else None
    return format_timetable(
        full_day[:limit], group.name, day.isoformat(), first=first, last=last
    )


@mcp.tool(annotations=_annotations("Trip planner"))
async def plan_trip(
    origin: Annotated[str, Field(description="Stop you leave from: name or GTFS stop id")],
    destination: Annotated[
        str, Field(description="Stop you are going to: name or GTFS stop id")
    ],
    departure_time: Annotated[
        str | None,
        Field(
            description=(
                "Leave at or after this time, HH:MM; defaults to now. A time "
                "before 04:00 means the night after the service date"
            )
        ),
    ] = None,
    service_date: Annotated[
        str | None,
        Field(
            description=(
                "Date as YYYY-MM-DD; defaults to the current service day: "
                "before 04:00 that is yesterday's date"
            )
        ),
    ] = None,
    limit: Annotated[int, Field(description="Maximum journeys listed", ge=1, le=10)] = 3,
) -> str:
    """Find concrete journeys between two stops, direct or with one change.

    Answers "how do I get from Quinconces to Mériadeck" with actual vehicles
    and times from the printed timetable: which line to board, towards which
    terminus, where to change and how long the wait is. Journeys needing two
    changes or more are not searched. When nothing runs any more that
    service day, the first journeys of the next one are given instead, and
    said so. Times are scheduled ones; check next_departures at the origin
    for live delays before leaving.
    """
    origin_group = await _resolve_group(origin)
    if origin_group is None:
        return f"No stop matches {origin!r}. Try find_stop to look it up."
    destination_group = await _resolve_group(destination)
    if destination_group is None:
        return f"No stop matches {destination!r}. Try find_stop to look it up."
    if set(origin_group.ids) & set(destination_group.ids):
        return f"{origin!r} and {destination!r} resolve to the same stop."

    now = datetime.now(PARIS)
    try:
        day = date.fromisoformat(service_date) if service_date else _current_service_day(now)
    except ValueError:
        return f"Invalid date {service_date!r}. Use the YYYY-MM-DD format."

    if departure_time:
        after = _parse_clock(departure_time)
        if after is None:
            return f"Invalid time {departure_time!r}. Use the HH:MM format."
    elif day == _current_service_day(now):
        after = _seconds_into_service_day(day, now)
    else:
        # Any other date without a time is searched from its first departure:
        # "now" would fall before or after that whole day.
        after = 0
    after_text = gtfs_text(after)

    engine = await get_engine()
    itineraries = await asyncio.to_thread(
        planner.plan_trips,
        engine,
        origin_group.ids,
        destination_group.ids,
        day,
        after_text,
        limit,
    )
    next_day: date | None = None
    if not itineraries:
        # Past the last run, "nothing" is a poor answer to someone standing at
        # the stop: what they need next is the first journey of the following
        # service day. One retry from its first departure, never a chain, so
        # two unconnected stops still cost two searches and not a week's.
        following = day + timedelta(days=1)
        itineraries = await asyncio.to_thread(
            planner.plan_trips,
            engine,
            origin_group.ids,
            destination_group.ids,
            following,
            gtfs_text(0),
            limit,
        )
        if itineraries:
            next_day = following
    return format_itineraries(
        itineraries,
        origin_group.name,
        destination_group.name,
        day.isoformat(),
        after_text,
        next_day=next_day.isoformat() if next_day else None,
    )


@mcp.tool(annotations=_annotations("Vehicle positions"))
async def vehicle_positions(
    line: Annotated[str | None, Field(description="Restrict to one line, e.g. 'B'")] = None,
    near_stop: Annotated[
        str | None, Field(description="Only vehicles within about a kilometre of this stop")
    ] = None,
) -> str:
    """Show where vehicles currently are on the network.

    Answers "where is my tram right now". Only vehicles actually in service
    appear; the feed says nothing about the rest.
    """
    settings = get_settings()
    route_names, stop_names = await _name_maps()
    by_id, by_name = await _modes()

    bbox = None
    if near_stop:
        group = await _resolve_group(near_stop)
        if group is None:
            return f"No stop matches {near_stop!r}."
        anchor = next((s for s in group.stops if s.lat is not None and s.lon is not None), None)
        if anchor is None:
            return f"No stop with a known position matches {near_stop!r}."
        # About one kilometre. A degree of longitude is shorter than a degree
        # of latitude at Bordeaux's latitude (roughly 44.84), hence the
        # different spans.
        dlat, dlon = 0.009, 0.013
        bbox = (anchor.lon - dlon, anchor.lat - dlat, anchor.lon + dlon, anchor.lat + dlat)

    try:
        vehicles = await gtfs_rt.vehicle_positions(
            settings, line=line, bbox=bbox, route_names=route_names, stop_names=stop_names
        )
    except gtfs_rt.GtfsRtError as exc:
        return f"Vehicle feed unavailable: {exc}"

    for vehicle in vehicles:
        _apply_mode(vehicle, by_id, by_name)
        # TBM puts the terminus in vehicle.label rather than a fleet number,
        # and the feed carries no headsign, so this is the only destination
        # available. Verified against the live feed on the tram B.
        if not vehicle.destination and vehicle.label:
            vehicle.destination = vehicle.label.title()
            vehicle.label = None

    # SAEIV adds delay and wheelchair accessibility when a token is configured;
    # without one this returns the list untouched.
    vehicles = await saeiv.enrich_vehicles(settings, vehicles)
    return format_vehicles(vehicles)


async def _resolve_position(near: str) -> tuple[float, float] | str:
    """Turn a stop or place name into coordinates, or an explanation why not.

    Shared by :func:`bike_stations` and :func:`park_and_ride`, both of which
    accept a `near` place name the same way `vehicle_positions` accepts
    `near_stop`.

    Parameters
    ----------
    near : str
        A stop name or GTFS stop id, e.g. "Quinconces".

    Returns
    -------
    tuple of (float, float) or str
        ``(latitude, longitude)`` of the busiest platform with a known
        position, or a one-line message to return as-is when nothing
        resolves.
    """
    group = await _resolve_group(near)
    if group is None:
        return f"No stop matches {near!r}. Try find_stop to look it up."
    anchor = next((s for s in group.stops if s.lat is not None and s.lon is not None), None)
    if anchor is None:
        return f"No stop with a known position matches {near!r}."
    return anchor.lat, anchor.lon


_BM_OPENDATA_DISABLED_MESSAGE = (
    "This needs a Bordeaux Métropole open-data token. Set BM_API_TOKEN to enable it "
    "(see README) — the server works normally without it, just without this tool."
)


@mcp.tool(annotations=_annotations("Bike stations"))
async def bike_stations(
    near: Annotated[
        str | None, Field(description="Stop or place name to search around, e.g. 'Quinconces'")
    ] = None,
    latitude: Annotated[float | None, Field(description="Latitude to search around")] = None,
    longitude: Annotated[float | None, Field(description="Longitude to search around")] = None,
    radius_m: Annotated[int, Field(description="Search radius in metres", ge=50, le=5000)] = 500,
    limit: Annotated[int, Field(description="Maximum results", ge=1, le=50)] = 10,
) -> str:
    """List V³ (VCub) self-service bike stations, with bikes and free docks.

    Reports bikes ready to rent (classic and electric, when the station
    reports the split) and free docks to return one. Bordeaux Métropole open
    data, refreshed roughly every minute; needs BM_API_TOKEN.
    """
    settings = get_settings()
    if not bm_opendata.is_enabled(settings):
        return _BM_OPENDATA_DISABLED_MESSAGE

    lat, lon = latitude, longitude
    if near is not None:
        resolved = await _resolve_position(near)
        if isinstance(resolved, str):
            return resolved
        lat, lon = resolved

    stations = await bm_opendata.bike_stations(settings, lat, lon, radius_m, limit)
    return format_bike_stations(stations, near=near)


@mcp.tool(annotations=_annotations("Park and ride"))
async def park_and_ride(
    near: Annotated[
        str | None, Field(description="Stop or place name to search around, e.g. 'Quinconces'")
    ] = None,
    latitude: Annotated[float | None, Field(description="Latitude to search around")] = None,
    longitude: Annotated[float | None, Field(description="Longitude to search around")] = None,
    radius_m: Annotated[
        int, Field(description="Search radius in metres", ge=50, le=20000)
    ] = 2000,
    limit: Annotated[int, Field(description="Maximum results", ge=1, le=50)] = 10,
    include_paid_parking: Annotated[
        bool,
        Field(
            description=(
                "Include ordinary paid car parks, not just parc-relais (P+R). "
                "Off by default: the underlying layer mixes both."
            )
        ),
    ] = False,
) -> str:
    """List parc-relais (P+R) occupancy: free spaces, capacity and status.

    P+R lots sit further from the centre than a typical stop, hence the wider
    default radius. Set include_paid_parking to also see ordinary paid car
    parks. Bordeaux Métropole open data, refreshed roughly every minute;
    needs BM_API_TOKEN.
    """
    settings = get_settings()
    if not bm_opendata.is_enabled(settings):
        return _BM_OPENDATA_DISABLED_MESSAGE

    lat, lon = latitude, longitude
    if near is not None:
        resolved = await _resolve_position(near)
        if isinstance(resolved, str):
            return resolved
        lat, lon = resolved

    parkings = await bm_opendata.park_and_ride(
        settings, lat, lon, radius_m, limit, park_and_ride_only=not include_paid_parking
    )
    return format_park_and_ride(parkings, near=near)


@mcp.tool(annotations=_annotations("Service alerts"))
async def service_alerts(
    line: Annotated[str | None, Field(description="Restrict to one line, e.g. 'C'")] = None,
    stop: Annotated[
        str | None,
        Field(description="Restrict to alerts affecting one stop, by name or GTFS stop id"),
    ] = None,
) -> str:
    """List current disruptions on the network.

    TBM publishes disruptions per line, never per stop, so a quiet answer for
    a line means that line is running normally. Passing `stop` narrows this to
    the lines serving that stop (resolved to its platform group, like every
    other stop argument here), plus any alert that happens to name the stop
    directly; combined with `line`, both filters must match.
    """
    settings = get_settings()
    route_names, _ = await _name_maps()
    try:
        alerts = await gtfs_rt.service_alerts(settings, line=line, route_names=route_names)
    except gtfs_rt.GtfsRtError as exc:
        return f"Alert feed unavailable: {exc}"

    if stop:
        group = await _resolve_group(stop)
        if group is None:
            return f"No stop matches {stop!r}. Try find_stop to look it up."
        engine = await get_engine()
        route_ids = await asyncio.to_thread(gtfs_static.routes_serving_stops, engine, group.ids)
        alerts = _filter_alerts_by_stop(alerts, group, route_ids)

    return format_alerts(alerts)


@mcp.tool(annotations=_annotations("Feed status"))
async def feed_status() -> str:
    """Report how fresh every data source is, and the state of the local cache.

    Use it when an answer looks wrong or stale: it turns "is this up to date"
    into something checkable.
    """
    settings = get_settings()
    feeds = []
    for feed_name in ("vehicles", "trip_updates", "alerts"):
        try:
            feeds.append(await gtfs_rt.feed_health(settings, feed_name))
        except gtfs_rt.GtfsRtError as exc:
            feeds.append(FeedHealth(name=feed_name, available=False, detail=str(exc)))

    ok, detail = await siri.check_status(settings)
    feeds.append(FeedHealth(name="siri", available=ok, detail=None if ok else detail))

    info: dict = {}
    try:
        engine = await get_engine()
        info = await asyncio.to_thread(gtfs_static.feed_info, engine)
    except Exception as exc:  # noqa: BLE001 - status must never fail
        logger.warning("GTFS cache unavailable: %s", exc)

    status = FeedStatus(
        feeds=feeds,
        database_url=_redact(settings.database_url),
        gtfs_feed_version=info.get("feed_version"),
        gtfs_valid_from=info.get("feed_start_date"),
        gtfs_valid_until=info.get("feed_end_date"),
        gtfs_imported_at=info.get("imported_at"),
        stop_count=info.get("stop_count"),
        route_count=info.get("route_count"),
    )
    return format_feed_status(status)


def _redact(url: str) -> str:
    """Hide the password in a database URL before showing it.

    Parameters
    ----------
    url : str
        A SQLAlchemy URL, possibly carrying credentials.

    Returns
    -------
    str
        The same URL with any password replaced by ``***``.
    """
    if "@" not in url or "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    creds, host = rest.rsplit("@", 1)
    if ":" in creds:
        user = creds.split(":", 1)[0]
        creds = f"{user}:***"
    return f"{scheme}://{creds}@{host}"


def parse_args(argv: Sequence[str] | None, settings: Settings) -> argparse.Namespace:
    """Parse the server's CLI arguments, defaulting to `settings`.

    `settings` (built from the environment by :func:`load_settings`) supplies
    every default, so ``INFOTBM_TRANSPORT``/``INFOTBM_HOST``/``INFOTBM_PORT``
    already take effect with no flag at all; a flag on the command line
    overrides its matching environment variable, never the reverse.

    Parameters
    ----------
    argv : Sequence[str] or None
        Arguments to parse, excluding the program name. ``None`` reads
        ``sys.argv[1:]``, which is what the console entry point wants; tests
        pass an explicit list instead.
    settings : Settings
        Source of every default (``transport``, ``host``, ``port``).

    Returns
    -------
    argparse.Namespace
        Parsed ``transport``, ``host`` and ``port``.
    """
    parser = argparse.ArgumentParser(
        prog="infotbm-mcp",
        description="MCP server for Bordeaux Métropole public transport (TBM).",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default=settings.transport,
        help="Transport to serve on (default: %(default)s, or INFOTBM_TRANSPORT)",
    )
    parser.add_argument(
        "--host",
        default=settings.host,
        help="Interface to bind for the http transport (default: %(default)s, or INFOTBM_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=settings.port,
        help="Port to listen on for the http transport (default: %(default)s, or INFOTBM_PORT)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    """Run the MCP server, over stdio by default or over HTTP when asked.

    This is the console entry point declared in ``pyproject.toml``. HTTP is
    what lets several server instances share one Postgres/MySQL cache (see
    the build lock in ``feed_meta``); stdio remains the default because it
    needs no network exposure at all for the common single-client case.

    Parameters
    ----------
    argv : Sequence[str] or None
        Arguments to parse, excluding the program name. ``None`` reads
        ``sys.argv[1:]``.
    """
    settings = get_settings()
    args = parse_args(argv, settings)
    logger.info("starting infotbm MCP server (transport=%s)", args.transport)
    if args.transport == "http":
        # stdout must stay untouched even here: logs already go to stderr via
        # setup_logging(), and the http transport itself speaks only over the
        # network, never over stdio.
        run_kwargs: dict = {"transport": "http", "host": args.host, "port": args.port}
        middleware = _http_middleware(settings)
        if middleware is not None:
            run_kwargs["middleware"] = middleware
        elif not _is_loopback(args.host):
            # No credential and reachable from outside this machine: every MCP
            # tool (including the ones that hit live upstream feeds) would be
            # open to anyone who can route to this host and port.
            logger.warning(
                "HTTP transport binds %s:%s with no INFOTBM_HTTP_TOKEN set; "
                "the MCP endpoint is unauthenticated and reachable beyond this machine",
                args.host,
                args.port,
            )
        mcp.run(**run_kwargs)
    else:
        _terminate_on_sigterm()
        mcp.run()


def _terminate_on_sigterm() -> None:
    """Make SIGTERM end the process, even when it runs as PID 1.

    The kernel gives PID 1 no default signal actions, so in a container
    (``docker run -i image --transport stdio``) SIGTERM is simply ignored and
    ``docker stop`` waits out its grace period before a SIGKILL. The http
    transport does not need this: uvicorn installs its own graceful handler.
    Raising ``KeyboardInterrupt`` instead is not enough, since the thread
    blocked reading stdin keeps the interpreter from shutting down; exiting
    immediately with the conventional ``128 + signum`` status is exactly what
    the default action does for any other PID.
    """
    signal.signal(signal.SIGTERM, lambda signum, _frame: os._exit(128 + signum))


if __name__ == "__main__":
    main()
