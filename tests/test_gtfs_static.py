"""Tests for the GTFS static query layer.

Everything here runs against the mini-GTFS fixture from ``conftest.py``: two
lines, a station with two served platforms, a weekday and a Sunday calendar,
two calendar_dates exceptions, and departures crossing midnight.
"""

from __future__ import annotations

from datetime import date

import pytest
import sqlalchemy as sa

from infotbm_mcp.db.search import search_stops_by_name
from infotbm_mcp.models import TransportMode
from infotbm_mcp.sources import gtfs_static

from .conftest import (
    AMBIGUOUS_BUS_ROUTE_ID,
    AMBIGUOUS_TRAM_ROUTE_ID,
    BUS_ROUTE_ID,
    GAMBETTA1_ID,
    HOLIDAY_DATE,
    PESSAC_ID,
    PLAT_A_ID,
    PLAT_B_ID,
    PLAT_C_ID,
    SPECIAL_SATURDAY_DATE,
    STATION_ID,
    SUNDAY_DATE,
    TRAM_ROUTE_ID,
    WEEKDAY_DATE,
)


class TestTimetableCalendar:
    """A schedule query must respect both the weekly pattern and its exceptions."""

    def test_weekday_and_sunday_timetables_differ(self, mini_gtfs_engine) -> None:
        """The weekday and Sunday patterns run genuinely different trips."""
        weekday = gtfs_static.timetable(mini_gtfs_engine, STATION_ID, WEEKDAY_DATE)
        sunday = gtfs_static.timetable(mini_gtfs_engine, STATION_ID, SUNDAY_DATE)
        assert [d.departure_time for d in weekday] != [d.departure_time for d in sunday]
        assert len(weekday) == 5
        assert len(sunday) == 1

    def test_calendar_dates_exception_type_2_removes_a_service(self, mini_gtfs_engine) -> None:
        """A type-2 exception on the holiday date cancels the weekday service."""
        holiday = gtfs_static.timetable(mini_gtfs_engine, STATION_ID, HOLIDAY_DATE)
        assert holiday == []

    def test_calendar_dates_exception_type_1_adds_a_service(self, mini_gtfs_engine) -> None:
        """A type-1 exception makes the Sunday pattern run on an ordinary Saturday."""
        special = gtfs_static.timetable(mini_gtfs_engine, STATION_ID, SPECIAL_SATURDAY_DATE)
        assert len(special) == 1
        assert special[0].departure_time == "10:00:00"
        assert special[0].line_name == "B"


    def test_unknown_line_is_reported_on_a_date_without_service(
        self, mini_gtfs_engine
    ) -> None:
        """Line resolution comes before the calendar, so ZZ is not just an empty day."""
        with pytest.raises(gtfs_static.UnknownLineError):
            gtfs_static.timetable(mini_gtfs_engine, STATION_ID, date(2030, 1, 1), line="ZZ")


class TestMidnightCrossing:
    """The single most error-prone detail: 24:08 is later than 23:50, not earlier."""

    def test_first_last_departure_orders_extended_times_correctly(self, mini_gtfs_engine) -> None:
        """24:08:51 and 25:22:31 must sort after 23:50:00, not before it."""
        first, last = gtfs_static.first_last_departure(mini_gtfs_engine, PLAT_A_ID, WEEKDAY_DATE)
        assert first is not None
        assert last is not None
        assert first.departure_time == "06:00:00"
        assert last.departure_time == "25:22:31"

    def test_timetable_lists_midnight_crossing_departures_in_chronological_order(
        self, mini_gtfs_engine
    ) -> None:
        """A direct ordering check on the three midnight-adjacent departures."""
        departures = gtfs_static.timetable(mini_gtfs_engine, PLAT_A_ID, WEEKDAY_DATE)
        late_times = [d.departure_time for d in departures if d.departure_time >= "23:50:00"]
        assert late_times == ["23:50:00", "24:08:51", "25:22:31"]

    def test_no_departures_returns_none_pair(self, mini_gtfs_engine) -> None:
        """A day with no active service returns (None, None), not an error."""
        first, last = gtfs_static.first_last_departure(mini_gtfs_engine, PLAT_A_ID, HOLIDAY_DATE)
        assert (first, last) == (None, None)


class TestParentStationExpansion:
    """A stop_id query should never miss departures happening at a sibling platform."""

    def test_station_timetable_includes_departures_of_child_platforms(
        self, mini_gtfs_engine
    ) -> None:
        """Querying the station must include PLAT_B's departure, not just PLAT_A's."""
        station_wide = gtfs_static.timetable(mini_gtfs_engine, STATION_ID, WEEKDAY_DATE)
        single_platform = gtfs_static.timetable(mini_gtfs_engine, PLAT_A_ID, WEEKDAY_DATE)
        assert len(station_wide) > len(single_platform)
        assert "07:15:00" in [d.departure_time for d in station_wide]
        assert "07:15:00" not in [d.departure_time for d in single_platform]


class TestSeveralStops:
    """A whole stop group is one query, with the same answer as its parts merged."""

    def test_sequence_equals_the_union_of_single_calls(self, mini_gtfs_engine) -> None:
        """Two platforms at once return what the two calls return together."""
        both = gtfs_static.timetable(mini_gtfs_engine, [PLAT_A_ID, PLAT_B_ID], WEEKDAY_DATE)
        apart = gtfs_static.timetable(
            mini_gtfs_engine, PLAT_A_ID, WEEKDAY_DATE
        ) + gtfs_static.timetable(mini_gtfs_engine, PLAT_B_ID, WEEKDAY_DATE)
        assert sorted(d.trip_id for d in both) == sorted(d.trip_id for d in apart)
        assert [d.departure_time for d in both] == sorted(d.departure_time for d in both)

    def test_station_in_a_sequence_is_expanded_once(self, mini_gtfs_engine) -> None:
        """A station next to one of its own platforms must not double its departures."""
        mixed = gtfs_static.timetable(mini_gtfs_engine, [STATION_ID, PLAT_A_ID], WEEKDAY_DATE)
        station = gtfs_static.timetable(mini_gtfs_engine, STATION_ID, WEEKDAY_DATE)
        assert mixed == station

    def test_unknown_stop_in_a_sequence_raises(self, mini_gtfs_engine) -> None:
        """One bad id in the list is still an error, as it is on its own."""
        with pytest.raises(ValueError, match="Unknown stop_id 'NOPE'"):
            gtfs_static.timetable(mini_gtfs_engine, [PLAT_A_ID, "NOPE"], WEEKDAY_DATE)


class TestLineStops:
    """A line's stop pattern must read as a path, one block per direction."""

    def test_stops_are_ordered_and_directions_are_separated(self, mini_gtfs_engine) -> None:
        """Direction 0 goes to Pessac, direction 1 comes back, in stop order."""
        by_direction = gtfs_static.line_stops(mini_gtfs_engine, "B")
        assert set(by_direction) == {0, 1}
        assert [s.name for s in by_direction[0]] == [
            "Quinconces - Quai A",
            "Gambetta",
            "Pessac Centre",
        ]
        assert [s.name for s in by_direction[1]] == [
            "Pessac Centre",
            "Gambetta",
            "Quinconces - Quai B",
        ]

    def test_direction_filter_returns_only_that_direction(self, mini_gtfs_engine) -> None:
        """Asking for one direction_id must not also return the other."""
        by_direction = gtfs_static.line_stops(mini_gtfs_engine, "B", direction_id=1)
        assert set(by_direction) == {1}

    def test_resolves_by_route_id_as_well_as_short_name(self, mini_gtfs_engine) -> None:
        """'B' and '60' must be the same line to this function."""
        by_name = gtfs_static.line_stops(mini_gtfs_engine, "B")
        by_id = gtfs_static.line_stops(mini_gtfs_engine, TRAM_ROUTE_ID)
        assert {d: [s.id for s in stops] for d, stops in by_name.items()} == {
            d: [s.id for s in stops] for d, stops in by_id.items()
        }

    def test_unknown_line_raises_value_error(self, mini_gtfs_engine) -> None:
        """A line matching neither a route_id nor a short_name is an error, not an empty dict."""
        with pytest.raises(ValueError, match="No line found"):
            gtfs_static.line_stops(mini_gtfs_engine, "ZZZ")


class TestListLines:
    """Line listings must filter by mode without dropping or duplicating routes."""

    def test_filters_to_tram_only(self, mini_gtfs_engine) -> None:
        """Tram filter returns only the two tram routes, including the ambiguous one."""
        lines = gtfs_static.list_lines(mini_gtfs_engine, TransportMode.TRAM)
        assert {line.id for line in lines} == {TRAM_ROUTE_ID, AMBIGUOUS_TRAM_ROUTE_ID}
        assert all(line.mode == TransportMode.TRAM for line in lines)

    def test_filters_to_bus_only(self, mini_gtfs_engine) -> None:
        """Bus filter returns only the two bus routes."""
        lines = gtfs_static.list_lines(mini_gtfs_engine, TransportMode.BUS)
        assert {line.id for line in lines} == {BUS_ROUTE_ID, AMBIGUOUS_BUS_ROUTE_ID}

    def test_no_filter_returns_every_line(self, mini_gtfs_engine) -> None:
        """Without a mode filter, every route in the feed comes back."""
        lines = gtfs_static.list_lines(mini_gtfs_engine)
        assert len(lines) == 4


class TestTimetableLineFilter:
    """A line filter on the timetable must actually narrow the result."""

    def test_restricts_to_the_requested_line(self, mini_gtfs_engine) -> None:
        """Filtering the station's timetable to bus 11 excludes tram B entirely."""
        entries = gtfs_static.timetable(mini_gtfs_engine, PESSAC_ID, WEEKDAY_DATE, line="B")
        assert entries
        assert all(entry.line_name == "B" for entry in entries)

    def test_line_short_name_matches_case_insensitively(self, mini_gtfs_engine) -> None:
        """'b' must select tram B exactly as 'B' does."""
        upper = gtfs_static.timetable(mini_gtfs_engine, PESSAC_ID, WEEKDAY_DATE, line="B")
        lower = gtfs_static.timetable(mini_gtfs_engine, PESSAC_ID, WEEKDAY_DATE, line="b")
        assert lower == upper
        assert gtfs_static._resolve_route_id(mini_gtfs_engine, "b") == TRAM_ROUTE_ID

    def test_unknown_line_raises_a_typed_error(self, mini_gtfs_engine) -> None:
        """The tools catch exactly this subclass, so it must be what is raised."""
        with pytest.raises(gtfs_static.UnknownLineError):
            gtfs_static.timetable(mini_gtfs_engine, PLAT_B_ID, WEEKDAY_DATE, line="ZZZ")

    def test_unknown_line_raises_value_error(self, mini_gtfs_engine) -> None:
        """As with line_stops, an unmatched line filter is an error, not silence."""
        with pytest.raises(ValueError, match="No line found"):
            gtfs_static.timetable(mini_gtfs_engine, PLAT_B_ID, WEEKDAY_DATE, line="ZZZ")

    def test_unknown_stop_raises_value_error(self, mini_gtfs_engine) -> None:
        """An unknown stop_id must raise, since there is nothing to schedule."""
        with pytest.raises(ValueError, match="Unknown stop_id"):
            gtfs_static.timetable(mini_gtfs_engine, "NOPE", WEEKDAY_DATE)


def test_feed_info_reports_the_imported_counts(mini_gtfs_engine) -> None:
    """feed_info must reflect exactly what was loaded, for the feed_status tool."""
    info = gtfs_static.feed_info(mini_gtfs_engine)
    assert info["stop_count"] == 10
    assert info["route_count"] == 4


class TestFindStopsLines:
    """find_stop must say which lines serve each result, in one extra query."""

    def test_station_aggregates_its_served_platforms_lines(self, mini_gtfs_engine) -> None:
        """Only 'B' runs through the station's served platforms (A, B); C sees nothing."""
        stops = gtfs_static.find_stops(mini_gtfs_engine, query="Quinconces")
        by_id = {s.id: s for s in stops}
        assert by_id[STATION_ID].lines == ["B"]

    def test_unrelated_homonym_has_no_lines(self, mini_gtfs_engine) -> None:
        """The isolated stop sharing the station's name serves no line at all."""
        stops = gtfs_static.find_stops(mini_gtfs_engine, query="Quinconces")
        by_id = {s.id: s for s in stops}
        assert by_id["ISOLATED1"].lines == []

    def test_repeated_trips_of_one_line_are_deduplicated(self, mini_gtfs_engine) -> None:
        """Gambetta is served by six tram B trips, but 'B' must appear once."""
        stops = gtfs_static.find_stops(mini_gtfs_engine, query="Gambetta")
        by_id = {s.id: s for s in stops}
        assert by_id[GAMBETTA1_ID].lines == ["B"]

    def test_numeric_short_names_sort_before_alphabetic_ones(self) -> None:
        """The same natural order as list_lines: '11' before 'B', by value."""
        assert sorted(["B", "11", "4", "A"], key=gtfs_static._line_sort_key) == [
            "4",
            "11",
            "A",
            "B",
        ]

    def test_proximity_search_also_fills_in_lines(self, mini_gtfs_engine) -> None:
        """The other search mode (lat/lon) gets the same treatment."""
        stops = gtfs_static.find_stops(mini_gtfs_engine, lat=44.8412, lon=-0.5732, radius_m=200)
        by_id = {s.id: s for s in stops}
        assert by_id[PLAT_A_ID].lines == ["B"]

    def test_platform_with_no_service_has_no_lines(self, mini_gtfs_engine) -> None:
        """PLAT_C is on file but never scheduled: it must not claim a line."""
        stops = gtfs_static.find_stops(mini_gtfs_engine, lat=44.8410, lon=-0.5734, radius_m=50)
        by_id = {s.id: s for s in stops}
        assert by_id[PLAT_C_ID].lines == []

    def test_does_not_change_ranking_or_result_count(self, mini_gtfs_engine) -> None:
        """Attaching lines must be purely additive: same stops, same order."""
        expected_order = search_stops_by_name(mini_gtfs_engine, "Quinconces")
        found = gtfs_static.find_stops(mini_gtfs_engine, query="Quinconces")
        assert [s.id for s in found] == expected_order


class TestLinesLookupCost:
    """Attaching lines must stay an index lookup on the two-million-row table."""

    def test_stations_do_not_trigger_a_full_scan(self, mini_gtfs_engine) -> None:
        """Mixing stations and platforms once took 28 s on the real feed.

        An ``OR`` across two joined tables leaves SQLite no index to start
        from, so it walked every stop_times row.
        """
        stops = gtfs_static.find_stops(mini_gtfs_engine, lat=44.8412, lon=-0.5732, radius_m=200)
        assert {stop.is_station for stop in stops} == {True, False}
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany) -> None:
            """Keep each query with its bound values, to be explained afterwards."""
            statements.append((statement, parameters))

        sa.event.listen(mini_gtfs_engine, "before_cursor_execute", record)
        try:
            gtfs_static._lines_by_stop(mini_gtfs_engine, stops)
        finally:
            sa.event.remove(mini_gtfs_engine, "before_cursor_execute", record)

        with mini_gtfs_engine.connect() as conn:
            plan = [
                row[-1]
                for statement, parameters in statements
                for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
            ]
        assert any(step.startswith("SEARCH stop_times") for step in plan), plan
        assert not [s for s in plan if s.startswith(("SCAN stop_times", "SCAN trips"))], plan
