"""Tests for the journey planner and the plan_trip tool.

The mini-GTFS fixture has no two lines meeting anywhere, so this module adds
a bus line "12" on top of it, locally, rather than in ``conftest.py`` where
every other test's counts depend on the dataset:

- ``BUS12_WD_1`` leaves Gambetta at 06:12 for Mériadeck (06:25), five
  minutes after the first tram B reaches Gambetta: a same-stop transfer.
- ``BUS12_WD_2`` leaves a fourth Quinconces platform (Quai D) at 07:20 for
  Mériadeck (07:40): a direct trip from Quinconces, and, for a passenger
  coming from Pessac on the tram B that stops at Quai B at 07:15, a change
  between two platforms of one station.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from fastmcp import Client

from infotbm_mcp import server
from infotbm_mcp.config import Settings
from infotbm_mcp.db import schema
from infotbm_mcp.db.search import normalize_name
from infotbm_mcp.formatting import format_itineraries
from infotbm_mcp.sources import planner

from .conftest import (
    BUS_STOP1_ID,
    GAMBETTA1_ID,
    PESSAC_ID,
    PLAT_A_ID,
    PLAT_B_ID,
    STATION_ID,
    SUNDAY_DATE,
    WEEKDAY_DATE,
    WEEKDAY_SERVICE,
    frozen_datetime,
)

PARIS = ZoneInfo("Europe/Paris")
MERIADECK_ID = "STOP_MERIADECK"
PLAT_D_ID = "PLAT_D"


@pytest.fixture
def engine(mini_gtfs_engine):
    """Extend the mini-GTFS fixture with a bus line crossing the tram B.

    Yields
    ------
    sqlalchemy.engine.Engine
        The same in-memory database, with route 12 and its two stops added.
    """
    with mini_gtfs_engine.begin() as conn:
        conn.execute(
            sa.insert(schema.routes).values(
                route_id="12",
                agency_id="TBM",
                route_short_name="12",
                route_long_name="Quinconces - Mériadeck",
                route_type=3,
                route_color=None,
            )
        )
        conn.execute(
            sa.insert(schema.stops),
            [
                {
                    "stop_id": MERIADECK_ID,
                    "stop_code": None,
                    "stop_name": "Mériadeck",
                    "name_normalized": normalize_name("Mériadeck"),
                    "stop_lat": 44.838,
                    "stop_lon": -0.585,
                    "location_type": 0,
                    "parent_station": None,
                },
                {
                    "stop_id": PLAT_D_ID,
                    "stop_code": "QUID",
                    "stop_name": "Quinconces - Quai D",
                    "name_normalized": normalize_name("Quinconces - Quai D"),
                    "stop_lat": 44.8414,
                    "stop_lon": -0.5730,
                    "location_type": 0,
                    "parent_station": STATION_ID,
                },
            ],
        )
        conn.execute(
            sa.insert(schema.trips),
            [
                {
                    "trip_id": trip_id,
                    "route_id": "12",
                    "service_id": WEEKDAY_SERVICE,
                    # No headsign on the second run: the terminus stands in.
                    "trip_headsign": headsign,
                    "direction_id": 0,
                }
                for trip_id, headsign in (("BUS12_WD_1", "Mériadeck"), ("BUS12_WD_2", None))
            ],
        )
        conn.execute(
            sa.insert(schema.stop_times),
            [
                {"trip_id": trip, "stop_id": stop, "arrival_time": t, "departure_time": t,
                 "stop_sequence": seq}
                for trip, stop, t, seq in (
                    ("BUS12_WD_1", GAMBETTA1_ID, "06:12:00", 1),
                    ("BUS12_WD_1", MERIADECK_ID, "06:25:00", 2),
                    ("BUS12_WD_2", PLAT_D_ID, "07:20:00", 1),
                    ("BUS12_WD_2", MERIADECK_ID, "07:40:00", 2),
                )
            ],
        )
    yield mini_gtfs_engine


def _plan(engine, origin, destination, after, day=WEEKDAY_DATE, limit=3, **options):
    """Run the planner with one or several stop ids on each end."""
    origin = [origin] if isinstance(origin, str) else origin
    destination = [destination] if isinstance(destination, str) else destination
    return planner.plan_trips(engine, origin, destination, day, after, limit, **options)


class TestDirect:
    """A single vehicle calling at the origin, then later at the destination."""

    def test_finds_the_next_tram(self, engine) -> None:
        """Quinconces Quai A to Pessac at 05:30 is the 06:00 tram B."""
        trips = _plan(engine, PLAT_A_ID, PESSAC_ID, "05:30:00")
        assert len(trips) == 1
        (leg,) = trips[0].legs
        assert (leg.line_name, leg.departure_time, leg.arrival_time) == (
            "B",
            "06:00:00",
            "06:15:00",
        )
        assert leg.destination == "Pessac Centre"
        assert trips[0].transfers == 0

    def test_never_rides_backwards(self, engine) -> None:
        """Pessac to Quai A has no trip: the tram B back ends at Quai B, not A."""
        assert _plan(engine, PESSAC_ID, PLAT_A_ID, "05:00:00") == []

    def test_uses_the_calendar_of_the_date(self, engine) -> None:
        """On Sunday only the Sunday run exists."""
        trips = _plan(engine, PLAT_A_ID, PESSAC_ID, "05:00:00", day=SUNDAY_DATE)
        assert [t.departure_time for t in trips] == ["10:00:00"]


class TestTimeFiltering:
    """Nothing leaving before the requested time, and a bounded look-ahead."""

    def test_skips_departures_before_the_requested_time(self, engine) -> None:
        """At 23:00 the 06:00 run is gone and the night runs are next."""
        trips = _plan(engine, PLAT_A_ID, PESSAC_ID, "23:00:00")
        assert [t.departure_time for t in trips] == ["23:50:00", "24:08:51", "25:22:31"]

    def test_limit_caps_the_answer(self, engine) -> None:
        """A limit of one keeps only the earliest arrival."""
        trips = _plan(engine, PLAT_A_ID, PESSAC_ID, "23:00:00", limit=1)
        assert [t.arrival_time for t in trips] == ["24:05:00"]

    def test_the_window_anchors_on_the_first_departure(self, engine) -> None:
        """From 07:00 the next run is 23:50, far off, but still found."""
        trips = _plan(engine, PLAT_A_ID, PESSAC_ID, "07:00:00")
        assert trips[0].departure_time == "23:50:00"

    def test_nothing_after_the_last_run(self, engine) -> None:
        """Past the last night run the service day has nothing left."""
        assert _plan(engine, PLAT_A_ID, PESSAC_ID, "26:00:00") == []


class TestPastMidnight:
    """Night runs past 24:00 must sort after 23:50, not before it."""

    def test_after_midnight_starts_at_the_night_run(self, engine) -> None:
        """A search from 24:00 on the service day finds 24:08:51 first."""
        trips = _plan(engine, PLAT_A_ID, PESSAC_ID, "24:00:00")
        assert [t.departure_time for t in trips] == ["24:08:51", "25:22:31"]

    def test_renders_next_day_clock_times(self, engine) -> None:
        """24:08 reads as 00:08 (next day) to a passenger."""
        trips = _plan(engine, PLAT_A_ID, PESSAC_ID, "24:00:00", limit=1)
        text = format_itineraries(trips, "Quinconces", "Pessac Centre", "2026-09-15", "24:00:00")
        assert "00:08 (next day) -> 00:22 (next day) (13 min, direct)" in text
        assert "leaving from 00:00 (next day)" in text


class TestOneTransfer:
    """Two vehicles meeting at one stop, or at two platforms of one station."""

    def test_same_stop_transfer_beats_a_later_direct_trip(self, engine) -> None:
        """Tram B then bus 12 at Gambetta arrives 06:25, before the 07:40 direct bus."""
        origin = [PLAT_A_ID, PLAT_B_ID, PLAT_D_ID]
        trips = _plan(engine, origin, MERIADECK_ID, "05:30:00")
        assert [t.arrival_time for t in trips] == ["06:25:00", "07:40:00"]
        first, second = trips
        assert [leg.line_name for leg in first.legs] == ["B", "12"]
        assert first.legs[0].alight_stop_id == first.legs[1].board_stop_id == GAMBETTA1_ID
        assert first.transfer_waits == [300]
        assert second.transfers == 0
        # BUS12_WD_2 has no headsign: its last stop names the direction.
        assert second.legs[0].destination == "Mériadeck"

    def test_transfer_between_sibling_platforms(self, engine) -> None:
        """Tram B to Quai B at 07:15, then bus 12 from Quai D at 07:20."""
        trips = _plan(engine, PESSAC_ID, MERIADECK_ID, "06:30:00")
        assert len(trips) == 1
        first, second = trips[0].legs
        assert (first.alight_stop_id, second.board_stop_id) == (PLAT_B_ID, PLAT_D_ID)
        text = format_itineraries(trips, "Pessac Centre", "Mériadeck", "2026-09-15", "06:30:00")
        assert "change at Quinconces - Quai B, walk to Quinconces - Quai D, 5 min wait" in text
        assert "07:00 -> 07:40 (40 min, 1 change)" in text

    def test_minimum_transfer_time_is_enforced(self, engine, monkeypatch) -> None:
        """With a six-minute margin the five-minute change at Gambetta is refused."""
        monkeypatch.setattr(planner, "MIN_TRANSFER_S", 360)
        trips = _plan(engine, PLAT_A_ID, MERIADECK_ID, "05:30:00")
        assert trips == []


class TestNoRoute:
    """Two stops the timetable does not connect produce an honest empty answer."""

    def test_unconnected_stops(self, engine) -> None:
        """The bus 11 and the tram B share no stop: no journey."""
        assert _plan(engine, BUS_STOP1_ID, PESSAC_ID, "05:00:00") == []

    def test_empty_answer_is_explained(self) -> None:
        """The formatter says nothing was found rather than printing a blank."""
        text = format_itineraries([], "A", "B", "2026-09-15", "08:00:00")
        assert "No direct trip or single-change trip found" in text


class TestPlannerOptions:
    """Configurable constraints retain service-day timing and old defaults."""

    def test_explicit_transfer_margin_rejects_tight_connection(self, engine) -> None:
        """A six-minute transfer margin rejects the five-minute connection."""
        assert _plan(engine, PLAT_A_ID, MERIADECK_ID, "05:30:00",
                     min_transfer_seconds=360) == []

    def test_zero_transfers_requires_a_direct_vehicle(self, engine) -> None:
        """A transfer budget of zero cannot return a two-leg journey."""
        assert _plan(engine, PLAT_A_ID, MERIADECK_ID, "05:30:00", max_transfers=0) == []

    def test_arrival_by_prefers_the_latest_feasible_departure(self, engine) -> None:
        """An arrival deadline finds the last direct tram that still arrives."""
        trips = _plan(engine, PLAT_A_ID, PESSAC_ID, "25:40:00", arrive_by=True)
        assert trips[0].departure_time == "25:22:31"
        assert all(t.arrival_time <= "25:40:00" for t in trips)

    def test_arrival_by_supports_a_transfer(self, engine) -> None:
        """Reverse search applies the same transfer margin as forward search."""
        trips = _plan(engine, PLAT_A_ID, MERIADECK_ID, "06:30:00", arrive_by=True)
        assert [leg.line_name for leg in trips[0].legs] == ["B", "12"]
        assert _plan(engine, PLAT_A_ID, MERIADECK_ID, "06:30:00", arrive_by=True,
                     min_transfer_seconds=360) == []

    def test_nearby_stop_requires_a_walk_budget(self, engine) -> None:
        """A nearby bus platform is reached only when its estimated walk fits."""
        _add_service(engine, "NEAR", "WALK", [
            ("NEAR", "06:12:00", 44.8408, -0.57),
            ("WALK_END", "06:25:00", 44.84, -0.58),
        ])
        assert _plan(engine, PLAT_A_ID, "WALK_END", "05:30:00") == []
        assert _plan(engine, PLAT_A_ID, "WALK_END", "05:30:00", max_walk_meters=100) == []
        trips = _plan(engine, PLAT_A_ID, "WALK_END", "05:30:00", max_walk_meters=150)
        assert trips[0].legs[0].alight_stop_id == GAMBETTA1_ID
        assert trips[0].legs[1].board_stop_id == "NEAR"
        backwards = _plan(engine, PLAT_A_ID, "WALK_END", "06:25:00",
                          max_walk_meters=150, arrive_by=True)
        assert backwards[0].legs == trips[0].legs

    def test_sibling_platforms_do_not_bypass_the_walk_limit(self, engine) -> None:
        """Sharing a parent station does not authorize an arbitrarily long walk."""
        with engine.begin() as conn:
            conn.execute(sa.update(schema.stops).where(
                schema.stops.c.stop_id == PLAT_D_ID
            ).values(stop_lat=45))
        assert _plan(engine, PESSAC_ID, MERIADECK_ID, "06:30:00") == []

    def test_arrival_by_ties_prefer_fewer_transfers(self, engine) -> None:
        """The same departure and arrival prefer a direct bus to two vehicles."""
        _add_service(engine, "EXPRESS", "EXPRESS_TRIP", [
            (PLAT_A_ID, "06:00:00", 44.8413, -0.5731),
            (MERIADECK_ID, "06:25:00", 44.838, -0.585),
        ])
        trips = _plan(engine, PLAT_A_ID, MERIADECK_ID, "06:30:00", arrive_by=True)
        assert trips[0].transfers == 0
        assert trips[0].legs[0].trip_id == "EXPRESS_TRIP"

    def test_walking_time_is_added_to_transfer_margin(self, engine) -> None:
        """Distance fits the walk cap, but a two-minute gap cannot include it."""
        _add_service(engine, "NEAR", "WALK", [
            ("NEAR", "06:09:00", 44.8408, -0.57),
            ("WALK_END", "06:25:00", 44.84, -0.58),
        ])
        assert _plan(engine, PLAT_A_ID, "WALK_END", "05:30:00", max_walk_meters=150) == []
        assert _plan(engine, PLAT_A_ID, "WALK_END", "05:30:00", max_walk_meters=150,
                     min_transfer_seconds=0)

    def test_slow_walking_can_make_a_connection_impossible(self, engine) -> None:
        """Walking speed affects feasibility independently from the distance cap."""
        _add_service(engine, "NEAR", "WALK", [
            ("NEAR", "06:12:00", 44.8408, -0.57),
            ("WALK_END", "06:25:00", 44.84, -0.58),
        ])
        assert _plan(engine, PLAT_A_ID, "WALK_END", "05:30:00", max_walk_meters=150,
                     walking_speed_mps=0.3) == []

    def test_two_transfers_are_opt_in(self, engine) -> None:
        """Three vehicles are available only with a two-transfer budget."""
        _add_service(engine, "13", "CHAIN13", [
            (MERIADECK_ID, "06:28:00", 44.838, -0.585),
            ("CHAIN_MID", "06:40:00", 44.83, -0.60),
        ])
        assert _plan(engine, PLAT_A_ID, "CHAIN_MID", "05:30:00") == []
        trips = _plan(engine, PLAT_A_ID, "CHAIN_MID", "05:30:00", max_transfers=2)
        assert [leg.line_name for leg in trips[0].legs] == ["B", "12", "13"]
        backward = _plan(engine, PLAT_A_ID, "CHAIN_MID", "06:45:00",
                         max_transfers=2, arrive_by=True)
        assert backward[0].legs == trips[0].legs

    def test_three_transfers_are_bounded_and_supported(self, engine) -> None:
        """The largest supported budget finds four vehicles, in both directions."""
        _add_service(engine, "13", "CHAIN13", [
            (MERIADECK_ID, "06:28:00", 44.838, -0.585),
            ("CHAIN_MID", "06:40:00", 44.83, -0.60),
        ])
        _add_service(engine, "14", "CHAIN14", [
            ("CHAIN_MID", "06:43:00", 44.83, -0.60),
            ("CHAIN_END", "07:00:00", 44.82, -0.61),
        ])
        assert _plan(engine, PLAT_A_ID, "CHAIN_END", "05:30:00", max_transfers=2) == []
        for after, backwards in [("05:30:00", False), ("07:00:00", True)]:
            trips = _plan(engine, PLAT_A_ID, "CHAIN_END", after,
                          max_transfers=3, arrive_by=backwards)
            assert trips[0].transfers == 3
            assert trips[0].arrival_time == "07:00:00"

    def test_transfer_after_midnight_uses_service_day_seconds(self, engine) -> None:
        """A change from 24:22 to 24:25 stays on the original service date."""
        _add_service(engine, "NIGHT", "NIGHT_BUS", [
            (PESSAC_ID, "24:25:00", 44.80, -0.63),
            ("NIGHT_END", "24:40:00", 44.79, -0.64),
        ])
        trips = _plan(engine, PLAT_A_ID, "NIGHT_END", "24:00:00")
        assert trips[0].arrival_time == "24:40:00"
        assert trips[0].service_date == WEEKDAY_DATE.isoformat()
        assert _plan(engine, PLAT_A_ID, "NIGHT_END", "24:40:00", arrive_by=True)

    def test_search_does_not_follow_a_transfer_outside_the_window(self, engine) -> None:
        """A next-day bus cannot extend a morning frontier indefinitely."""
        _add_service(engine, "LATE", "LATE_BUS", [
            (MERIADECK_ID, "30:00:00", 44.838, -0.585),
            ("LATE_END", "30:30:00", 44.83, -0.60),
        ])
        assert _plan(engine, PLAT_A_ID, "LATE_END", "05:30:00", max_transfers=3) == []

    def test_trip_query_budget_is_enforced(self, engine, monkeypatch) -> None:
        """Dense calling patterns return at most the configured trip budget."""
        monkeypatch.setattr(planner, "MAX_TRIPS_PER_ROUND", 2)
        with engine.connect() as conn:
            trips = planner._calls_at(conn, [PLAT_A_ID], {WEEKDAY_SERVICE},
                                      "00:00:00", "26:00:00")
        assert len(trips) == 2

    def test_row_budget_discards_a_truncated_trip(self, engine, monkeypatch) -> None:
        """A truncated trip must not invent an early terminus or partial path."""
        monkeypatch.setattr(planner, "MAX_CALL_ROWS", 2)
        with engine.connect() as conn:
            calls, _ = planner._load_trips(conn, {"B_WD_D0_1"})
        assert calls == {}

    def test_expansion_budget_stops_search_even_when_no_path_completes(
        self, engine, monkeypatch,
    ) -> None:
        """A hard operation budget prevents unconstrained intermediate expansion."""
        monkeypatch.setattr(planner, "MAX_EXPANSIONS_PER_ROUND", 1)
        assert _plan(engine, PLAT_A_ID, MERIADECK_ID, "05:30:00", max_transfers=3) == []

    @pytest.mark.parametrize("options", [
        {"min_transfer_seconds": -1}, {"walking_speed_mps": 0},
        {"max_walk_meters": -1}, {"max_transfers": 4},
    ])
    def test_invalid_options_are_rejected(self, engine, options) -> None:
        """Impossible or unbounded routing options fail before searching."""
        with pytest.raises(ValueError):
            _plan(engine, PLAT_A_ID, PESSAC_ID, "06:00:00", **options)


def _add_service(engine, route: str, trip: str, calls: list[tuple]) -> None:
    """Add one synthetic route and any missing stops to an offline fixture.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Fixture database.
    route, trip : str
        New identifiers.
    calls : list of tuple
        Stop identifier, GTFS time, latitude and longitude for every call.
    """
    with engine.begin() as conn:
        conn.execute(sa.insert(schema.routes).values(
            route_id=route, route_short_name=route, route_type=3,
        ))
        conn.execute(sa.insert(schema.trips).values(
            trip_id=trip, route_id=route, service_id=WEEKDAY_SERVICE,
        ))
        for seq, (stop, time, lat, lon) in enumerate(calls, 1):
            if conn.execute(sa.select(schema.stops.c.stop_id).where(
                schema.stops.c.stop_id == stop
            )).first() is None:
                conn.execute(sa.insert(schema.stops).values(
                    stop_id=stop, stop_name=stop, name_normalized=normalize_name(stop),
                    stop_lat=lat, stop_lon=lon, location_type=0,
                ))
            conn.execute(sa.insert(schema.stop_times).values(
                trip_id=trip, stop_id=stop, stop_sequence=seq,
                arrival_time=time, departure_time=time,
            ))


class TestPlanTripTool:
    """The MCP tool wires resolution, the service day and rendering together."""

    @pytest.fixture(autouse=True)
    def _wire(self, monkeypatch, engine, tmp_path):
        """Point the server at the extended fixture, with no download."""
        monkeypatch.setattr(server, "_engine", engine)
        monkeypatch.setattr(
            server,
            "_settings",
            Settings(
                api_key="test-key",
                database_url="sqlite+pysqlite:///:memory:",
                cache_dir=tmp_path,
            ),
        )
        monkeypatch.setattr(server, "_name_cache", None)
        monkeypatch.setattr(server, "_mode_cache", None)
        monkeypatch.setattr(server, "_next_check_at", None)
        monkeypatch.setattr(server, "_last_imported_at", None)
        monkeypatch.setattr(server, "_runtime", None, raising=False)
        monkeypatch.setattr(server.gtfs_rt, "service_alerts", AsyncMock(return_value=[]))
        monkeypatch.setattr(server.loader, "freshness_verified", True)
        monkeypatch.setattr(
            server.loader, "ensure_ready", lambda engine, settings, force=False: None
        )

    async def _call(self, **arguments) -> str:
        """Call plan_trip through an in-memory MCP client."""
        async with Client(server.mcp) as client:
            result = await client.call_tool("plan_trip", arguments)
        return result.content[0].text

    async def test_by_name_with_an_explicit_time(self) -> None:
        """Station name to stop name, with a date and a time."""
        out = await self._call(
            origin=STATION_ID,
            destination="Mériadeck",
            service_date=WEEKDAY_DATE.isoformat(),
            departure_time="5h30",
        )
        assert "Quinconces -> Mériadeck - 2026-09-15, leaving from 05:30" in out
        assert "Tram B towards Pessac Centre: Quinconces - Quai A 06:00 -> Gambetta 06:07" in out
        assert "Bus 12 towards Mériadeck: Gambetta 06:12 -> Mériadeck 06:25" in out

    async def test_defaults_to_now_on_the_running_service_day(self, monkeypatch) -> None:
        """At 00:05 on the 16th, the night run of the 15th at 00:08 is next."""
        monkeypatch.setattr(
            server, "datetime", frozen_datetime(datetime(2026, 9, 16, 0, 5, tzinfo=PARIS))
        )
        out = await self._call(origin=PLAT_A_ID, destination=PESSAC_ID)
        assert "2026-09-15, leaving from 00:05 (next day)" in out
        assert "1. 00:08 (next day)" in out
        assert "23:50" not in out

    async def test_an_early_time_means_the_night_after(self) -> None:
        """"01:00" on the 15th is the night run at 01:22, i.e. 25:22:31."""
        out = await self._call(
            origin=PLAT_A_ID,
            destination=PESSAC_ID,
            service_date=WEEKDAY_DATE.isoformat(),
            departure_time="01:00",
        )
        assert "1. 01:22 (next day)" in out

    async def test_rolls_over_to_the_next_service_day(self) -> None:
        """Past the 15th's last night run, the 16th's first tram is offered."""
        out = await self._call(
            origin=PLAT_A_ID,
            destination=PESSAC_ID,
            service_date=WEEKDAY_DATE.isoformat(),
            departure_time="02:00",
        )
        assert "2026-09-15, leaving from 02:00 (next day)" in out
        assert "No service left on 2026-09-15 after that" in out
        assert "first journeys of the 2026-09-16 service day" in out
        assert "1. 06:00 -> " in out

    async def test_no_rollover_note_when_the_day_has_service(self) -> None:
        """A search that finds something on its own day says nothing more."""
        out = await self._call(
            origin=PLAT_A_ID,
            destination=PESSAC_ID,
            service_date=WEEKDAY_DATE.isoformat(),
            departure_time="05:30",
        )
        assert "No service left" not in out

    async def test_rejects_a_malformed_time(self) -> None:
        """A time that is not HH:MM is reported, not raised."""
        out = await self._call(origin=PLAT_A_ID, destination=PESSAC_ID, departure_time="soon")
        assert "Invalid time" in out

    async def test_unknown_stop(self) -> None:
        """An unresolvable stop points to find_stop."""
        out = await self._call(origin="Nowhere At All", destination=PESSAC_ID)
        assert "No stop matches 'Nowhere At All'" in out

    async def test_same_stop_on_both_ends(self) -> None:
        """Origin and destination resolving to one stop is said plainly."""
        out = await self._call(origin=PESSAC_ID, destination=PESSAC_ID)
        assert "resolve to the same stop" in out
