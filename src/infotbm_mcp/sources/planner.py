"""Journey planning over the GTFS static timetable: direct trips and one transfer.

This is deliberately not a routing engine. It answers "which vehicles get me
from here to there after this time" for the two shapes a passenger actually
takes on a tram-and-bus network: one vehicle, or two with a change in
between. Anything needing two changes is rare enough on TBM, and costly
enough to search, that it is left out rather than half-supported.

The search is bounded by construction. Only trips calling at an origin
platform within a time window, and trips calling at a destination platform
shortly after, are ever read; the transfer stops are wherever those two sets
of trips meet. Three indexed queries fetch everything, and the matching
happens in Python on a few thousand rows at most.

Like :mod:`infotbm_mcp.sources.gtfs_static`, nothing here triggers a download
or an import, and nothing here knows about MCP.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date as DateType

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from infotbm_mcp.db import schema
from infotbm_mcp.models import (
    ROUTE_TYPE_TO_MODE,
    Itinerary,
    TransportMode,
    TripLeg,
    gtfs_seconds,
    gtfs_text,
)
from infotbm_mcp.sources.gtfs_static import _active_service_ids, _stop_ids_in_scope_many

#: Shortest change the planner will offer. The feed has no transfers.txt, so
#: there is no per-stop figure to read; two minutes is enough to cross a
#: platform or a street at a TBM interchange, and a tighter connection that a
#: one-minute delay breaks is worse than a slightly later arrival.
MIN_TRANSFER_S = 120
#: How far past the first possible departure the search looks. A ride across
#: the whole network takes about an hour and a half, so two hours of
#: departures covers every useful option while bounding how many trips are
#: read on a 2M-row stop_times table.
SEARCH_WINDOW_S = 2 * 3600


@dataclass(frozen=True)
class _Call:
    """One row of stop_times with the stop details the planner needs."""

    seq: int
    stop_id: str
    stop_name: str
    # Parent station, or the stop itself: two platforms sharing this key are
    # one place to a passenger, so a change between them is a valid transfer.
    station: str
    arrival: int
    departure: int


@dataclass(frozen=True)
class _Ride:
    """A candidate ride: one trip from a boarding call to an alighting call."""

    trip_id: str
    board: _Call
    alight: _Call


def _calls_at(
    conn: sa.Connection,
    stop_ids: Sequence[str],
    services: set[str],
    earliest: str,
    latest: str | None,
) -> set[str]:
    """Collect the trips calling at some platforms within a time range.

    Parameters
    ----------
    conn : sqlalchemy.Connection
        Open connection to the GTFS cache.
    stop_ids : Sequence[str]
        Platforms to look at.
    services : set of str
        Active ``service_id`` values on the service date.
    earliest, latest : str
        Bounds on ``departure_time``, as GTFS text; `latest` may be None.

    Returns
    -------
    set of str
        Matching ``trip_id`` values.
    """
    statement = (
        sa.select(schema.stop_times.c.trip_id)
        .select_from(
            schema.stop_times.join(
                schema.trips, schema.trips.c.trip_id == schema.stop_times.c.trip_id
            )
        )
        .where(
            schema.stop_times.c.stop_id.in_(list(stop_ids)),
            schema.stop_times.c.departure_time >= earliest,
            schema.trips.c.service_id.in_(services),
        )
    )
    if latest is not None:
        statement = statement.where(schema.stop_times.c.departure_time <= latest)
    return {row.trip_id for row in conn.execute(statement)}


def _first_departure(
    conn: sa.Connection, stop_ids: Sequence[str], services: set[str], after: str
) -> str | None:
    """Return the first departure time at some platforms, at or after a time.

    Parameters
    ----------
    conn : sqlalchemy.Connection
        Open connection to the GTFS cache.
    stop_ids : Sequence[str]
        Origin platforms.
    services : set of str
        Active ``service_id`` values on the service date.
    after : str
        Earliest acceptable departure, as GTFS text.

    Returns
    -------
    str or None
        The earliest matching ``departure_time``, or None when nothing leaves
        for the rest of the service day.
    """
    # Plain text MIN is chronological here: the column is zero-padded HH:MM:SS.
    return conn.execute(
        sa.select(sa.func.min(schema.stop_times.c.departure_time))
        .select_from(
            schema.stop_times.join(
                schema.trips, schema.trips.c.trip_id == schema.stop_times.c.trip_id
            )
        )
        .where(
            schema.stop_times.c.stop_id.in_(list(stop_ids)),
            schema.stop_times.c.departure_time >= after,
            schema.trips.c.service_id.in_(services),
        )
    ).scalar()


def _load_trips(
    conn: sa.Connection, trip_ids: set[str]
) -> tuple[dict[str, list[_Call]], dict[str, dict]]:
    """Read every call of the given trips, and what each trip is.

    Parameters
    ----------
    conn : sqlalchemy.Connection
        Open connection to the GTFS cache.
    trip_ids : set of str
        Trips to load.

    Returns
    -------
    tuple of dict
        ``trip_id -> calls in stop_sequence order`` and
        ``trip_id -> {route_id, line_name, mode, headsign}``.
    """
    calls: dict[str, list[_Call]] = {}
    info: dict[str, dict] = {}
    if not trip_ids:
        return calls, info
    wanted = sorted(trip_ids)

    rows = conn.execute(
        sa.select(
            schema.stop_times.c.trip_id,
            schema.stop_times.c.stop_sequence,
            schema.stop_times.c.stop_id,
            schema.stop_times.c.arrival_time,
            schema.stop_times.c.departure_time,
            schema.stops.c.stop_name,
            schema.stops.c.parent_station,
        )
        .select_from(
            schema.stop_times.join(
                schema.stops, schema.stops.c.stop_id == schema.stop_times.c.stop_id
            )
        )
        .where(schema.stop_times.c.trip_id.in_(wanted))
        .order_by(schema.stop_times.c.trip_id, schema.stop_times.c.stop_sequence)
    )
    for row in rows:
        calls.setdefault(row.trip_id, []).append(
            _Call(
                seq=row.stop_sequence,
                stop_id=row.stop_id,
                stop_name=row.stop_name,
                station=row.parent_station or row.stop_id,
                arrival=gtfs_seconds(row.arrival_time),
                departure=gtfs_seconds(row.departure_time),
            )
        )

    rows = conn.execute(
        sa.select(
            schema.trips.c.trip_id,
            schema.trips.c.route_id,
            schema.trips.c.trip_headsign,
            schema.routes.c.route_short_name,
            schema.routes.c.route_type,
        )
        .select_from(
            schema.trips.join(schema.routes, schema.routes.c.route_id == schema.trips.c.route_id)
        )
        .where(schema.trips.c.trip_id.in_(wanted))
    )
    for row in rows:
        info[row.trip_id] = {
            "route_id": row.route_id,
            "line_name": row.route_short_name or row.route_id,
            "mode": ROUTE_TYPE_TO_MODE.get(row.route_type, TransportMode.UNKNOWN),
            "headsign": row.trip_headsign,
        }
    return calls, info


def _leg(ride: _Ride, info: dict, calls: list[_Call]) -> TripLeg:
    """Turn a candidate ride into the public model.

    Parameters
    ----------
    ride : _Ride
        The ride to convert.
    info : dict
        What the trip is, from :func:`_load_trips`.
    calls : list of _Call
        Every call of the trip, used for the terminus when there is no headsign.

    Returns
    -------
    TripLeg
        The leg, with GTFS times written back as text.
    """
    return TripLeg(
        line_name=info["line_name"],
        line_id=info["route_id"],
        mode=info["mode"],
        destination=info["headsign"] or calls[-1].stop_name,
        trip_id=ride.trip_id,
        board_stop_id=ride.board.stop_id,
        board_stop_name=ride.board.stop_name,
        departure_time=gtfs_text(ride.board.departure),
        alight_stop_id=ride.alight.stop_id,
        alight_stop_name=ride.alight.stop_name,
        arrival_time=gtfs_text(ride.alight.arrival),
    )


def plan_trips(
    engine: Engine,
    origin_ids: Sequence[str],
    destination_ids: Sequence[str],
    service_date: DateType,
    after: str,
    limit: int = 3,
) -> list[Itinerary]:
    """Find the earliest-arriving journeys between two sets of platforms.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    origin_ids, destination_ids : Sequence[str]
        Platforms (or parent stations, expanded to their platforms) the
        passenger may leave from and arrive at.
    service_date : datetime.date
        GTFS service date the journey runs on.
    after : str
        Earliest departure, as a GTFS time on `service_date` (``"24:30:00"``
        is half past midnight the following night).
    limit : int, default 3
        Maximum number of itineraries returned.

    Returns
    -------
    list[Itinerary]
        Itineraries ordered by arrival time, a direct trip before a transfer
        arriving at the same time, then the later departure first. An option
        that leaves no later, arrives no earlier and changes no less often
        than one already listed is dropped, so every entry is a real
        alternative. Empty when the two stops overlap or nothing connects
        them within :data:`SEARCH_WINDOW_S` of the first departure.

    Raises
    ------
    ValueError
        If any stop id does not exist in the cache.
    """
    origins = set(_stop_ids_in_scope_many(engine, origin_ids))
    destinations = set(_stop_ids_in_scope_many(engine, destination_ids))
    if not origins or not destinations or origins & destinations:
        return []

    services = _active_service_ids(engine, service_date)
    if not services:
        return []

    with engine.connect() as conn:
        # Anchor the window on the first real departure rather than on the
        # requested time, so a query at 00:00 or during a service gap still
        # finds the first vehicles instead of an empty window.
        anchor = _first_departure(conn, sorted(origins), services, after)
        if anchor is None:
            return []
        start = gtfs_seconds(anchor)
        end = start + SEARCH_WINDOW_S
        origin_trips = _calls_at(conn, sorted(origins), services, anchor, gtfs_text(end))
        # A destination call can come up to one more window later: the ride
        # itself, plus a transfer, takes time after the last boarding.
        destination_trips = _calls_at(
            conn, sorted(destinations), services, anchor, gtfs_text(end + SEARCH_WINDOW_S)
        )
        calls, info = _load_trips(conn, origin_trips | destination_trips)

    candidates: list[list[_Ride]] = []

    # Direct: a trip calling at an origin, then later at a destination.
    for trip_id in origin_trips & destination_trips:
        stops = calls.get(trip_id, [])
        for i, board in enumerate(stops):
            if board.stop_id not in origins or not start <= board.departure <= end:
                continue
            alight = next((c for c in stops[i + 1:] if c.stop_id in destinations), None)
            if alight is not None:
                candidates.append([_Ride(trip_id, board, alight)])

    # Second legs, grouped by the station they are boarded at, earliest
    # arrival first, so the matching below stops at the first usable one.
    second_legs: dict[str, list[_Ride]] = {}
    for trip_id in destination_trips:
        stops = calls.get(trip_id, [])
        for i, board in enumerate(stops):
            if board.stop_id in origins or board.stop_id in destinations:
                continue
            if not start <= board.departure <= end:
                continue
            alight = next((c for c in stops[i + 1:] if c.stop_id in destinations), None)
            if alight is not None:
                second_legs.setdefault(board.station, []).append(_Ride(trip_id, board, alight))
    for rides in second_legs.values():
        rides.sort(key=lambda ride: (ride.alight.arrival, -ride.board.departure))

    # One transfer: ride from the origin to any later stop X, then take the
    # earliest-arriving second leg leaving X's station after the margin.
    # A second leg on the same line is never offered: staying aboard, or
    # the direct trip found above, is always at least as good.
    for trip_id in origin_trips:
        stops = calls.get(trip_id, [])
        route = info.get(trip_id, {}).get("route_id")
        for i, board in enumerate(stops):
            if board.stop_id not in origins or not start <= board.departure <= end:
                continue
            for alight in stops[i + 1:]:
                if alight.stop_id in destinations:
                    break
                ready = alight.arrival + MIN_TRANSFER_S
                for ride in second_legs.get(alight.station, ()):
                    if ride.board.departure < ready or ride.trip_id == trip_id:
                        continue
                    if info.get(ride.trip_id, {}).get("route_id") == route:
                        continue
                    candidates.append([_Ride(trip_id, board, alight), ride])
                    break

    # Earliest arrival first; on a tie, fewer changes, then the later
    # departure (less waiting at the origin), then the earlier alighting of
    # the first leg (a roomier transfer), so the order is deterministic.
    candidates.sort(
        key=lambda rides: (
            rides[-1].alight.arrival,
            len(rides),
            -rides[0].board.departure,
            rides[0].alight.arrival,
            tuple(ride.trip_id for ride in rides),
        )
    )
    kept: list[list[_Ride]] = []
    for rides in candidates:
        # Sorted by arrival, a later candidate can only be dominated, never
        # dominate: drop it if a kept one leaves no earlier with no more changes.
        if any(
            other[0].board.departure >= rides[0].board.departure and len(other) <= len(rides)
            for other in kept
        ):
            continue
        kept.append(rides)
        if len(kept) >= limit:
            break

    service_date_iso = service_date.isoformat()
    return [
        Itinerary(
            service_date=service_date_iso,
            legs=[_leg(ride, info[ride.trip_id], calls[ride.trip_id]) for ride in rides],
        )
        for rides in kept
    ]
