"""Tests for the text rendering layer.

These run entirely offline: formatting is pure and deserves to be pinned down,
because every MCP tool funnels its output through it.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from infotbm_mcp.formatting import (
    _delay_note,
    _gtfs_clock,
    _relative,
    format_alert_summary,
    format_alerts,
    format_bike_stations,
    format_departures,
    format_lines,
    format_park_and_ride,
    format_stops,
    format_timetable,
    format_vehicles,
    line_label,
)
from infotbm_mcp.models import (
    BikeStation,
    Departure,
    Line,
    ParkingLot,
    ScheduledDeparture,
    ServiceAlert,
    Stop,
    TransportMode,
    VehiclePosition,
)

PARIS = ZoneInfo("Europe/Paris")
NOW = datetime(2026, 9, 18, 14, 29, tzinfo=PARIS)


def at(hour: int, minute: int) -> datetime:
    """Build a Paris-local moment on the reference day.

    Parameters
    ----------
    hour, minute : int
        Wall-clock time on 2026-09-18.

    Returns
    -------
    datetime
        The corresponding aware datetime.
    """
    return datetime(2026, 9, 18, hour, minute, tzinfo=PARIS)


class TestGtfsClock:
    """GTFS times past midnight are the single most error-prone detail here."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("14:32:00", "14:32"),
            ("23:50:00", "23:50"),
            ("24:08:51", "00:08 (next day)"),
            ("25:00:00", "01:00 (next day)"),
            ("30:09:00", "06:09 (next day)"),
        ],
    )
    def test_converts_extended_times(self, raw: str, expected: str) -> None:
        """Times beyond 24:00:00 become real clock times flagged as next day."""
        assert _gtfs_clock(raw) == expected

    def test_passes_through_garbage(self) -> None:
        """An unparsable value is returned untouched rather than raising."""
        assert _gtfs_clock("not a time") == "not a time"


class TestRelative:
    """A departure board never counts backwards."""

    def test_imminent_is_now(self) -> None:
        """Anything under a minute away reads as 'now'."""
        assert _relative(at(14, 29), NOW) == "now"

    def test_minutes(self) -> None:
        """A few minutes away is expressed in minutes."""
        assert _relative(at(14, 32), NOW) == "3 min"

    def test_hours(self) -> None:
        """Beyond an hour, hours and minutes are shown."""
        assert _relative(at(15, 49), NOW) == "1 h 20"

    def test_past_is_gone(self) -> None:
        """A departure well in the past reads as 'gone', not as a negative."""
        assert _relative(at(14, 0), NOW) == "gone"

    def test_unknown(self) -> None:
        """A missing moment degrades to a dash."""
        assert _relative(None, NOW) == "-"


class TestDelayNote:
    """Sub-minute precision is noise to a passenger."""

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [(None, ""), (0, "on time"), (20, "on time"), (-20, "on time"), (180, "+3 min")],
    )
    def test_notes(self, seconds: int | None, expected: str) -> None:
        """Delays round to the nearest minute, and small ones vanish."""
        assert _delay_note(seconds) == expected

    def test_early_has_no_minus_sign(self) -> None:
        """'2 min early' beats '-2 min early', which reads as a double negative."""
        assert _delay_note(-120) == "2 min early"


def test_line_label_prefixes_by_mode() -> None:
    """A bare 'B' is ambiguous; 'Tram B' is not."""
    assert line_label(TransportMode.TRAM, "B") == "Tram B"
    assert line_label(TransportMode.BUS, "11") == "Bus 11"
    assert line_label(TransportMode.BOAT, "951") == "Boat 951"


class TestFormatDepartures:
    """The departure board is the tool people will use most."""

    def test_renders_board(self) -> None:
        """Line, destination, countdown, clock time and delay all appear."""
        deps = [
            Departure(
                line_name="B",
                mode=TransportMode.TRAM,
                destination="Pessac Centre",
                scheduled=at(14, 31),
                expected=at(14, 32),
                delay_seconds=60,
            )
        ]
        out = format_departures(deps, "Quinconces", "4970", now=NOW)
        assert "Quinconces (stop 4970)" in out
        assert "Tram B" in out
        assert "Pessac Centre" in out
        assert "3 min" in out
        assert "14:32" in out
        assert "+1 min" in out

    def test_cancelled_departure_is_marked(self) -> None:
        """A cancelled service shows as cancelled instead of counting down."""
        deps = [
            Departure(
                line_name="B",
                mode=TransportMode.TRAM,
                destination="Berges",
                scheduled=at(14, 36),
                cancelled=True,
            )
        ]
        out = format_departures(deps, "Quinconces", "4970", now=NOW)
        assert "cancelled" in out

    def test_fallback_to_schedule_is_flagged(self) -> None:
        """When real time is missing, the reader must know it is a schedule."""
        deps = [
            Departure(
                line_name="4",
                mode=TransportMode.BUS,
                destination="Gare",
                scheduled=at(14, 40),
                realtime=False,
            )
        ]
        assert "scheduled only" in format_departures(deps, "Quinconces", "4970", now=NOW)

    def test_empty_board_explains_itself(self) -> None:
        """An empty board is information: say why, do not return a blank."""
        out = format_departures([], "Quinconces", "4970", now=NOW)
        assert "No departures" in out
        assert "Quinconces" in out


class TestFormatStops:
    """Search results must carry the identifier the next tool call needs."""

    def test_includes_identifier_and_distance(self) -> None:
        """Identifier, code and distance are all surfaced."""
        stops = [Stop(id="4970", name="Quinconces", code="QUI01", distance_m=143.7)]
        out = format_stops(stops, query="Quinconces")
        assert "id 4970" in out
        assert "code QUI01" in out
        assert "144 m away" in out

    def test_station_is_marked(self) -> None:
        """A parent station is labelled so platforms are not confused with it."""
        out = format_stops([Stop(id="1", name="Gare", is_station=True)])
        assert "[station]" in out

    def test_no_result_mentions_the_query(self) -> None:
        """A failed search echoes what was searched for."""
        assert "zzz" in format_stops([], query="zzz")

    def test_lines_are_appended_when_known(self) -> None:
        """Serving lines disambiguate stops that otherwise share one name."""
        stops = [Stop(id="4970", name="Quinconces", code="QUI01", lines=["4", "B", "C"])]
        out = format_stops(stops)
        assert "- lines 4, B, C" in out

    def test_no_lines_suffix_when_lines_is_empty(self) -> None:
        """A stop with no known service prints exactly as before, no bare dash."""
        out = format_stops([Stop(id="1", name="Gare")])
        assert "lines" not in out


def test_format_lines_groups_by_mode() -> None:
    """Six tram lines must not be buried under two hundred bus lines."""
    lines = [
        Line(id="60", name="B", mode=TransportMode.TRAM),
        Line(id="01", name="1", mode=TransportMode.BUS),
        Line(id="951", name="951", mode=TransportMode.BOAT),
    ]
    out = format_lines(lines)
    assert out.index("Tram") < out.index("Boat") < out.index("Bus")


def test_format_timetable_highlights_first_and_last() -> None:
    """First and last departure are what people actually ask for."""
    first = ScheduledDeparture(
        line_name="B",
        line_id="60",
        mode=TransportMode.TRAM,
        destination="Pessac Centre",
        departure_time="05:12:00",
        service_date="2026-09-20",
        trip_id="t1",
    )
    last = ScheduledDeparture(
        line_name="B",
        line_id="60",
        mode=TransportMode.TRAM,
        destination="Pessac Centre",
        departure_time="24:08:51",
        service_date="2026-09-20",
        trip_id="t2",
    )
    out = format_timetable([first, last], "Quinconces", "2026-09-20", first=first, last=last)
    assert "first 05:12" in out
    assert "last 00:08 (next day)" in out


def test_format_vehicles_reports_position_and_enrichment() -> None:
    """Position, speed and the optional SAEIV fields all show up."""
    veh = [
        VehiclePosition(
            vehicle_id="v1",
            line_name="B",
            mode=TransportMode.TRAM,
            destination="Pessac",
            lat=44.8412,
            lon=-0.5806,
            speed_kmh=32.4,
            next_stop="Gambetta",
            delay_seconds=120,
            wheelchair_accessible=True,
        )
    ]
    out = format_vehicles(veh, now=NOW)
    assert "Tram B" in out
    assert "44.84120" in out
    assert "32 km/h" in out
    assert "next Gambetta" in out
    assert "+2 min" in out
    assert "wheelchair accessible" in out


def test_format_vehicles_empty_explains_scope() -> None:
    """No vehicle does not mean broken: say the feed only covers active service."""
    assert "in service" in format_vehicles([], now=NOW)


class TestFormatBikeStations:
    """Rendering VCub bike station availability."""

    def test_renders_the_classic_electric_split_and_docks(self) -> None:
        """Both bike counts and the dock count show up on one line."""
        stations = [
            BikeStation(
                id="1",
                name="Meriadeck",
                lat=44.838,
                lon=-0.584,
                bikes_available=3,
                classic_bikes_available=3,
                electric_bikes_available=0,
                docks_available=39,
                status="CONNECTEE",
            )
        ]
        out = format_bike_stations(stations)
        assert "Meriadeck" in out
        assert "3 bike(s)" in out
        assert "3 classic" in out
        assert "0 electric" in out
        assert "39 free dock(s)" in out
        # A nominal, connected status is not worth calling out.
        assert "connectee" not in out.lower()

    def test_reports_distance_when_searching_by_position(self) -> None:
        """A station found by position shows how far it is."""
        stations = [
            BikeStation(
                id="1", name="Meriadeck", lat=44.838, lon=-0.584,
                bikes_available=3, docks_available=39, distance_m=123.4,
            )
        ]
        assert "123 m away" in format_bike_stations(stations, near="Quinconces")

    def test_empty_result_names_the_search(self) -> None:
        """An empty result still says what was searched for."""
        assert "'Quinconces'" in format_bike_stations([], near="Quinconces")
        assert "No bike station found" in format_bike_stations([])


class TestFormatParkAndRide:
    """Rendering car park occupancy, park-and-ride or ordinary paid parking."""

    def test_renders_free_spaces_capacity_and_kind(self) -> None:
        """A P+R line shows free/capacity and is labelled as P+R."""
        parkings = [
            ParkingLot(
                id="623", name="Parc Relais Cantinolle", lat=44.89, lon=-0.67,
                capacity=620, free_spaces=601, is_park_and_ride=True, status="LIBRE",
            )
        ]
        out = format_park_and_ride(parkings)
        assert "Parc Relais Cantinolle" in out
        assert "(P+R)" in out
        assert "601/620 free" in out
        assert "[libre]" in out

    def test_ordinary_parking_is_labelled_as_such(self) -> None:
        """A non-P+R lot is labelled 'parking', not 'P+R'."""
        parkings = [
            ParkingLot(
                id="247", name="Meunier - Saint Jean", lat=44.83, lon=-0.56,
                capacity=330, free_spaces=0, is_park_and_ride=False, status="COMPLET",
            )
        ]
        out = format_park_and_ride(parkings)
        assert "(parking)" in out
        assert "(P+R)" not in out

    def test_empty_result_names_the_search(self) -> None:
        """An empty result still says what was searched for."""
        assert "'Quinconces'" in format_park_and_ride([], near="Quinconces")
        assert "No parking found" in format_park_and_ride([])


class TestFormatAlerts:
    """Alerts are line-scoped in this network, and published in French."""

    def test_renders_line_and_text(self) -> None:
        """The affected line and the original French text are preserved."""
        alerts = [
            ServiceAlert(
                id="a1",
                header="Travaux sur la ligne C",
                description="Interruption entre Quinconces et Bassins à flot.",
                effect="DETOUR",
                line_ids=["61"],
                line_names=["C"],
            )
        ]
        out = format_alerts(alerts)
        assert "[C]" in out
        assert "Travaux sur la ligne C" in out
        assert "detour" in out

    def test_no_alert_is_stated_plainly(self) -> None:
        """Silence must be reported as 'no disruption', not as an empty string."""
        assert "No disruption" in format_alerts([])


class TestFormatAlertSummary:
    """The compact section next_departures appends after its board."""

    def test_empty_list_renders_as_nothing(self) -> None:
        """No alert must add nothing to append to a departure board."""
        assert format_alert_summary([]) == ""

    def test_renders_one_terse_line_per_alert(self) -> None:
        """A header plus its effect, one line each, under an 'Alerts' heading."""
        alerts = [
            ServiceAlert(id="a1", header="Travaux ligne B", effect="DETOUR"),
            ServiceAlert(id="a2", header="Retards ligne B"),
        ]
        out = format_alert_summary(alerts)
        assert out.startswith("\n\nAlerts:")
        assert "  - Travaux ligne B (detour)" in out
        assert "  - Retards ligne B" in out
