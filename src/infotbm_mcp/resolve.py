"""Turn what a person wrote into the stops and modes the sources need.

This module exists because of a mismatch nobody warns you about: a passenger
says "Quinconces", but the TBM feed has eleven stops by that name, spread over
several parent stations, and SIRI only answers for individual platforms, never
for a parent station. Asking about a single platform therefore shows a
fraction of the traffic, and picking the wrong one shows none of what was
asked for.

So a name resolves to a *group* of platforms, ranked by how much service they
actually see, and the tools query the group.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Engine, exists, func, select

from .db import schema
from .db.search import normalize_name
from .models import ROUTE_TYPE_TO_MODE, Stop, TransportMode

# Querying more platforms costs one SIRI request each, in parallel. Six covers
# even a large interchange like Quinconces without turning one question into a
# burst of requests.
DEFAULT_GROUP_SIZE = 6


@dataclass(frozen=True)
class StopGroup:
    """A set of platforms a passenger would think of as one stop.

    Attributes
    ----------
    name : str
        Display name shared by the platforms, for example ``"Quinconces"``.
    stops : list of Stop
        Platforms, most-served first.
    """

    name: str
    stops: list[Stop]

    @property
    def ids(self) -> list[str]:
        """Return the platform identifiers.

        Returns
        -------
        list of str
            GTFS stop_id of each platform in the group.
        """
        return [stop.id for stop in self.stops]

    @property
    def primary(self) -> Stop:
        """Return the busiest platform of the group.

        Returns
        -------
        Stop
            The first platform, which is the most-served one.
        """
        return self.stops[0]


class AmbiguousStopError(ValueError):
    """A partial name identifies several served stop groups.

    Attributes
    ----------
    reference : str
        The ambiguous user input.
    candidates : list of StopGroup
        Bounded alternatives, ordered deterministically.
    """

    def __init__(self, reference: str, candidates: list[StopGroup]) -> None:
        """Store the original reference and its served alternatives."""
        self.reference = reference
        self.candidates = candidates
        super().__init__(f"Ambiguous stop reference: {reference}")


def stop_group_candidates(
    engine: Engine,
    reference: str,
    limit: int = 5,
    *,
    platform_limit: int = DEFAULT_GROUP_SIZE,
) -> list[StopGroup]:
    """Return bounded alternatives for a name, keeping unrelated stops apart.

    Parameters
    ----------
    engine : Engine
        GTFS cache database.
    reference : str
        Identifier, code, exact name or partial name.
    limit : int
        Maximum alternatives, capped at ten.
    platform_limit : int
        Maximum served platforms per alternative.

    Returns
    -------
    list of StopGroup
        Exact references produce the compatible resolved group. Partial names
        produce separate physical stations, shortest name first.
    """
    reference = reference.strip()
    wanted = normalize_name(reference)
    if not wanted or limit <= 0:
        return []
    limit = min(limit, 10)
    with engine.connect() as conn:
        exact = conn.execute(
            select(schema.stops.c.stop_id).where(
                (schema.stops.c.stop_id == reference)
                | (func.lower(schema.stops.c.stop_code) == reference.lower())
                | (schema.stops.c.name_normalized == wanted)
            ).limit(1)
        ).first()
        if exact is not None:
            group = stop_group(engine, reference, platform_limit)
            return [group] if group else []
        station = func.coalesce(schema.stops.c.parent_station, schema.stops.c.stop_id)
        served = exists().where(schema.stop_times.c.stop_id == schema.stops.c.stop_id)
        rows = list(conn.execute(
            select(station.label("station"), func.min(schema.stops.c.stop_name).label("name"))
            .where(schema.stops.c.name_normalized.contains(wanted, autoescape=True), served)
            .group_by(station)
            .order_by(
                func.min(func.length(schema.stops.c.name_normalized)),
                func.min(schema.stops.c.name_normalized), station,
            ).limit(limit)
        ))
    candidates = []
    for row in rows:
        group = stop_group(engine, row.station, platform_limit)
        if group is not None:
            candidates.append(group)
    return candidates


def _row_to_stop(row) -> Stop:
    """Build a :class:`Stop` from a database row.

    Parameters
    ----------
    row : sqlalchemy.Row
        Row carrying the stop columns.

    Returns
    -------
    Stop
        The corresponding model.
    """
    return Stop(
        id=row.stop_id,
        name=row.stop_name,
        code=getattr(row, "stop_code", None),
        lat=row.stop_lat,
        lon=row.stop_lon,
        is_station=bool(row.location_type),
        parent_station=row.parent_station,
    )


def _served_platforms(engine: Engine, *, normalized: str | None = None,
                      ids: list[str] | None = None,
                      limit: int = DEFAULT_GROUP_SIZE) -> list[Stop]:
    """List platforms that actually see service, most-served first.

    Parameters
    ----------
    engine : Engine
        Database holding the imported GTFS cache.
    normalized : str, optional
        Normalised stop name to match exactly against ``name_normalized``,
        so "Bègles" and "Begles" name the same platforms.
    ids : list of str, optional
        Explicit platform identifiers to rank.
    limit : int
        Maximum number of platforms returned.

    Returns
    -------
    list of Stop
        Platforms ordered by number of scheduled calls, descending. Platforms
        with no service at all are dropped: a stop nothing serves is never the
        answer to "when is the next departure".
    """
    served = func.count(schema.stop_times.c.trip_id).label("calls")
    query = (
        select(
            schema.stops.c.stop_id,
            schema.stops.c.stop_name,
            schema.stops.c.stop_code,
            schema.stops.c.stop_lat,
            schema.stops.c.stop_lon,
            schema.stops.c.location_type,
            schema.stops.c.parent_station,
            served,
        )
        .select_from(
            schema.stops.outerjoin(
                schema.stop_times, schema.stops.c.stop_id == schema.stop_times.c.stop_id
            )
        )
        .group_by(schema.stops.c.stop_id)
        .having(served > 0)
        .order_by(served.desc())
        .limit(limit)
    )
    if normalized is not None:
        query = query.where(schema.stops.c.name_normalized == normalized)
    if ids:
        query = query.where(schema.stops.c.stop_id.in_(ids))

    with engine.connect() as conn:
        return [_row_to_stop(row) for row in conn.execute(query)]


def _children_of(engine: Engine, station_id: str, limit: int) -> list[Stop]:
    """Return the served platforms belonging to a parent station.

    Parameters
    ----------
    engine : Engine
        Database holding the imported GTFS cache.
    station_id : str
        Identifier of the parent station.
    limit : int
        Maximum number of platforms returned.

    Returns
    -------
    list of Stop
        Platforms of that station, most-served first.
    """
    with engine.connect() as conn:
        ids = [
            row.stop_id
            for row in conn.execute(
                select(schema.stops.c.stop_id).where(
                    schema.stops.c.parent_station == station_id
                )
            )
        ]
    return _served_platforms(engine, ids=ids, limit=limit) if ids else []


def stop_group(
    engine: Engine, reference: str, limit: int = DEFAULT_GROUP_SIZE
) -> StopGroup | None:
    """Resolve a user-supplied reference into a group of platforms.

    Resolution order, most specific first: an exact stop identifier, a parent
    station (expanded to its platforms), an exact stop code, an exact name,
    then an unambiguous partial name match. Names are compared through
    :func:`~infotbm_mcp.db.search.normalize_name`, like ``find_stop``, so
    accents and case never decide whether a stop resolves.

    Parameters
    ----------
    engine : Engine
        Database holding the imported GTFS cache.
    reference : str
        A stop_id, a stop code, or a stop name such as ``"Quinconces"``.
    limit : int
        Maximum number of platforms in the group.

    Returns
    -------
    StopGroup or None
        The resolved group, or None when nothing matches.

    Raises
    ------
    AmbiguousStopError
        A partial name identifies multiple served physical stop groups.
    """
    reference = reference.strip()
    if not reference:
        return None

    with engine.connect() as conn:
        exact = conn.execute(
            select(
                schema.stops.c.stop_id,
                schema.stops.c.stop_name,
                schema.stops.c.stop_code,
                schema.stops.c.stop_lat,
                schema.stops.c.stop_lon,
                schema.stops.c.location_type,
                schema.stops.c.parent_station,
            ).where(schema.stops.c.stop_id == reference)
        ).first()

    if exact is not None:
        stop = _row_to_stop(exact)
        if stop.is_station:
            # A station is a container; SIRI only answers for its platforms.
            children = _children_of(engine, stop.id, limit)
            if children:
                return StopGroup(name=stop.name, stops=children)
        return StopGroup(name=stop.name, stops=[stop])

    wanted = normalize_name(reference)
    columns = (schema.stops.c.stop_name, schema.stops.c.name_normalized)
    with engine.connect() as conn:
        hit = conn.execute(
            select(*columns).where(func.lower(schema.stops.c.stop_code) == reference.lower())
        ).first()

        if hit is None and wanted:
            # Exact name first, so "Gambetta" does not lose to "Gambetta - Madère".
            hit = conn.execute(
                select(*columns).where(schema.stops.c.name_normalized == wanted).limit(1)
            ).first()

    if hit is None:
        candidates = stop_group_candidates(engine, reference, platform_limit=limit)
        if len(candidates) > 1:
            raise AmbiguousStopError(reference, candidates)
        return candidates[0] if candidates else None

    normalized = hit.name_normalized or normalize_name(hit.stop_name)
    platforms = _served_platforms(engine, normalized=normalized, limit=limit)
    if not platforms:
        return None
    return StopGroup(name=hit.stop_name, stops=platforms)


def mode_lookup(engine: Engine) -> tuple[dict[str, TransportMode], dict[str, TransportMode]]:
    """Build maps from route identifier and from line name to mode of transport.

    The real-time sources report a line without saying whether it is a tram, a
    bus or a boat, so "B" would print as "Line B" instead of "Tram B". These
    maps put the mode back.

    Parameters
    ----------
    engine : Engine
        Database holding the imported GTFS cache.

    Returns
    -------
    tuple of dict
        ``(route_id -> mode, lowercased short name -> mode)``. A short name is
        only included when every route sharing it has the same mode, so an
        ambiguous name degrades to unknown rather than to a wrong guess.
    """
    by_id: dict[str, TransportMode] = {}
    by_name: dict[str, list[TransportMode]] = {}

    with engine.connect() as conn:
        rows = conn.execute(
            select(
                schema.routes.c.route_id,
                schema.routes.c.route_short_name,
                schema.routes.c.route_type,
            )
        ).all()

    for row in rows:
        mode = ROUTE_TYPE_TO_MODE.get(row.route_type, TransportMode.UNKNOWN)
        by_id[row.route_id] = mode
        if row.route_short_name:
            by_name.setdefault(row.route_short_name.lower(), []).append(mode)

    unambiguous = {
        name: modes[0] for name, modes in by_name.items() if len(set(modes)) == 1
    }
    return by_id, unambiguous
