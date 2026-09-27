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


def _plan(engine, origin, destination, after, day=WEEKDAY_DATE, limit=3):
    """Run the planner with one or several stop ids on each end."""
    origin = [origin] if isinstance(origin, str) else origin
    destination = [destination] if isinstance(destination, str) else destination
    return planner.plan_trips(engine, origin, destination, day, after, limit)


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
