"""Bounded scheduled journeys, with optional walking and up to three changes.

Search expands only trips serving a bounded frontier within a service-day
time window. Explicit row, trip and label budgets keep dense feeds bounded;
results describe the searched subset rather than an exhaustive routing engine.
Nothing here triggers a download or an import, or knows about MCP.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date as DateType
from math import ceil, cos, isfinite, radians

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from infotbm_mcp.db import schema
from infotbm_mcp.geo import haversine_m
from infotbm_mcp.models import (
    ROUTE_TYPE_TO_MODE,
    Itinerary,
    TransportMode,
    TripLeg,
    gtfs_seconds,
    gtfs_text,
)
from infotbm_mcp.sources.gtfs_static import _active_service_ids, _stop_ids_in_scope_many

#: Default transfer buffer, added to estimated platform walking time because
#: no transfers.txt or pathway data supplies interchange-specific timing.
MIN_TRANSFER_S = 120
#: How far past the first possible departure the search looks. A ride across
#: the whole network takes about an hour and a half, so two hours of
#: departures covers every useful option while bounding how many trips are
#: read on a 2M-row stop_times table.
SEARCH_WINDOW_S = 2 * 3600
MAX_TRIPS_PER_ROUND = 256
MAX_CALL_ROWS = 16384
MAX_FRONTIER_STOPS = 128
MAX_TRANSFER_STOPS = 1024
MAX_LABELS = 2048
MAX_CONNECTIONS_PER_STOP = 512
MAX_EXPANSIONS_PER_ROUND = 32768
MAX_TRANSFERS = 3
# Straight-line coordinates lack street/pathway data. A modest detour factor
# gives a walking estimate, never a claim of accessible or obstacle-free routing.
WALK_DISTANCE_FACTOR = 1.3
DEFAULT_PLATFORM_WALK_M = 250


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
    lat: float | None
    lon: float | None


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
    *,
    arrive_by: bool = False,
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
    arrive_by : bool
        Compare arrival times and prioritize latest arrivals when true.

    Returns
    -------
    set of str
        Matching ``trip_id`` values, capped at MAX_TRIPS_PER_ROUND.
    """
    time_column = (
        schema.stop_times.c.arrival_time if arrive_by else schema.stop_times.c.departure_time
    )
    statement = (
        sa.select(schema.stop_times.c.trip_id)
        .select_from(
            schema.stop_times.join(
                schema.trips, schema.trips.c.trip_id == schema.stop_times.c.trip_id
            )
        )
        .where(
            schema.stop_times.c.stop_id.in_(list(stop_ids)),
            time_column >= earliest,
            schema.trips.c.service_id.in_(services),
        )
    )
    if latest is not None:
        statement = statement.where(time_column <= latest)
    # GROUP BY bounds complete trip IDs rather than arbitrary calls of a loop.
    aggregate = sa.func.max(time_column) if arrive_by else sa.func.min(time_column)
    statement = statement.group_by(schema.stop_times.c.trip_id).order_by(
        aggregate.desc() if arrive_by else aggregate,
        schema.stop_times.c.trip_id,
    ).limit(MAX_TRIPS_PER_ROUND)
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
    """Read a bounded set of complete trips and their route details.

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

    rows = list(conn.execute(
        sa.select(
            schema.stop_times.c.trip_id,
            schema.stop_times.c.stop_sequence,
            schema.stop_times.c.stop_id,
            schema.stop_times.c.arrival_time,
            schema.stop_times.c.departure_time,
            schema.stops.c.stop_name,
            schema.stops.c.parent_station,
            schema.stops.c.stop_lat,
            schema.stops.c.stop_lon,
        )
        .select_from(
            schema.stop_times.join(
                schema.stops, schema.stops.c.stop_id == schema.stop_times.c.stop_id
            )
        )
        .where(schema.stop_times.c.trip_id.in_(wanted))
        .order_by(schema.stop_times.c.trip_id, schema.stop_times.c.stop_sequence)
        .limit(MAX_CALL_ROWS + 1)
    ))
    if len(rows) > MAX_CALL_ROWS:
        # Never infer a terminus from a trip cut short by the row budget.
        truncated_trip = rows[-1].trip_id
        rows = [row for row in rows[:MAX_CALL_ROWS] if row.trip_id != truncated_trip]
    for row in rows:
        calls.setdefault(row.trip_id, []).append(
            _Call(
                seq=row.stop_sequence,
                stop_id=row.stop_id,
                stop_name=row.stop_name,
                station=row.parent_station or row.stop_id,
                arrival=gtfs_seconds(row.arrival_time),
                departure=gtfs_seconds(row.departure_time),
                lat=row.stop_lat,
                lon=row.stop_lon,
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


def _walking_seconds(first: _Call, second: _Call, maximum: float, speed: float) -> int | None:
    """Estimate a bounded platform walk, rejecting unknown nearby geometry.

    Parameters
    ----------
    first, second : _Call
        Alighting and boarding platforms.
    maximum, speed : float
        Maximum estimated walk distance and metres per second.

    Returns
    -------
    int or None
        Rounded-up walking seconds, or None for an unsupported connection.
    """
    if first.stop_id == second.stop_id:
        return 0
    if None in (first.lat, first.lon, second.lat, second.lon):
        return None
    same_station = first.station == second.station
    if not same_station and maximum == 0:
        return None
    bound = maximum if maximum > 0 else DEFAULT_PLATFORM_WALK_M
    distance = WALK_DISTANCE_FACTOR * haversine_m(
        first.lat, first.lon, second.lat, second.lon
    )
    return ceil(distance / speed) if distance <= bound else None


def _transfer_stops(conn: sa.Connection, frontier: list[_Call], maximum: float) -> list[str]:
    """Find a capped set of sibling or geographically nearby boarding stops.

    Parameters
    ----------
    conn : sqlalchemy.Connection
        Open cache connection.
    frontier : list of _Call
        At most MAX_FRONTIER_STOPS reached platforms.
    maximum : float
        Nearby walking distance; zero permits sibling platforms only.

    Returns
    -------
    list of str
        Bounded candidate platform identifiers; exact walking tests follow.
    """
    stations = {call.station for call in frontier}
    clauses = [
        schema.stops.c.stop_id.in_([call.stop_id for call in frontier]),
        schema.stops.c.parent_station.in_(sorted(stations)),
    ]
    if maximum > 0:
        for call in frontier:
            if call.lat is None or call.lon is None:
                continue
            latitude_delta = maximum / 111_000
            longitude_delta = latitude_delta / max(0.01, cos(radians(call.lat)))
            clauses.append(sa.and_(
                schema.stops.c.stop_lat.between(call.lat - latitude_delta,
                                               call.lat + latitude_delta),
                schema.stops.c.stop_lon.between(call.lon - longitude_delta,
                                               call.lon + longitude_delta),
            ))
    return list(conn.execute(
        sa.select(schema.stops.c.stop_id)
        .where(sa.or_(*clauses), schema.stops.c.location_type == 0)
        .order_by(sa.case((schema.stops.c.stop_id.in_(
            [call.stop_id for call in frontier]
        ), 0), else_=1), schema.stops.c.stop_id).limit(MAX_TRANSFER_STOPS)
    ).scalars())


def _path_key(rides: list[_Ride], arrive_by: bool) -> tuple:
    """Rank labels consistently in forward or arrival-deadline searches.

    Parameters
    ----------
    rides : list of _Ride
        Chronologically ordered path.
    arrive_by : bool
        Whether the latest departure has priority.

    Returns
    -------
    tuple
        Stable ranking, including platform IDs for looped trips.
    """
    arrival, departure = rides[-1].alight.arrival, rides[0].board.departure
    priority = (-departure, len(rides), arrival) if arrive_by else (
        arrival, len(rides), -departure
    )
    return (*priority, rides[0].alight.arrival, tuple(
        (ride.trip_id, ride.board.seq, ride.alight.seq) for ride in rides
    ))


def _prune_labels(paths: list[list[_Ride]], arrive_by: bool) -> list[list[_Ride]]:
    """Retain bounded Pareto labels at each reached platform.

    Parameters
    ----------
    paths : list of list of _Ride
        Candidate paths of one transfer round.
    arrive_by : bool
        Whether the frontier is the path's first boarding.

    Returns
    -------
    list of list of _Ride
        Paths with useful arrival/departure tradeoffs, at most MAX_LABELS.
    """
    kept: dict[str, list[list[_Ride]]] = {}
    count = 0
    for path in sorted(paths, key=lambda rides: _path_key(rides, arrive_by)):
        boundary = path[0].board if arrive_by else path[-1].alight
        others = kept.setdefault(boundary.stop_id, [])
        if any(
            other[0].board.departure >= path[0].board.departure
            and other[-1].alight.arrival <= path[-1].alight.arrival
            # A path using a different last vehicle may continue on a line
            # that this one cannot change to, so route history matters.
            and tuple(ride.trip_id for ride in other) == tuple(ride.trip_id for ride in path)
            for other in others
        ):
            continue
        others.append(path)
        count += 1
        if count >= MAX_LABELS:
            break
    return [path for group in kept.values() for path in group]


def _search_paths(
    conn: sa.Connection,
    origins: set[str],
    destinations: set[str],
    services: set[str],
    start: int,
    end: int,
    margin: int,
    maximum_walk: float,
    walking_speed: float,
    max_transfers: int,
    arrive_by: bool,
) -> tuple[list[list[_Ride]], dict[str, list[_Call]], dict[str, dict]]:
    """Expand a capped frontier for at most four vehicle rides.

    Parameters
    ----------
    conn : sqlalchemy.Connection
        Open cache connection.
    origins, destinations, services : set of str
        Endpoints and active services.
    start, end, margin : int
        Service-day search bounds and transfer buffer, in seconds.
    maximum_walk, walking_speed : float
        Walking constraints.
    max_transfers : int
        Zero through three allowed changes.
    arrive_by : bool
        Expand backward from destinations when true.

    Returns
    -------
    tuple
        Complete paths, loaded calls, and route metadata.
    """
    calls: dict[str, list[_Call]] = {}
    info: dict[str, dict] = {}
    labels: list[list[_Ride]] = []
    completed: list[list[_Ride]] = []
    endpoints = destinations if arrive_by else origins
    for depth in range(max_transfers + 1):
        if depth == 0:
            stop_ids = sorted(endpoints)[:MAX_FRONTIER_STOPS]
            boundaries: dict[str, _Call] = {}
        else:
            boundaries = {}
            for path in labels:
                call = path[0].board if arrive_by else path[-1].alight
                if len(boundaries) < MAX_FRONTIER_STOPS or call.stop_id in boundaries:
                    boundaries[call.stop_id] = call
            labels = [path for path in labels if (
                path[0].board if arrive_by else path[-1].alight
            ).stop_id in boundaries]
            if not boundaries:
                break
            stop_ids = _transfer_stops(conn, list(boundaries.values()), maximum_walk)
        trip_ids = _calls_at(conn, stop_ids, services, gtfs_text(start), gtfs_text(end),
                            arrive_by=arrive_by)
        new_calls, new_info = _load_trips(conn, trip_ids - calls.keys())
        calls.update(new_calls)
        info.update(new_info)
        # Index connection calls once, rather than scanning every trip per label.
        available: dict[str, list[tuple[str, int]]] = {}
        stop_id_set = set(stop_ids)
        for trip_id in sorted(trip_ids):
            if trip_id not in info:
                continue
            for index, call in enumerate(calls.get(trip_id, [])):
                time = call.arrival if arrive_by else call.departure
                if call.stop_id in stop_id_set and start <= time <= end:
                    available.setdefault(call.stop_id, []).append((trip_id, index))
        connections: dict[str, list[tuple[str, int, int]]] = {}
        if depth:
            for stop_id, boundary in boundaries.items():
                choices = []
                for entries in available.values():
                    for trip_id, index in entries:
                        walk = _walking_seconds(boundary, calls[trip_id][index],
                                                maximum_walk, walking_speed)
                        if walk is not None:
                            choices.append((trip_id, index, walk))
                choices.sort(key=lambda choice: (
                    -calls[choice[0]][choice[1]].arrival if arrive_by else
                    calls[choice[0]][choice[1]].departure,
                    choice[0], choice[1],
                ))
                connections[stop_id] = choices[:MAX_CONNECTIONS_PER_STOP]
        next_labels: list[list[_Ride]] = []
        expansions = 0
        for path in labels if depth else [[]]:
            boundary = (path[0].board if arrive_by else path[-1].alight) if path else None
            choices = connections.get(boundary.stop_id, []) if boundary else [
                (trip_id, index, 0) for entries in available.values()
                for trip_id, index in entries
            ]
            for trip_id, index, walk in choices:
                expansions += 1
                if expansions > MAX_EXPANSIONS_PER_ROUND:
                    break
                trip_calls = calls[trip_id]
                connection = trip_calls[index]
                if path:
                    adjacent = path[0] if arrive_by else path[-1]
                    if trip_id in {ride.trip_id for ride in path}:
                        continue
                    if info[trip_id]["route_id"] == info[adjacent.trip_id]["route_id"]:
                        continue
                    ready = margin + walk
                    if arrive_by and connection.arrival + ready > boundary.departure:
                        continue
                    if not arrive_by and connection.departure < boundary.arrival + ready:
                        continue
                indexes = (
                    range(index - 1, -1, -1) if arrive_by else
                    range(index + 1, len(trip_calls))
                )
                for other_index in indexes:
                    expansions += 1
                    if expansions > MAX_EXPANSIONS_PER_ROUND:
                        break
                    other = trip_calls[other_index]
                    board, alight = (other, connection) if arrive_by else (connection, other)
                    if board.departure < start or alight.arrival > end + (
                        0 if arrive_by else SEARCH_WINDOW_S
                    ) or alight.arrival < board.departure:
                        continue
                    ride = _Ride(trip_id, board, alight)
                    extended = [ride, *path] if arrive_by else [*path, ride]
                    endpoint = (
                        board.stop_id in origins if arrive_by else
                        alight.stop_id in destinations
                    )
                    if endpoint:
                        completed.append(extended)
                    elif depth < max_transfers:
                        next_labels.append(extended)
                    # Cap temporary expansion as well as the retained labels.
                    if len(next_labels) >= MAX_LABELS or len(completed) >= MAX_LABELS:
                        break
                if (len(next_labels) >= MAX_LABELS or len(completed) >= MAX_LABELS
                        or expansions > MAX_EXPANSIONS_PER_ROUND):
                    break
            if (len(next_labels) >= MAX_LABELS or len(completed) >= MAX_LABELS
                    or expansions > MAX_EXPANSIONS_PER_ROUND):
                break
        labels = _prune_labels(next_labels, arrive_by)
        if len(completed) >= MAX_LABELS:
            break
    return completed, calls, info


def plan_trips(
    engine: Engine,
    origin_ids: Sequence[str],
    destination_ids: Sequence[str],
    service_date: DateType,
    after: str,
    limit: int = 3,
    *,
    min_transfer_seconds: int | None = None,
    max_walk_meters: float = 0,
    walking_speed_mps: float = 1.4,
    max_transfers: int = 1,
    arrive_by: bool = False,
) -> list[Itinerary]:
    """Find bounded journeys leaving after a time or arriving by a deadline.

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
    min_transfer_seconds : int or None
        Buffer in addition to estimated walking time. None uses MIN_TRANSFER_S.
    max_walk_meters : float, default 0
        Maximum estimated nearby-stop walking distance, up to 2000 metres.
        Zero disables unrelated-stop walks and permits sibling platform walks
        up to DEFAULT_PLATFORM_WALK_M. Coordinates are estimates only.
    walking_speed_mps : float, default 1.4
        Positive walking speed used with a conservative distance detour factor.
    max_transfers : int, default 1
        Maximum vehicle changes, between zero and three.
    arrive_by : bool, default False
        Treat ``after`` as an arrival deadline and prefer latest departures.

    Returns
    -------
    list[Itinerary]
        Depart-after results prioritize earliest arrival, then fewer changes,
        then latest departure. Arrival-by results prioritize latest departure,
        then fewer changes, then earliest arrival. An option
        that leaves no later, arrives no earlier and changes no less often
        than one already listed is dropped, so every entry is a real
        alternative. Empty when the two stops overlap or nothing connects
        them within the bounded time window and search budgets. Forward
        boarding spans two hours from the first real departure, allowing up
        to another two hours to arrive. Arrival-by searches four hours before
        the last destination arrival at or before the deadline. Dense feeds
        can exceed the budgets; the searched subset is not exhaustive.

    Raises
    ------
    ValueError
        If a stop id is unknown or routing options are invalid.
    """
    margin = MIN_TRANSFER_S if min_transfer_seconds is None else min_transfer_seconds
    if not isinstance(margin, int) or isinstance(margin, bool) or not 0 <= margin <= 3600:
        raise ValueError("min_transfer_seconds must be between 0 and 3600")
    if not isfinite(max_walk_meters) or not 0 <= max_walk_meters <= 2000:
        raise ValueError("max_walk_meters must be between 0 and 2000")
    if not isfinite(walking_speed_mps) or not 0 < walking_speed_mps <= 5:
        raise ValueError("walking_speed_mps must be greater than 0 and at most 5")
    if not isinstance(max_transfers, int) or isinstance(max_transfers, bool) or not (
        0 <= max_transfers <= MAX_TRANSFERS
    ):
        raise ValueError("max_transfers must be between 0 and 3")
    if limit <= 0:
        return []
    origins = set(_stop_ids_in_scope_many(engine, origin_ids))
    destinations = set(_stop_ids_in_scope_many(engine, destination_ids))
    if not origins or not destinations or origins & destinations:
        return []

    services = _active_service_ids(engine, service_date)
    if not services:
        return []

    with engine.connect() as conn:
        if arrive_by:
            # Anchor backward on the last service arrival, so a deadline after
            # a service gap still finds the final useful journeys.
            anchor = conn.execute(
                sa.select(sa.func.max(schema.stop_times.c.arrival_time))
                .select_from(schema.stop_times.join(schema.trips,
                    schema.trips.c.trip_id == schema.stop_times.c.trip_id))
                .where(schema.stop_times.c.stop_id.in_(sorted(destinations)),
                       schema.stop_times.c.arrival_time <= after,
                       schema.trips.c.service_id.in_(services))
            ).scalar()
            if anchor is None:
                return []
            end = gtfs_seconds(anchor)
            start = max(0, end - 2 * SEARCH_WINDOW_S)
        else:
            anchor = _first_departure(conn, sorted(origins), services, after)
            if anchor is None:
                return []
            start = gtfs_seconds(anchor)
            end = start + SEARCH_WINDOW_S
        candidates, calls, info = _search_paths(
            conn, origins, destinations, services, start, end, margin,
            max_walk_meters, walking_speed_mps, max_transfers, arrive_by,
        )

    candidates.sort(key=lambda rides: _path_key(rides, arrive_by))
    kept: list[list[_Ride]] = []
    for rides in candidates:
        if any(
            other[0].board.departure >= rides[0].board.departure
            and other[-1].alight.arrival <= rides[-1].alight.arrival
            and len(other) <= len(rides)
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
