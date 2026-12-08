"""Query layer over the GTFS static cache.

Every public function here reads from :mod:`infotbm_mcp.db.schema` tables and
returns typed models from :mod:`infotbm_mcp.models`; nothing here knows
anything about MCP, and none of it triggers a download or an import (that is
:func:`infotbm_mcp.db.loader.ensure_ready`'s job, expected to run before
these functions are called).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date as DateType
from itertools import batched

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from infotbm_mcp.db import schema
from infotbm_mcp.db.search import search_stops_by_name
from infotbm_mcp.models import ROUTE_TYPE_TO_MODE, Line, ScheduledDeparture, Stop, TransportMode

#: Mean Earth radius, in metres, used by the haversine distance calculation.
_EARTH_RADIUS_M = 6_371_000.0
#: GTFS calendar.txt weekday columns, indexed by datetime.date.weekday() (0=Monday).
_WEEKDAY_COLUMNS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


class UnknownLineError(ValueError):
    """Raised when a line reference matches no route of the feed.

    A subclass of :class:`ValueError`, so existing callers keep working, but
    distinct enough that the MCP tools can turn exactly this case into a
    "no line matches" message without swallowing unrelated errors.
    """


def find_stops(
    engine: Engine,
    query: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    radius_m: float = 1000.0,
    limit: int = 10,
) -> list[Stop]:
    """Find stops by name or by proximity to a point.

    Exactly one search mode is used per call: `query` takes priority when
    given, otherwise `lat`/`lon` must both be provided.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    query : str or None, default None
        Free-text stop name or code, matched accent- and case-insensitively
        (see :mod:`infotbm_mcp.db.search`).
    lat : float or None, default None
        Latitude of the search point, in decimal degrees (WGS84).
    lon : float or None, default None
        Longitude of the search point, in decimal degrees (WGS84).
    radius_m : float, default 1000.0
        Search radius in metres, used only for a proximity search.
    limit : int, default 10
        Maximum number of stops returned.

    Returns
    -------
    list[Stop]
        Matching stops. For a name search, ordered by relevance (best match
        first). For a proximity search, ordered by distance and with
        :attr:`Stop.distance_m` filled in.

    Raises
    ------
    ValueError
        If neither `query` nor both `lat` and `lon` are given.
    """
    if query:
        stop_ids = search_stops_by_name(engine, query, limit=limit)
        if not stop_ids:
            return []
        rows_by_id = {row["stop_id"]: row for row in _fetch_stops_by_id(engine, stop_ids)}
        # search_stops_by_name already ranks by relevance; preserve that order.
        stops = [_row_to_stop(rows_by_id[sid]) for sid in stop_ids if sid in rows_by_id]
        return _attach_lines(engine, stops)

    if lat is not None and lon is not None:
        return _attach_lines(engine, _find_stops_near(engine, lat, lon, radius_m, limit))

    raise ValueError("find_stops requires either 'query' or both 'lat' and 'lon'")


def served_stations_near(
    engine: Engine, lat: float, lon: float, radius_m: float, limit: int
) -> list[Stop]:
    """List the places where a passenger can actually board around a point.

    Unlike :func:`find_stops`, platforms are folded into their parent station
    and stops without any service are dropped. A platform id would make
    ``plan_trip`` ignore the platforms facing it, and the feed is full of
    unserved technical stops that would otherwise rank first.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    lat : float
        Latitude of the search point, in decimal degrees (WGS84).
    lon : float
        Longitude of the search point, in decimal degrees (WGS84).
    radius_m : float
        Search radius in metres.
    limit : int
        Maximum number of stations returned.

    Returns
    -------
    list[Stop]
        Stations, or standalone stops, nearest first. :attr:`Stop.lines` is
        filled in, and :attr:`Stop.distance_m` is the distance to the closest
        platform.
    """
    # No limit here: a station and its platforms fill several rows, and any
    # number of unserved rows can come before the first served one.
    distances: dict[str, float | None] = {}
    for stop in _find_stops_near(engine, lat, lon, radius_m, limit=None):
        distances.setdefault(stop.parent_station or stop.id, stop.distance_m)

    # Looking up lines is the costly part, so go outwards batch by batch and
    # stop once enough served stations are found.
    served: list[Stop] = []
    for batch in batched(distances, limit * 4):
        rows_by_id = {row["stop_id"]: row for row in _fetch_stops_by_id(engine, batch)}
        stations = [
            _row_to_stop(rows_by_id[stop_id], distance_m=distances[stop_id])
            for stop_id in batch
            if stop_id in rows_by_id
        ]
        served += [stop for stop in _attach_lines(engine, stations) if stop.lines]
        if len(served) >= limit:
            break
    return served[:limit]


def _attach_lines(engine: Engine, stops: list[Stop]) -> list[Stop]:
    """Fill in :attr:`Stop.lines` for a batch of search results, in place.

    One lookup serves the whole batch, whatever its size: eleven
    "Quinconces" rows the model cannot otherwise tell apart is exactly the
    problem this exists to fix, and a per-stop query would multiply with the
    result count instead of staying constant.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    stops : list[Stop]
        Search results to annotate, mutated and returned for convenience.

    Returns
    -------
    list[Stop]
        The same `stops`, each with :attr:`Stop.lines` filled in (possibly
        empty, when a stop or station has no scheduled service on file).
    """
    lines_by_stop = _lines_by_stop(engine, stops)
    for stop in stops:
        stop.lines = lines_by_stop.get(stop.id, [])
    return stops


def _lines_by_stop(engine: Engine, stops: Sequence[Stop]) -> dict[str, list[str]]:
    """Look up which lines serve each of a set of stops, whatever their number.

    A parent station (``location_type == 1``) has no ``stop_times`` rows of
    its own, so its lines are the union of its child platforms' lines. The
    stations are expanded into platforms by a first, cheap query, rather than
    by an ``OR`` on ``stops.parent_station`` in the main one: that ``OR`` spans
    two tables, so SQLite cannot use the ``stop_id`` index and reads all two
    million ``stop_times`` rows (28 s measured, against 0.05 s this way).

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    stops : Sequence[Stop]
        Stops to look up, a mix of platforms and parent stations.

    Returns
    -------
    dict[str, list[str]]
        Maps each input stop's id to the short names of the lines serving
        it, ordered like :func:`list_lines` (numeric short names first, in
        numeric order, then alphabetic ones). A stop with no service on file
        is simply absent from the mapping.
    """
    # A platform can have two owners: itself *and* its station, when both are
    # results (a name search for "Quinconces" matches the station and its
    # "Quinconces - Quai A/B" platforms at once). Each must see the line.
    owners_by_platform: dict[str, set[str]] = {
        stop.id: {stop.id} for stop in stops if not stop.is_station
    }
    station_ids = {stop.id for stop in stops if stop.is_station}

    with engine.connect() as conn:
        if station_ids:
            children = sa.select(schema.stops.c.stop_id, schema.stops.c.parent_station).where(
                schema.stops.c.parent_station.in_(station_ids)
            )
            for stop_id, parent_station in conn.execute(children):
                owners_by_platform.setdefault(stop_id, set()).add(parent_station)
        if not owners_by_platform:
            return {}

        statement = (
            sa.select(
                schema.stop_times.c.stop_id,
                schema.routes.c.route_id,
                schema.routes.c.route_short_name,
            )
            .select_from(
                schema.stop_times.join(
                    schema.trips, schema.trips.c.trip_id == schema.stop_times.c.trip_id
                ).join(schema.routes, schema.routes.c.route_id == schema.trips.c.route_id)
            )
            .where(schema.stop_times.c.stop_id.in_(owners_by_platform))
            .distinct()
        )
        rows = conn.execute(statement).all()

    names_by_owner: dict[str, set[str]] = {}
    for stop_id, route_id, route_short_name in rows:
        for owner in owners_by_platform[stop_id]:
            names_by_owner.setdefault(owner, set()).add(route_short_name or route_id)

    return {
        owner: sorted(names, key=_line_sort_key) for owner, names in names_by_owner.items()
    }


def _fetch_stops_by_id(engine: Engine, stop_ids: Sequence[str]) -> list[Mapping]:
    """Fetch full stop rows for a set of stop_id values.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    stop_ids : Sequence[str]
        stop_id values to fetch.

    Returns
    -------
    list[Mapping]
        One row mapping per matching stop_id, in no particular order.
    """
    statement = sa.select(
        schema.stops.c.stop_id,
        schema.stops.c.stop_name,
        schema.stops.c.stop_code,
        schema.stops.c.stop_lat,
        schema.stops.c.stop_lon,
        schema.stops.c.location_type,
        schema.stops.c.parent_station,
    ).where(schema.stops.c.stop_id.in_(stop_ids))
    with engine.connect() as conn:
        return list(conn.execute(statement).mappings())


def _find_stops_near(
    engine: Engine, lat: float, lon: float, radius_m: float, limit: int | None
) -> list[Stop]:
    """Find stops within a radius of a point, sorted by distance.

    A bounding box is applied in SQL first (cheap, index-friendly, and
    generous enough to never miss a candidate), then exact great-circle
    distance is computed in Python and used both to filter to `radius_m` and
    to sort the final result.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    lat : float
        Latitude of the search point, in decimal degrees.
    lon : float
        Longitude of the search point, in decimal degrees.
    radius_m : float
        Search radius in metres.
    limit : int or None
        Maximum number of stops returned, or None for every stop in range.

    Returns
    -------
    list[Stop]
        Stops within `radius_m` of the point, nearest first, with
        :attr:`Stop.distance_m` set.
    """
    # 1 degree of latitude is ~111km everywhere; 1 degree of longitude
    # shrinks with cos(latitude). Clamping cos(lat) keeps the box finite near
    # the poles, though Bordeaux is nowhere near them.
    lat_delta = radius_m / 111_000.0
    lon_delta = radius_m / (111_000.0 * max(math.cos(math.radians(lat)), 0.01))

    statement = sa.select(
        schema.stops.c.stop_id,
        schema.stops.c.stop_name,
        schema.stops.c.stop_code,
        schema.stops.c.stop_lat,
        schema.stops.c.stop_lon,
        schema.stops.c.location_type,
        schema.stops.c.parent_station,
    ).where(
        schema.stops.c.stop_lat.is_not(None),
        schema.stops.c.stop_lon.is_not(None),
        schema.stops.c.stop_lat.between(lat - lat_delta, lat + lat_delta),
        schema.stops.c.stop_lon.between(lon - lon_delta, lon + lon_delta),
    )
    with engine.connect() as conn:
        candidates = conn.execute(statement).mappings().all()

    within_radius = []
    for row in candidates:
        distance = _haversine_m(lat, lon, row["stop_lat"], row["stop_lon"])
        if distance <= radius_m:
            within_radius.append((distance, row))
    within_radius.sort(key=lambda pair: pair[0])

    return [_row_to_stop(row, distance_m=distance) for distance, row in within_radius[:limit]]


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute the great-circle distance between two WGS84 points.

    Parameters
    ----------
    lat1, lon1 : float
        Latitude and longitude of the first point, in decimal degrees.
    lat2, lon2 : float
        Latitude and longitude of the second point, in decimal degrees.

    Returns
    -------
    float
        Distance between the two points, in metres.
    """
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    return 2 * _EARTH_RADIUS_M * math.asin(math.sqrt(a))


def _row_to_stop(row: Mapping, distance_m: float | None = None) -> Stop:
    """Convert a ``stops`` row mapping into a :class:`Stop` model.

    Parameters
    ----------
    row : Mapping
        Row with at least ``stop_id``, ``stop_name``, ``stop_code``,
        ``stop_lat``, ``stop_lon``, ``location_type`` and ``parent_station``.
    distance_m : float or None, default None
        Distance from a searched point, when this came from a proximity
        search.

    Returns
    -------
    Stop
        The corresponding model instance.
    """
    return Stop(
        id=row["stop_id"],
        name=row["stop_name"],
        code=row["stop_code"],
        lat=row["stop_lat"],
        lon=row["stop_lon"],
        is_station=row["location_type"] == 1,
        parent_station=row["parent_station"],
        distance_m=distance_m,
    )


def list_lines(engine: Engine, mode: TransportMode | None = None) -> list[Line]:
    """List commercial lines of the network, optionally filtered by mode.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    mode : TransportMode or None, default None
        When given, only lines of this mode (bus, tram, boat) are returned.

    Returns
    -------
    list[Line]
        Lines sorted the way riders expect: numeric short names in numeric
        order first (1, 2, ..., 11), then alphabetic ones (A, B, C, ...).
    """
    statement = sa.select(
        schema.routes.c.route_id,
        schema.routes.c.route_short_name,
        schema.routes.c.route_long_name,
        schema.routes.c.route_type,
        schema.routes.c.route_color,
    )
    with engine.connect() as conn:
        rows = conn.execute(statement).mappings().all()

    lines = []
    for row in rows:
        line_mode = ROUTE_TYPE_TO_MODE.get(row["route_type"], TransportMode.UNKNOWN)
        if mode is not None and line_mode != mode:
            continue
        lines.append(
            Line(
                id=row["route_id"],
                name=row["route_short_name"] or row["route_id"],
                long_name=row["route_long_name"],
                mode=line_mode,
                color=row["route_color"],
            )
        )
    lines.sort(key=lambda line: _line_sort_key(line.name))
    return lines


def _line_sort_key(name: str) -> tuple[int, int, str]:
    """Build a natural sort key for a line's short name.

    Parameters
    ----------
    name : str
        A line's short name, for example ``"11"`` or ``"B"``.

    Returns
    -------
    tuple[int, int, str]
        Numeric short names sort before alphabetic ones, then by their
        integer value; alphabetic short names sort alphabetically.
    """
    if name.isdigit():
        return (0, int(name), "")
    return (1, 0, name)


def _resolve_route_id(engine: Engine, line: str) -> str | None:
    """Resolve a line reference to its GTFS ``route_id``.

    Accepts either a ``route_id`` or a ``route_short_name`` (for example
    ``"60"`` or ``"B"`` both resolve to Bordeaux's tram B). The short name is
    matched case-insensitively, because people type "b" as readily as "B";
    an exact-case match is still tried first so it wins when two names
    differ only by case.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    line : str
        A ``route_id`` or a ``route_short_name``.

    Returns
    -------
    str or None
        The matching ``route_id``, or ``None`` if `line` matches neither.
    """
    with engine.connect() as conn:
        row = conn.execute(
            sa.select(schema.routes.c.route_id).where(schema.routes.c.route_id == line)
        ).first()
        if row is not None:
            return row[0]

        row = conn.execute(
            sa.select(schema.routes.c.route_id).where(schema.routes.c.route_short_name == line)
        ).first()
        if row is not None:
            return row[0]

        row = conn.execute(
            sa.select(schema.routes.c.route_id).where(
                sa.func.lower(schema.routes.c.route_short_name) == line.lower()
            )
        ).first()
        return row[0] if row is not None else None


def line_stops(
    engine: Engine, line: str, direction_id: int | None = None
) -> dict[int, list[Stop]]:
    """List a line's stops in order, grouped by direction.

    A line can vary its stop pattern from trip to trip (branches, partial
    runs); the trip serving the most stops is used as the representative
    pattern for each direction, which is a good stand-in for "the line's
    stops" in the common case of a simple back-and-forth line.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    line : str
        A ``route_id`` or a ``route_short_name`` (see :func:`_resolve_route_id`).
    direction_id : int or None, default None
        When given, only that GTFS direction (0 or 1) is returned.

    Returns
    -------
    dict[int, list[Stop]]
        Mapping of ``direction_id`` to its ordered stops, first to last.
        Only directions actually present in the feed (and matching
        `direction_id`, if given) are included.

    Raises
    ------
    UnknownLineError
        If `line` matches neither a ``route_id`` nor a ``route_short_name``.
    """
    route_id = _resolve_route_id(engine, line)
    if route_id is None:
        raise UnknownLineError(f"No line found matching route_id or short_name {line!r}")

    with engine.connect() as conn:
        direction_rows = conn.execute(
            sa.select(schema.trips.c.direction_id)
            .where(schema.trips.c.route_id == route_id)
            .distinct()
        ).all()
    directions = sorted({row[0] for row in direction_rows if row[0] is not None})
    if direction_id is not None:
        directions = [d for d in directions if d == direction_id]

    result: dict[int, list[Stop]] = {}
    for direction in directions:
        trip_id = _representative_trip(engine, route_id, direction)
        if trip_id is not None:
            result[direction] = _ordered_stops_for_trip(engine, trip_id)
    return result


def _representative_trip(engine: Engine, route_id: str, direction: int) -> str | None:
    """Pick the trip with the most stops for a route and direction.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    route_id : str
        GTFS ``route_id``.
    direction : int
        GTFS ``direction_id`` (0 or 1).

    Returns
    -------
    str or None
        The ``trip_id`` with the highest stop count for this route and
        direction, or ``None`` if there is no such trip.
    """
    statement = (
        sa.select(schema.stop_times.c.trip_id, sa.func.count().label("stop_count"))
        .select_from(
            schema.stop_times.join(
                schema.trips, schema.trips.c.trip_id == schema.stop_times.c.trip_id
            )
        )
        .where(schema.trips.c.route_id == route_id, schema.trips.c.direction_id == direction)
        .group_by(schema.stop_times.c.trip_id)
        .order_by(sa.desc("stop_count"))
        .limit(1)
    )
    with engine.connect() as conn:
        row = conn.execute(statement).first()
    return row[0] if row is not None else None


def _ordered_stops_for_trip(engine: Engine, trip_id: str) -> list[Stop]:
    """List a trip's stops in GTFS ``stop_sequence`` order.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    trip_id : str
        GTFS ``trip_id``.

    Returns
    -------
    list[Stop]
        Stops served by this trip, first to last.
    """
    statement = (
        sa.select(
            schema.stops.c.stop_id,
            schema.stops.c.stop_name,
            schema.stops.c.stop_code,
            schema.stops.c.stop_lat,
            schema.stops.c.stop_lon,
            schema.stops.c.location_type,
            schema.stops.c.parent_station,
        )
        .select_from(
            schema.stop_times.join(
                schema.stops, schema.stops.c.stop_id == schema.stop_times.c.stop_id
            )
        )
        .where(schema.stop_times.c.trip_id == trip_id)
        .order_by(schema.stop_times.c.stop_sequence)
    )
    with engine.connect() as conn:
        rows = conn.execute(statement).mappings().all()
    return [_row_to_stop(row) for row in rows]


def _stop_ids_in_scope(engine: Engine, stop_id: str) -> list[str]:
    """Expand a stop reference to the platform stop_ids to query.

    A parent station (``location_type == 1``) has no ``stop_times`` rows of
    its own in GTFS; vehicles stop at its child platforms instead, so this
    expands a parent station to its children. A plain stop or platform is
    returned as-is.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    stop_id : str
        A ``stop_id``, platform or parent station.

    Returns
    -------
    list[str]
        ``[stop_id]`` for a platform, or the list of child platform
        stop_ids for a parent station (falling back to ``[stop_id]`` if the
        station, unusually, has no children on file).

    Raises
    ------
    ValueError
        If `stop_id` does not exist in the cache.
    """
    return _stop_ids_in_scope_many(engine, [stop_id])


def _stop_ids_in_scope_many(engine: Engine, stop_ids: Sequence[str]) -> list[str]:
    """Expand several stop references at once, as :func:`_stop_ids_in_scope` does.

    Two queries whatever the number of references, instead of one or two per
    reference: a multi-platform stop would otherwise multiply round trips.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    stop_ids : Sequence[str]
        ``stop_id`` values, platforms or parent stations, in any mix.

    Returns
    -------
    list[str]
        The expanded platform stop_ids, in the order of `stop_ids`, each one
        listed once even when two references overlap.

    Raises
    ------
    ValueError
        If any of `stop_ids` does not exist in the cache.
    """
    wanted = list(dict.fromkeys(stop_ids))
    with engine.connect() as conn:
        location = {
            row.stop_id: row.location_type
            for row in conn.execute(
                sa.select(schema.stops.c.stop_id, schema.stops.c.location_type).where(
                    schema.stops.c.stop_id.in_(wanted)
                )
            )
        }
        missing = [stop_id for stop_id in wanted if stop_id not in location]
        if missing:
            raise ValueError(f"Unknown stop_id {missing[0]!r}")

        stations = [stop_id for stop_id in wanted if location[stop_id] == 1]
        children: dict[str, list[str]] = {}
        if stations:
            for row in conn.execute(
                sa.select(schema.stops.c.stop_id, schema.stops.c.parent_station).where(
                    schema.stops.c.parent_station.in_(stations)
                )
            ):
                children.setdefault(row.parent_station, []).append(row.stop_id)

    expanded: list[str] = []
    for stop_id in wanted:
        expanded.extend(children.get(stop_id) or [stop_id])
    return list(dict.fromkeys(expanded))


def routes_serving_stops(engine: Engine, stop_ids: Sequence[str]) -> set[str]:
    """Return the route_ids of every line with a scheduled call at any of these stops.

    Used to widen a stop-scoped alert filter to line-scoped alerts: the TBM
    feed's disruptions are documented to always carry a ``route_id``, never a
    ``stop_id`` (see :mod:`infotbm_mcp.sources.gtfs_rt`), so filtering
    ``service_alerts`` on stop identity alone would show nothing for a stop
    even when a line serving it is disrupted.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    stop_ids : Sequence[str]
        Platform stop_id values, already expanded from any parent station
        (see :func:`_stop_ids_in_scope_many` or ``resolve.StopGroup.ids``).

    Returns
    -------
    set[str]
        Distinct route_id values serving any of `stop_ids`. Empty when none
        of them has scheduled service on file.
    """
    if not stop_ids:
        return set()
    statement = (
        sa.select(schema.trips.c.route_id)
        .select_from(
            schema.stop_times.join(
                schema.trips, schema.trips.c.trip_id == schema.stop_times.c.trip_id
            )
        )
        .where(schema.stop_times.c.stop_id.in_(stop_ids))
        .distinct()
    )
    with engine.connect() as conn:
        return {row[0] for row in conn.execute(statement)}


def _active_service_ids(engine: Engine, service_date: DateType) -> set[str]:
    """Resolve which GTFS ``service_id`` values run on a given date.

    Combines the weekly pattern in ``calendar`` with the per-date exceptions
    in ``calendar_dates`` (``exception_type`` 1 adds a service on that date,
    2 removes it), exactly as the GTFS specification requires.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    service_date : datetime.date
        Calendar date to resolve.

    Returns
    -------
    set[str]
        Active ``service_id`` values for `service_date`.
    """
    date_str = service_date.strftime("%Y%m%d")
    weekday_column = schema.calendar.c[_WEEKDAY_COLUMNS[service_date.weekday()]]

    with engine.connect() as conn:
        base = conn.execute(
            sa.select(schema.calendar.c.service_id).where(
                schema.calendar.c.start_date <= date_str,
                schema.calendar.c.end_date >= date_str,
                weekday_column == 1,
            )
        ).all()
        added = conn.execute(
            sa.select(schema.calendar_dates.c.service_id).where(
                schema.calendar_dates.c.date == date_str,
                schema.calendar_dates.c.exception_type == 1,
            )
        ).all()
        removed = conn.execute(
            sa.select(schema.calendar_dates.c.service_id).where(
                schema.calendar_dates.c.date == date_str,
                schema.calendar_dates.c.exception_type == 2,
            )
        ).all()

    active = {row[0] for row in base}
    active |= {row[0] for row in added}
    active -= {row[0] for row in removed}
    return active


def timetable(
    engine: Engine,
    stop_id: str | Sequence[str],
    date: DateType,
    line: str | None = None,
    limit: int | None = None,
) -> list[ScheduledDeparture]:
    """List theoretical departures at a stop on a given date.

    If `stop_id` is a parent station, its child platforms' departures are
    included, so callers do not need to know which physical platform a rider
    will actually board from.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    stop_id : str or Sequence[str]
        A ``stop_id``, platform or parent station, or several of them. Every
        platform is merged into one query, so a whole stop group costs the
        same as a single platform.
    date : datetime.date
        Service date to query.
    line : str or None, default None
        When given, restricts results to this line (``route_id`` or
        ``route_short_name``, see :func:`_resolve_route_id`).
    limit : int or None, default None
        Maximum number of departures returned, earliest first. ``None``
        returns every departure of the day.

    Returns
    -------
    list[ScheduledDeparture]
        Departures ordered by ``departure_time`` ascending. GTFS extended
        times (past ``24:00:00``, for night service) sort correctly last,
        since the underlying column is zero-padded text.

    Raises
    ------
    ValueError
        If `stop_id` does not exist. :class:`UnknownLineError`, a subclass,
        if `line` is given but matches neither a ``route_id`` nor a
        ``route_short_name``.
    """
    references = [stop_id] if isinstance(stop_id, str) else list(stop_id)
    stop_ids = _stop_ids_in_scope_many(engine, references)
    # The line is resolved before the calendar check: an unknown line is a
    # caller mistake worth reporting even on a date with no service at all.
    route_id = None
    if line is not None:
        route_id = _resolve_route_id(engine, line)
        if route_id is None:
            raise UnknownLineError(f"No line found matching route_id or short_name {line!r}")

    active_services = _active_service_ids(engine, date)
    if not active_services:
        return []

    statement = (
        sa.select(
            schema.stop_times.c.departure_time,
            schema.stop_times.c.trip_id,
            schema.stop_times.c.stop_id,
            schema.stop_times.c.stop_sequence,
            schema.trips.c.trip_headsign,
            schema.trips.c.route_id,
            schema.routes.c.route_short_name,
            schema.routes.c.route_type,
        )
        .select_from(
            schema.stop_times.join(
                schema.trips, schema.trips.c.trip_id == schema.stop_times.c.trip_id
            ).join(schema.routes, schema.routes.c.route_id == schema.trips.c.route_id)
        )
        .where(
            schema.stop_times.c.stop_id.in_(stop_ids),
            schema.trips.c.service_id.in_(active_services),
        )
        .order_by(schema.stop_times.c.departure_time)
    )
    if route_id is not None:
        statement = statement.where(schema.trips.c.route_id == route_id)
    if limit is not None:
        statement = statement.limit(limit)

    with engine.connect() as conn:
        rows = conn.execute(statement).mappings().all()

    service_date_iso = date.isoformat()
    return [
        ScheduledDeparture(
            line_name=row["route_short_name"] or row["route_id"],
            line_id=row["route_id"],
            mode=ROUTE_TYPE_TO_MODE.get(row["route_type"], TransportMode.UNKNOWN),
            destination=row["trip_headsign"],
            departure_time=row["departure_time"],
            service_date=service_date_iso,
            trip_id=row["trip_id"],
            stop_id=row["stop_id"],
            stop_sequence=row["stop_sequence"],
        )
        for row in rows
    ]


def first_last_departure(
    engine: Engine, stop_id: str, date: DateType, line: str | None = None
) -> tuple[ScheduledDeparture | None, ScheduledDeparture | None]:
    """Return the first and last theoretical departures of a day at a stop.

    Reuses :func:`timetable`, which already orders departures correctly
    across the midnight boundary (a ``24:08:51`` departure is correctly
    treated as later than ``23:50:00`` on the same service day).

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.
    stop_id : str
        A ``stop_id``, platform or parent station.
    date : datetime.date
        Service date to query.
    line : str or None, default None
        When given, restricts results to this line (``route_id`` or
        ``route_short_name``).

    Returns
    -------
    tuple[ScheduledDeparture or None, ScheduledDeparture or None]
        ``(first, last)`` departures of the day, or ``(None, None)`` if
        nothing runs that day (no active service, or no service on `line`
        at this stop).

    Raises
    ------
    ValueError
        If `stop_id` does not exist. :class:`UnknownLineError`, a subclass,
        if `line` is given but matches neither a ``route_id`` nor a
        ``route_short_name``.
    """
    departures = timetable(engine, stop_id, date, line=line, limit=None)
    if not departures:
        return None, None
    return departures[0], departures[-1]


def feed_info(engine: Engine) -> dict:
    """Return the imported feed's version, validity and cache size.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Database holding the imported GTFS cache.

    Returns
    -------
    dict
        Keys ``feed_version``, ``feed_start_date``, ``feed_end_date``,
        ``imported_at``, ``stop_count`` and ``route_count``. The first four
        are ``None`` when no import has happened yet.
    """
    with engine.connect() as conn:
        meta_row = conn.execute(
            sa.select(
                schema.feed_meta.c.feed_version,
                schema.feed_meta.c.feed_start_date,
                schema.feed_meta.c.feed_end_date,
                schema.feed_meta.c.imported_at,
            ).where(schema.feed_meta.c.id == 1)
        ).mappings().first()
        stop_count = conn.execute(sa.select(sa.func.count()).select_from(schema.stops)).scalar()
        route_count = conn.execute(
            sa.select(sa.func.count()).select_from(schema.routes)
        ).scalar()

    return {
        "feed_version": meta_row["feed_version"] if meta_row else None,
        "feed_start_date": meta_row["feed_start_date"] if meta_row else None,
        "feed_end_date": meta_row["feed_end_date"] if meta_row else None,
        "imported_at": meta_row["imported_at"] if meta_row else None,
        "stop_count": stop_count,
        "route_count": route_count,
    }
