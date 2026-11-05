"""Bordeaux Métropole open-data bonus layers: VCub bikes and car parks.

Like ``saeiv.py``, this is a thin GeoJSON slice of the same XtraData family
(:data:`infotbm_mcp.config.SAEIV_BASE`), gated on the same optional
``BM_API_TOKEN`` (:mod:`infotbm_mcp.sources._xtradata` holds what both
modules share: the token gate and the request/error-handling plumbing).
Two layers are exposed:

- ``CI_VCUB_P``: V³ (VCub) self-service bike station occupancy.
- ``ST_PARK_P``: car park occupancy, which mixes ordinary paid car parks with
  the network's parc-relais (P+R); ``ta_type`` (or a non-zero ``np_pr``, the
  count of spaces reserved for P+R use) is what tells the two apart, since
  the layer carries no dedicated boolean for it.

Layer names and field names were first checked against Bordeaux Métropole's
public opendatasoft mirror of the same two datasets (``ci_vcub_p``/``st_park_p``
on ``opendata.bordeaux-metropole.fr``, which needs no key), then confirmed on
2026-11-05 against the key-gated XtraData endpoint itself with a real
``BM_API_TOKEN``: both layers answer, and every field read below is present.
A future rename would still show up as an XtraData "unknown layer" style
failure, which this module treats as a harmless empty result (see the module
docstring of :mod:`infotbm_mcp.sources.saeiv` on why nothing here ever
raises).

Like SAEIV, every public function degrades to an empty list rather than
raising: an outage in this module must never take down a departure board.
"""

from __future__ import annotations

import logging
from typing import Any

from ..cache import TTLCache, get_shared_client
from ..config import Settings
from ..errors import XtraDataError
from ..geo import haversine_m
from ..models import BikeStation, ParkingLot
from ..source_quality import QualityList
from . import _xtradata

logger = logging.getLogger("infotbm_mcp.sources.bm_opendata")

# XtraData layer names; see the module docstring for how they were verified.
_BIKES_LAYER = "CI_VCUB_P"
_PARKINGS_LAYER = "ST_PARK_P"

# Bordeaux Métropole refreshes both datasets upstream every ~2.5 minutes; a 60
# second cache more than halves the request volume without staling an answer
# a passenger would notice, and keeps this bonus layer from adding its own
# round trip to every single tool call.
_TTL_SECONDS = 60.0

_cache = TTLCache()

# Re-exported under its established name (see saeiv.py) so callers only ever
# import one is_enabled per source module, not one per shared helper.
is_enabled = _xtradata.is_enabled

def _to_int(value: Any) -> int | None:
    """Coerce an XtraData numeric field to ``int``, tolerating strings.

    Parameters
    ----------
    value : Any
        Raw field value. XtraData is inconsistent about numeric typing: the
        live opendatasoft mirror returns ``nbclassiq`` as a string
        (``"3"``) but ``nbelec`` as a number (``0``) in the very same
        feature.

    Returns
    -------
    int or None
        The parsed integer, or None when the value is missing or not a
        number-like thing.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _row_to_bike_station(row: dict[str, Any]) -> BikeStation | None:
    """Build a :class:`BikeStation` from one CI_VCUB_P feature.

    Parameters
    ----------
    row : dict
        Feature properties merged with ``lat``/``lon``, as
        :func:`infotbm_mcp.sources._xtradata.fetch_layer` returns them.

    Returns
    -------
    BikeStation or None
        None when the row lacks an identifier or a position: a station this
        source cannot place on a map is not a usable answer to "bikes near
        me".
    """
    gid = row.get("gid")
    lat, lon = row.get("lat"), row.get("lon")
    if gid is None or lat is None or lon is None:
        return None

    classic = _to_int(row.get("nbclassiq"))
    electric = _to_int(row.get("nbelec"))
    # nbvelos is the station's own reported total; fall back to summing the
    # split when it is missing, rather than reporting no bikes at all.
    total = _to_int(row.get("nbvelos"))
    if total is None:
        total = (classic or 0) + (electric or 0)

    return BikeStation(
        id=str(gid),
        name=row.get("nom") or f"Station {gid}",
        lat=float(lat),
        lon=float(lon),
        bikes_available=total,
        classic_bikes_available=classic,
        electric_bikes_available=electric,
        docks_available=_to_int(row.get("nbplaces")) or 0,
        status=row.get("etat"),
    )


def _row_to_parking(row: dict[str, Any]) -> ParkingLot | None:
    """Build a :class:`ParkingLot` from one ST_PARK_P feature.

    Parameters
    ----------
    row : dict
        Feature properties merged with ``lat``/``lon``, as
        :func:`infotbm_mcp.sources._xtradata.fetch_layer` returns them.

    Returns
    -------
    ParkingLot or None
        None when the row lacks an identifier or a position.
    """
    gid = row.get("gid")
    lat, lon = row.get("lat"), row.get("lon")
    if gid is None or lat is None or lon is None:
        return None

    # ta_type is the documented way a parc-relais is tagged
    # ("PAYANT_TARIF_PARC_RELAIS"); np_pr (spaces reserved for P+R use) is
    # kept as a fallback since it was observed to be set consistently on the
    # live P+R records even when ta_type were to read differently.
    ta_type = str(row.get("ta_type") or "")
    is_pr = "PARC_RELAIS" in ta_type.upper() or (_to_int(row.get("np_pr")) or 0) > 0

    return ParkingLot(
        id=str(gid),
        name=row.get("nom") or f"Parking {gid}",
        lat=float(lat),
        lon=float(lon),
        capacity=_to_int(row.get("np_total")),
        free_spaces=_to_int(row.get("libres")),
        is_park_and_ride=is_pr,
        status=row.get("etat"),
    )


async def _fetch_rows(
    settings: Settings, layer: str, cache_key: str, *, observed_at_field: str | None = None
) -> list[dict[str, Any]]:
    """Fetch cached rows, preserving unavailable quality on failed retrievals.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    layer : str
        XtraData layer name.
    cache_key : str
        Cache key namespace for this layer; the token is folded in so
        distinct tokens never share a cached answer.
    observed_at_field : str, optional
        Property forwarded to :func:`_xtradata.fetch_layer` as the feed
        refresh time. Only the bike layer sets it: the park layer's date is
        a per-record edit date.

    Returns
    -------
    list of dict
        Raw feature rows, or an empty list when SAEIV is disabled or the
        request failed (:func:`_xtradata.fetch_layer` already logs the
        reason).
    """
    if not is_enabled(settings):
        return []
    client = await get_shared_client()

    async def fetch() -> list[dict[str, Any]]:
        return await _xtradata.fetch_layer(
            settings, client, layer, observed_at_field=observed_at_field
        )

    try:
        return await _cache.get_or_set(f"{cache_key}:{settings.saeiv_token}", _TTL_SECONDS, fetch)
    except XtraDataError as exc:
        return QualityList([], quality=exc.quality)


def _rank[T: (BikeStation, ParkingLot)](
    items: list[T],
    latitude: float | None,
    longitude: float | None,
    radius_m: float | None,
    limit: int,
) -> list[T]:
    """Filter to a radius and sort by distance, or just cap the list.

    Parameters
    ----------
    items : list
        Candidate :class:`BikeStation` or :class:`ParkingLot` entries.
    latitude, longitude : float or None
        Reference point. When either is missing, no distance is computed and
        the input order (alphabetical, set by the callers below) is kept.
    radius_m : float or None
        Maximum distance from the reference point, in metres. Ignored
        without a reference point.
    limit : int
        Maximum number of entries returned.

    Returns
    -------
    list
        At most ``limit`` entries, nearest first when a position was given.
    """
    if latitude is None or longitude is None:
        return items[:limit]

    with_distance = [
        item.model_copy(update={"distance_m": haversine_m(latitude, longitude, item.lat, item.lon)})
        for item in items
    ]
    if radius_m is not None:
        with_distance = [item for item in with_distance if item.distance_m <= radius_m]
    with_distance.sort(key=lambda item: item.distance_m)
    return with_distance[:limit]


async def bike_stations(
    settings: Settings,
    latitude: float | None = None,
    longitude: float | None = None,
    radius_m: float | None = None,
    limit: int = 10,
) -> list[BikeStation]:
    """List V³ (VCub) bike stations, optionally around a position.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    latitude, longitude : float, optional
        Reference point to search around. Without one, stations are listed
        alphabetically instead of by distance.
    radius_m : float, optional
        Maximum distance from the reference point, in metres. Ignored
        without a reference point.
    limit : int
        Maximum number of stations returned.

    Returns
    -------
    list of BikeStation
        Nearest first when a position was given, else alphabetical. Empty
        when disabled, unreachable, or the token is rejected — never raises.
    """
    rows = await _fetch_rows(
        settings, _BIKES_LAYER, "bm_opendata:bikes", observed_at_field="mdate"
    )
    stations = sorted(
        (s for row in rows if (s := _row_to_bike_station(row)) is not None),
        key=lambda s: s.name,
    )
    result = _rank(stations, latitude, longitude, radius_m, limit)
    return QualityList(result, quality=rows.quality) if isinstance(rows, QualityList) else result


async def park_and_ride(
    settings: Settings,
    latitude: float | None = None,
    longitude: float | None = None,
    radius_m: float | None = None,
    limit: int = 10,
    *,
    park_and_ride_only: bool = True,
) -> list[ParkingLot]:
    """List car parks tracked by Bordeaux Métropole, optionally around a position.

    Parameters
    ----------
    settings : Settings
        Runtime configuration.
    latitude, longitude : float, optional
        Reference point to search around. Without one, parkings are listed
        alphabetically instead of by distance.
    radius_m : float, optional
        Maximum distance from the reference point, in metres. Ignored
        without a reference point.
    limit : int
        Maximum number of parkings returned.
    park_and_ride_only : bool
        When True (the default), only parc-relais (P+R) are returned: the
        ST_PARK_P layer otherwise mixes them with ordinary paid car parks
        that have nothing to do with public transport.

    Returns
    -------
    list of ParkingLot
        Nearest first when a position was given, else alphabetical. Empty
        when disabled, unreachable, or the token is rejected — never raises.
    """
    rows = await _fetch_rows(settings, _PARKINGS_LAYER, "bm_opendata:parkings")
    parkings = sorted(
        (p for row in rows if (p := _row_to_parking(row)) is not None),
        key=lambda p: p.name,
    )
    if park_and_ride_only:
        parkings = [p for p in parkings if p.is_park_and_ride]
    result = _rank(parkings, latitude, longitude, radius_m, limit)
    return QualityList(result, quality=rows.quality) if isinstance(rows, QualityList) else result
