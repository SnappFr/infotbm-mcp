"""Typed models shared by the data sources and the MCP tools.

These models are the contract between layers: sources produce them, tools
serialise them. They are deliberately flat and free of upstream jargon, so the
output a language model reads never mentions ``MonitoredStopVisit`` or
``rs_sv_ligne_a``.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class TransportMode(StrEnum):
    """Mode of transport, normalised across every upstream source.

    GTFS ``route_type`` maps as 0 to :attr:`TRAM`, 3 to :attr:`BUS` and 4 to
    :attr:`BOAT`; the TBM network uses no other value.
    """

    TRAM = "tram"
    BUS = "bus"
    BOAT = "boat"
    UNKNOWN = "unknown"


# GTFS route_type values actually present in the Bordeaux feed. Anything else
# falls back to UNKNOWN rather than raising: a new mode should not break a tool.
ROUTE_TYPE_TO_MODE: dict[int, TransportMode] = {
    0: TransportMode.TRAM,
    3: TransportMode.BUS,
    4: TransportMode.BOAT,
}


class Stop(BaseModel):
    """A stop or a parent station of the TBM network."""

    id: str = Field(description="GTFS stop_id, the identifier every other tool expects")
    name: str = Field(description="Human-readable stop name, for example 'Quinconces'")
    code: str | None = Field(default=None, description="Public stop code printed on the pole")
    lat: float | None = None
    lon: float | None = None
    is_station: bool = Field(
        default=False,
        description="True for a parent station grouping several physical stops",
    )
    parent_station: str | None = Field(
        default=None, description="Identifier of the parent station, when this is a platform"
    )
    distance_m: float | None = Field(
        default=None, description="Distance from the searched point, when searching by position"
    )
    lines: list[str] = Field(
        default_factory=list,
        description=(
            "Short names of the lines serving this stop, in list_lines order. "
            "Empty when not filled in by the caller (only find_stop and find_place do)."
        ),
    )


class Place(BaseModel):
    """An address or a landmark, with the stops around it."""

    name: str = Field(description="Full address, or landmark name followed by its city")
    kind: str | None = Field(
        default=None, description="What it is, as IGN names it: 'housenumber', 'musée', 'parking'"
    )
    lat: float
    lon: float
    score: float = Field(description="Match confidence from the geocoder, between 0 and 1")
    stops: list[Stop] = Field(
        default_factory=list, description="Served stops within the search radius, nearest first"
    )


class Line(BaseModel):
    """A commercial line of the network."""

    id: str = Field(description="GTFS route_id")
    name: str = Field(description="Short name as displayed on vehicles, for example 'B' or '11'")
    long_name: str | None = Field(default=None, description="Full descriptive name")
    mode: TransportMode = TransportMode.UNKNOWN
    color: str | None = Field(default=None, description="Hex colour without the leading '#'")


class Departure(BaseModel):
    """A real-time departure at a stop.

    ``expected`` is the live prediction and ``scheduled`` the timetable value.
    Both are present whenever upstream provides them; :attr:`delay_seconds` is
    derived from the pair rather than trusted from a separate field.
    """

    line_name: str
    line_id: str | None = None
    mode: TransportMode = TransportMode.UNKNOWN
    destination: str | None = Field(default=None, description="Headsign shown to passengers")
    scheduled: datetime | None = None
    expected: datetime | None = None
    delay_seconds: int | None = None
    delay_is_estimate: bool = False
    cancelled: bool = False
    realtime: bool = Field(
        default=True,
        description="False when the entry falls back to the static timetable",
    )
    vehicle_id: str | None = None


class ScheduledDeparture(BaseModel):
    """A timetable entry, independent of any real-time information."""

    line_name: str
    line_id: str
    mode: TransportMode = TransportMode.UNKNOWN
    destination: str | None = None
    departure_time: str = Field(
        description=(
            "GTFS departure time as written in the feed, which may exceed 24:00:00 "
            "for night service (for example '24:08:51' means 00:08:51 the next day)"
        )
    )
    service_date: str = Field(description="Service date in ISO format, YYYY-MM-DD")
    trip_id: str
    stop_id: str | None = None
    stop_sequence: int | None = None


def gtfs_seconds(gtfs_time: str) -> int:
    """Count the seconds a GTFS time lies after the start of its service day.

    Parameters
    ----------
    gtfs_time : str
        ``HH:MM:SS`` as written in the feed, hours possibly 24 or more.

    Returns
    -------
    int
        Seconds since the service day's origin, so ``"24:08:51"`` is 87 331.
        Arithmetic (a transfer margin, a ride duration) needs a number, and a
        count of seconds keeps night runs past 24:00 in order where a
        ``datetime.time`` could not even represent them.
    """
    hours, minutes, seconds = (int(part) for part in gtfs_time.split(":"))
    return hours * 3600 + minutes * 60 + seconds


def gtfs_text(seconds: int) -> str:
    """Write seconds since the service day origin back as a GTFS time.

    Parameters
    ----------
    seconds : int
        Seconds, possibly beyond 24 h.

    Returns
    -------
    str
        Zero-padded ``HH:MM:SS``, the inverse of :func:`gtfs_seconds`. The
        padding is what makes it compare correctly as text against
        ``stop_times.departure_time`` even past ``24:00:00``.
    """
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


class TripLeg(BaseModel):
    """One ride on one vehicle, from boarding to alighting, from the timetable."""

    line_name: str
    line_id: str
    mode: TransportMode = TransportMode.UNKNOWN
    destination: str | None = Field(
        default=None, description="Headsign, or the trip's last stop when it has none"
    )
    trip_id: str
    board_stop_id: str
    board_stop_name: str
    departure_time: str = Field(description="GTFS departure time at the boarding stop")
    alight_stop_id: str
    alight_stop_name: str
    arrival_time: str = Field(description="GTFS arrival time at the alighting stop")


class Itinerary(BaseModel):
    """A concrete journey between two stops: one leg, or two with a transfer.

    Times stay GTFS strings (possibly past 24:00) on the legs; the properties
    below derive what a passenger compares, in seconds, from those strings.
    """

    service_date: str = Field(description="Service date in ISO format, YYYY-MM-DD")
    legs: list[TripLeg]

    @property
    def departure_time(self) -> str:
        """Return the GTFS time the first vehicle leaves.

        Returns
        -------
        str
            Departure time of the first leg.
        """
        return self.legs[0].departure_time

    @property
    def arrival_time(self) -> str:
        """Return the GTFS time the last vehicle arrives.

        Returns
        -------
        str
            Arrival time of the last leg.
        """
        return self.legs[-1].arrival_time

    @property
    def transfers(self) -> int:
        """Return how many times the passenger changes vehicle.

        Returns
        -------
        int
            Zero for a direct trip.
        """
        return len(self.legs) - 1

    @property
    def duration_seconds(self) -> int:
        """Return the door-to-door time from first boarding to last alighting.

        Returns
        -------
        int
            Seconds, waits at the transfer included.
        """
        return gtfs_seconds(self.arrival_time) - gtfs_seconds(self.departure_time)

    @property
    def transfer_waits(self) -> list[int]:
        """Return the wait at each transfer, in order.

        Returns
        -------
        list of int
            Seconds between alighting one leg and boarding the next.
        """
        return [
            gtfs_seconds(after.departure_time) - gtfs_seconds(before.arrival_time)
            for before, after in zip(self.legs, self.legs[1:], strict=False)
        ]


class VehiclePosition(BaseModel):
    """Live position of a vehicle in service."""

    vehicle_id: str
    label: str | None = Field(default=None, description="Vehicle number displayed on the body")
    line_name: str | None = None
    line_id: str | None = None
    mode: TransportMode = TransportMode.UNKNOWN
    destination: str | None = None
    lat: float
    lon: float
    bearing: float | None = Field(default=None, description="Heading in degrees, 0 is north")
    speed_kmh: float | None = None
    status: str | None = Field(
        default=None, description="For example 'in_transit_to' or 'stopped_at'"
    )
    current_stop: str | None = Field(default=None, description="Name of the stop being served")
    next_stop: str | None = None
    delay_seconds: int | None = Field(
        default=None, description="Only available with SAEIV enrichment"
    )
    wheelchair_accessible: bool | None = Field(
        default=None, description="Only available with SAEIV enrichment"
    )
    timestamp: datetime | None = None


class ServiceAlert(BaseModel):
    """A disruption published on the network.

    Every alert observed live on the TBM feed scopes to lines only, but the
    GTFS-RT specification also allows an ``informed_entity`` to name a stop
    directly, so :attr:`stop_ids` is kept (usually empty) rather than assumed
    unused. ``service_alerts(stop=...)`` and the ``next_departures`` alerts
    section both widen a stop filter to the lines serving that stop, since
    that is how disruptions are scoped in practice.
    """

    id: str
    header: str
    description: str | None = None
    effect: str | None = Field(default=None, description="GTFS-RT effect, for example 'DETOUR'")
    cause: str | None = None
    line_ids: list[str] = Field(default_factory=list)
    line_names: list[str] = Field(default_factory=list)
    stop_ids: list[str] = Field(
        default_factory=list,
        description="GTFS stop_id values named directly by informed_entity, usually empty",
    )
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    url: str | None = None


class BikeStation(BaseModel):
    """A V³ (VCub) self-service bike station.

    Sourced from Bordeaux Métropole's open data (``CI_VCUB_P`` XtraData
    layer), gated on ``BM_API_TOKEN`` like the SAEIV enrichment.
    """

    id: str = Field(description="XtraData station identifier (gid)")
    name: str
    lat: float
    lon: float
    bikes_available: int = Field(description="Total bikes ready to rent, classic and electric")
    classic_bikes_available: int | None = Field(
        default=None, description="Classic bikes ready to rent, when the station reports the split"
    )
    electric_bikes_available: int | None = Field(
        default=None, description="Electric bikes ready to rent, when the station reports the split"
    )
    docks_available: int = Field(description="Free docks available to return a bike")
    status: str | None = Field(
        default=None, description="XtraData 'etat', for example 'CONNECTEE' when reporting live"
    )
    distance_m: float | None = Field(
        default=None, description="Distance from the searched point, when searching by position"
    )


class ParkingLot(BaseModel):
    """A car park tracked by Bordeaux Métropole, park-and-ride or not.

    Sourced from the ``ST_PARK_P`` XtraData layer, which mixes ordinary paid
    car parks with the network's parc-relais (P+R); :attr:`is_park_and_ride`
    tells the two apart.
    """

    id: str = Field(description="XtraData parking identifier (gid)")
    name: str
    lat: float
    lon: float
    capacity: int | None = Field(default=None, description="Total number of spaces")
    free_spaces: int | None = Field(default=None, description="Spaces currently free")
    is_park_and_ride: bool = Field(
        default=False,
        description="True for a parc-relais (P+R), as opposed to an ordinary paid car park",
    )
    status: str | None = Field(
        default=None, description="XtraData 'etat', for example 'LIBRE' or 'COMPLET'"
    )
    distance_m: float | None = Field(
        default=None, description="Distance from the searched point, when searching by position"
    )


class FeedHealth(BaseModel):
    """Freshness of a single upstream feed."""

    name: str
    available: bool
    last_updated: datetime | None = None
    age_seconds: float | None = None
    entity_count: int | None = None
    detail: str | None = Field(default=None, description="Error message when unavailable")


class FeedStatus(BaseModel):
    """Overall health of the server: upstream feeds plus the local cache."""

    feeds: list[FeedHealth]
    database_url: str = Field(description="Backend in use, with any password redacted")
    gtfs_feed_version: str | None = None
    gtfs_valid_from: str | None = None
    gtfs_valid_until: str | None = None
    gtfs_imported_at: datetime | None = None
    stop_count: int | None = None
    route_count: int | None = None
