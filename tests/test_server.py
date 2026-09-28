"""End-to-end tests for the MCP tools, driven through an in-memory MCP client.

The GTFS cache is swapped for the mini-GTFS fixture and every network source
(SIRI, GTFS-RT) is stubbed out per test, so these exercise the real tool
wiring (resolution, formatting, fallbacks) without ever touching the network
or downloading anything.
"""

from __future__ import annotations

import signal
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from fastmcp import Client

from infotbm_mcp import server
from infotbm_mcp.config import Settings
from infotbm_mcp.models import (
    Departure,
    ScheduledDeparture,
    ServiceAlert,
    TransportMode,
    VehiclePosition,
)

from .conftest import BUS_STOP1_ID, STATION_ID, WEEKDAY_DATE, frozen_datetime

PARIS = ZoneInfo("Europe/Paris")


@pytest.fixture(autouse=True)
def _wire_server_to_mini_gtfs(monkeypatch, mini_gtfs_engine, tmp_path):
    """Point the server's global engine at the mini-GTFS fixture, hermetically.

    Presetting ``server._engine`` makes ``get_engine()`` skip its own
    ``create_engine(...)`` call entirely; ``loader.ensure_ready`` is replaced
    with a no-op so nothing ever attempts a download. The per-generation
    caches are reset so no state leaks between tests.
    """
    monkeypatch.setattr(server, "_engine", mini_gtfs_engine)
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

    async def no_trip_updates(settings):
        return {}

    monkeypatch.setattr(server.gtfs_rt, "trip_updates", no_trip_updates)

    async def no_alerts(settings, line=None, route_names=None, active_only=True):
        return []

    monkeypatch.setattr(server.gtfs_rt, "service_alerts", no_alerts)


async def _call(tool: str, **arguments) -> str:
    """Call one MCP tool through an in-memory client and return its text."""
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments)
        return result.data


class TestFreshnessThrottle:
    """The GTFS freshness check must not run on every single tool call."""

    @pytest.fixture
    def clock(self, monkeypatch) -> list[float]:
        """Replace the server's monotonic clock with a settable one."""
        now = [1000.0]
        monkeypatch.setattr(server, "monotonic", lambda: now[0])
        return now

    @pytest.fixture
    def checks(self, monkeypatch) -> list[int]:
        """Count calls to ``loader.ensure_ready``."""
        calls: list[int] = []

        def counting(engine, settings, force=False):
            calls.append(1)

        monkeypatch.setattr(server.loader, "ensure_ready", counting)
        return calls

    async def test_second_call_within_the_interval_skips_the_check(
        self, clock, checks
    ) -> None:
        """Only the first of two quick calls pays for the HEAD request."""
        await _call("list_lines")
        clock[0] += 10
        await _call("list_lines")
        assert len(checks) == 1

    async def test_check_runs_again_once_the_interval_has_elapsed(
        self, clock, checks
    ) -> None:
        """After gtfs_check_interval seconds the feed is checked again."""
        await _call("list_lines")
        clock[0] += server.get_settings().gtfs_check_interval + 1
        await _call("list_lines")
        assert len(checks) == 2

    async def test_unverified_check_is_retried_after_a_minute(
        self, monkeypatch, clock, checks
    ) -> None:
        """A HEAD that never reached Mecatran is not trusted for a full hour."""
        monkeypatch.setattr(server.loader, "freshness_verified", False)
        await _call("list_lines")
        clock[0] += 30
        await _call("list_lines")
        assert len(checks) == 1
        clock[0] += 31
        await _call("list_lines")
        assert len(checks) == 2


    async def test_a_rebuild_by_another_instance_invalidates_the_name_memos(
        self, monkeypatch, clock, checks
    ) -> None:
        """No ImportStats here, but feed_meta.imported_at moved: memos must go."""
        stamps = [datetime(2026, 9, 15, 4, 0, tzinfo=UTC)]
        monkeypatch.setattr(server, "_feed_imported_at", lambda engine: stamps[-1])
        interval = server.get_settings().gtfs_check_interval

        await server.get_engine()
        server._name_cache = ({"60": "B"}, {})
        server._mode_cache = ({}, {})

        clock[0] += interval + 1
        await server.get_engine()
        assert server._name_cache is not None

        stamps.append(datetime(2026, 9, 16, 4, 0, tzinfo=UTC))
        clock[0] += interval + 1
        await server.get_engine()
        assert server._name_cache is None
        assert server._mode_cache is None


class TestErrorMessages:
    """A wrong input must produce a readable message, never a traceback."""

    async def test_next_departures_reports_an_unknown_stop_without_raising(self) -> None:
        """A stop matching nothing must return guidance, not an exception."""
        out = await _call("next_departures", stop="NoSuchPlaceInBordeaux")
        assert "No stop matches" in out

    async def test_timetable_rejects_a_malformed_date_without_raising(self) -> None:
        """An unparsable service_date must be refused cleanly."""
        out = await _call("timetable", stop=STATION_ID, service_date="not-a-date")
        assert "Invalid date" in out


class TestUnknownLine:
    """A line filter matching nothing must answer with guidance, not a tool error."""

    async def test_timetable_with_an_unknown_line(self) -> None:
        """An unmatched line on the timetable points at list_lines."""
        out = await _call(
            "timetable", stop=STATION_ID, service_date=WEEKDAY_DATE.isoformat(), line="ZZZ"
        )
        assert out == "No line matches 'ZZZ'. Try list_lines to see what exists."

    async def test_timetable_with_an_unknown_line_outside_the_feed(self) -> None:
        """A date with no service at all must not hide an unknown line."""
        out = await _call("timetable", stop=STATION_ID, service_date="2030-01-01", line="ZZ")
        assert out == "No line matches 'ZZ'. Try list_lines to see what exists."

    async def test_timetable_with_a_lowercase_line(self) -> None:
        """'b' is tram B, not an unknown line."""
        out = await _call(
            "timetable", stop=STATION_ID, service_date=WEEKDAY_DATE.isoformat(), line="b"
        )
        assert "No line matches" not in out
        assert "Tram B" in out

    async def test_line_stops_with_an_unknown_line(self) -> None:
        """line_stops on a line that does not exist points at list_lines."""
        out = await _call("line_stops", line="ZZZ")
        assert out == "No line matches 'ZZZ'. Try list_lines to see what exists."

    async def test_next_departures_fallback_with_an_unknown_line(self, monkeypatch) -> None:
        """The timetable fallback must not crash on a line SIRI simply ignored."""

        async def no_realtime(settings, stop_id, line=None, limit=10):
            return []

        monkeypatch.setattr(server.siri, "next_departures", no_realtime)
        out = await _call("next_departures", stop=STATION_ID, line="ZZZ")
        assert out == "No line matches 'ZZZ'. Try list_lines to see what exists."


class TestServiceAlertsStopFilter:
    """`stop` narrows service_alerts to the lines actually serving that stop."""

    async def test_stop_filter_keeps_only_alerts_on_lines_serving_it(self, monkeypatch) -> None:
        """Quinconces is served by tram B (route 60), not by bus 11 (route 11)."""

        async def alerts(settings, line=None, route_names=None, active_only=True):
            return [
                ServiceAlert(id="tram", header="Travaux ligne B", line_ids=["60"]),
                ServiceAlert(id="bus", header="Retards ligne 11", line_ids=["11"]),
            ]

        monkeypatch.setattr(server.gtfs_rt, "service_alerts", alerts)

        out = await _call("service_alerts", stop=STATION_ID)

        assert "Travaux ligne B" in out
        assert "Retards ligne 11" not in out

    async def test_stop_and_line_filters_combine_with_and(self, monkeypatch) -> None:
        """A line filter that Quinconces's own line does not match yields nothing."""

        async def alerts(settings, line=None, route_names=None, active_only=True):
            # gtfs_rt.service_alerts itself applies the line filter; a filter
            # for '11' at a call for STATION_ID (route 60) leaves nothing to
            # even reach the stop filter, exactly like the real client would.
            if line is not None and line.lower() != "11":
                return []
            return [ServiceAlert(id="bus", header="Retards ligne 11", line_ids=["11"])]

        monkeypatch.setattr(server.gtfs_rt, "service_alerts", alerts)

        out = await _call("service_alerts", stop=STATION_ID, line="11")

        assert "No disruption" in out

    async def test_matches_a_line_that_does_serve_the_stop(self, monkeypatch) -> None:
        """Filtering the bus stop by its own line 11 keeps the alert."""

        async def alerts(settings, line=None, route_names=None, active_only=True):
            return [ServiceAlert(id="bus", header="Retards ligne 11", line_ids=["11"])]

        monkeypatch.setattr(server.gtfs_rt, "service_alerts", alerts)

        out = await _call("service_alerts", stop=BUS_STOP1_ID, line="11")

        assert "Retards ligne 11" in out

    async def test_stop_filter_also_keeps_an_alert_naming_the_stop_directly(
        self, monkeypatch
    ) -> None:
        """A stop-scoped informed_entity (allowed by spec, rare in practice) still matches."""

        async def alerts(settings, line=None, route_names=None, active_only=True):
            return [ServiceAlert(id="closed", header="Arrêt fermé", stop_ids=[STATION_ID])]

        monkeypatch.setattr(server.gtfs_rt, "service_alerts", alerts)

        out = await _call("service_alerts", stop=STATION_ID)

        assert "Arrêt fermé" in out

    async def test_unknown_stop_reports_guidance(self) -> None:
        """A stop matching nothing must return guidance, not an empty alert list."""
        out = await _call("service_alerts", stop="NoSuchPlaceInBordeaux")
        assert "No stop matches" in out


class TestNextDeparturesAlerts:
    """next_departures appends a compact Alerts section, never at the cost of the board."""

    async def test_no_alert_adds_nothing(self) -> None:
        """The default (alert-free) wiring must not print an Alerts section at all."""
        out = await _call("next_departures", stop=STATION_ID)
        assert "Alerts:" not in out

    async def test_an_alert_on_the_stops_line_is_appended(self, monkeypatch) -> None:
        """An alert on route 60 (tram B) must trail the Quinconces board."""

        async def alerts(settings, line=None, route_names=None, active_only=True):
            return [
                ServiceAlert(
                    id="a1", header="Travaux ligne B", effect="DETOUR", line_ids=["60"]
                )
            ]

        monkeypatch.setattr(server.gtfs_rt, "service_alerts", alerts)

        async def with_realtime(settings, stop_id, line=None, limit=10):
            return [
                Departure(
                    line_name="B",
                    line_id="60",
                    destination="Pessac Centre",
                    scheduled=datetime(2026, 9, 15, 7, 5, tzinfo=PARIS),
                    expected=datetime(2026, 9, 15, 7, 5, tzinfo=PARIS),
                    realtime=True,
                )
            ]

        monkeypatch.setattr(server.siri, "next_departures", with_realtime)

        out = await _call("next_departures", stop=STATION_ID)

        assert "Alerts:" in out
        assert "Travaux ligne B (detour)" in out

    async def test_an_alert_on_an_unrelated_line_is_not_appended(self, monkeypatch) -> None:
        """Bus 11's disruption must not show up on the (tram-only) Quinconces board."""

        async def alerts(settings, line=None, route_names=None, active_only=True):
            return [ServiceAlert(id="a1", header="Retards ligne 11", line_ids=["11"])]

        monkeypatch.setattr(server.gtfs_rt, "service_alerts", alerts)

        out = await _call("next_departures", stop=STATION_ID)

        assert "Alerts:" not in out

    async def test_an_alerts_outage_leaves_the_board_intact(self, monkeypatch) -> None:
        """A broken alerts feed must not prevent the departure board from rendering."""

        async def broken(settings, line=None, route_names=None, active_only=True):
            raise server.gtfs_rt.GtfsRtError("feed down")

        monkeypatch.setattr(server.gtfs_rt, "service_alerts", broken)

        async def with_realtime(settings, stop_id, line=None, limit=10):
            return [
                Departure(
                    line_name="B",
                    line_id="60",
                    destination="Pessac Centre",
                    scheduled=datetime(2026, 9, 15, 7, 5, tzinfo=PARIS),
                    expected=datetime(2026, 9, 15, 7, 5, tzinfo=PARIS),
                    realtime=True,
                )
            ]

        monkeypatch.setattr(server.siri, "next_departures", with_realtime)

        out = await _call("next_departures", stop=STATION_ID)

        assert "departures at" in out
        assert "Pessac Centre" in out
        assert "Alerts:" not in out


class TestTimetableDirectionFilter:
    """The direction filter must actually narrow a multi-platform stop's board."""

    async def test_keeps_only_departures_matching_the_terminus(self) -> None:
        """Filtering to 'Pessac' must drop the platform-B trip towards Quinconces."""
        out = await _call(
            "timetable",
            stop=STATION_ID,
            service_date=WEEKDAY_DATE.isoformat(),
            direction="Pessac",
        )
        assert out.count("Pessac Centre") == 4
        assert "07:15" not in out


class TestTimetableDefaultDate:
    """Without a date, the timetable is that of the service day still running."""

    async def test_before_4am_defaults_to_yesterdays_service_date(self, monkeypatch) -> None:
        """At 00:30 the night runs still out belong to yesterday's timetable."""
        monkeypatch.setattr(
            server, "datetime", frozen_datetime(datetime(2026, 9, 16, 0, 30, tzinfo=PARIS))
        )
        out = await _call("timetable", stop=STATION_ID)
        assert "timetable for 2026-09-15" in out

    async def test_from_4am_defaults_to_todays_date(self, monkeypatch) -> None:
        """Once the rollover hour has passed, today is today again."""
        monkeypatch.setattr(
            server, "datetime", frozen_datetime(datetime(2026, 9, 16, 4, 0, tzinfo=PARIS))
        )
        out = await _call("timetable", stop=STATION_ID)
        assert "timetable for 2026-09-16" in out

    async def test_an_explicit_date_is_taken_as_given(self, monkeypatch) -> None:
        """The rollover only applies to the default, never to a date the caller gave."""
        monkeypatch.setattr(
            server, "datetime", frozen_datetime(datetime(2026, 9, 16, 0, 30, tzinfo=PARIS))
        )
        out = await _call("timetable", stop=STATION_ID, service_date="2026-09-16")
        assert "timetable for 2026-09-16" in out


class TestTimetableQueries:
    """The timetable tool must not re-run the same query per platform and per slice."""

    async def test_one_timetable_query_per_call(self, monkeypatch) -> None:
        """Two platforms, a limit and a first/last summary still cost one query."""
        calls = []
        real = server.gtfs_static.timetable

        def spy(*args, **kwargs):
            calls.append(args)
            return real(*args, **kwargs)

        monkeypatch.setattr(server.gtfs_static, "timetable", spy)
        out = await _call(
            "timetable", stop=STATION_ID, service_date=WEEKDAY_DATE.isoformat(), limit=2
        )
        assert len(calls) == 1
        assert "first 06:00 (B), last 01:22 (next day) (B)" in out
        assert "07:15" in out
        assert "23:50" not in out


class TestNextDeparturesFallback:
    """When real time has nothing to say, the printed timetable must fill in."""

    @pytest.fixture
    def no_siri(self, monkeypatch) -> None:
        """Make SIRI answer with nothing, as it does once service has ended."""

        async def no_realtime(settings, stop_id, line=None, limit=10):
            return []

        monkeypatch.setattr(server.siri, "next_departures", no_realtime)

    @staticmethod
    def _freeze(monkeypatch, *moment: int) -> None:
        """Pin the server's clock to a Europe/Paris wall-clock time."""
        monkeypatch.setattr(
            server, "datetime", frozen_datetime(datetime(*moment, tzinfo=PARIS))
        )

    async def test_falls_back_to_the_schedule_when_realtime_is_empty(
        self, monkeypatch, no_siri
    ) -> None:
        """An empty SIRI response must yield what is still to come, not a blank board."""
        self._freeze(monkeypatch, 2026, 9, 15, 7, 0)

        out = await _call("next_departures", stop=STATION_ID)

        assert "departures at 07:00" in out
        assert "No departures reported" not in out
        assert "scheduled only" in out
        assert "07:15" in out
        assert "06:00" not in out

    async def test_keeps_a_departure_due_within_the_grace_minute(
        self, monkeypatch, no_siri
    ) -> None:
        """A tram scheduled thirty seconds ago may still be at the platform."""
        self._freeze(monkeypatch, 2026, 9, 15, 6, 0, 30)

        out = await _call("next_departures", stop=STATION_ID, limit=1)

        assert "06:00" in out
        assert "now" in out

    async def test_after_midnight_shows_yesterdays_night_service(
        self, monkeypatch, no_siri
    ) -> None:
        """At 00:30 the 25:22:31 run of the previous service day is still ahead."""
        self._freeze(monkeypatch, 2026, 9, 16, 0, 30)

        out = await _call("next_departures", stop=STATION_ID, limit=3)

        assert "01:22" in out
        assert out.index("01:22") < out.index("06:00") < out.index("07:15")
        # Yesterday's 24:08:51 left at 00:08, before now.
        assert "00:08" not in out

    async def test_applies_gtfs_rt_delays_to_scheduled_entries(
        self, monkeypatch, no_siri
    ) -> None:
        """A trip GTFS-RT reports late shows its expected time and the delay."""
        self._freeze(monkeypatch, 2026, 9, 15, 5, 50)

        async def late(settings):
            return {"B_WD_D0_1": 120}

        monkeypatch.setattr(server.gtfs_rt, "trip_updates", late)

        out = await _call("next_departures", stop=STATION_ID, limit=2)
        rows = out.splitlines()[2:]

        assert "06:02" in rows[0]
        assert "(+2 min)" in rows[0]
        assert "scheduled only" not in rows[0]
        assert "07:15" in rows[1]
        assert "scheduled only" in rows[1]

    async def test_delay_goes_to_the_running_trip_not_tomorrows_run(
        self, monkeypatch, no_siri
    ) -> None:
        """At 00:30, a delay on the 25:22 trip is yesterday's run, not tonight's."""
        self._freeze(monkeypatch, 2026, 9, 16, 0, 30)

        async def late(settings):
            return {"B_WD_D0_4": 300}

        monkeypatch.setattr(server.gtfs_rt, "trip_updates", late)

        out = await _call("next_departures", stop=STATION_ID)

        assert out.count("+5 min") == 1
        assert "01:27" in out

    async def test_a_gtfs_rt_outage_leaves_the_plain_schedule(
        self, monkeypatch, no_siri
    ) -> None:
        """A failing trip-updates feed must degrade to the timetable, not to an error."""
        self._freeze(monkeypatch, 2026, 9, 15, 7, 0)

        async def broken(settings):
            raise server.gtfs_rt.GtfsRtError("feed down")

        monkeypatch.setattr(server.gtfs_rt, "trip_updates", broken)

        out = await _call("next_departures", stop=STATION_ID)

        assert "07:15" in out
        assert "scheduled only" in out

    async def test_uses_the_realtime_board_when_siri_has_data(self, monkeypatch) -> None:
        """When SIRI does answer, the real-time board must be used, not the fallback."""

        async def with_realtime(settings, stop_id, line=None, limit=10):
            return [
                Departure(
                    line_name="B",
                    line_id="60",
                    destination="Pessac Centre",
                    scheduled=datetime(2026, 9, 15, 7, 5, tzinfo=PARIS),
                    expected=datetime(2026, 9, 15, 7, 6, tzinfo=PARIS),
                    delay_seconds=60,
                    realtime=True,
                )
            ]

        monkeypatch.setattr(server.siri, "next_departures", with_realtime)

        out = await _call("next_departures", stop=STATION_ID)

        assert "departures at" in out
        assert "timetable for" not in out


class TestGtfsInstant:
    """GTFS times count from noon minus 12 h, which only matters on DST days."""

    def test_night_time_lands_on_the_next_calendar_day(self) -> None:
        """25:22:31 on the 15th is 01:22:31 on the 16th."""
        moment = server._gtfs_instant(date(2026, 9, 15), "25:22:31")
        assert moment == datetime(2026, 9, 16, 1, 22, 31, tzinfo=PARIS)

    def test_spring_forward_day_keeps_the_wall_clock_time(self) -> None:
        """On the day clocks skip 02:00-03:00, 08:00:00 still means 08:00 local."""
        moment = server._gtfs_instant(date(2026, 3, 29), "08:00:00")
        assert moment == datetime(2026, 3, 29, 8, 0, tzinfo=PARIS)
        assert moment.astimezone(PARIS).utcoffset().total_seconds() == 7200


def _scheduled(trip_id: str, departure_time: str, service_date: date):
    """Build one timetable row for the DST tests, which need times the fixture lacks."""
    return ScheduledDeparture(
        line_name="B",
        line_id="60",
        destination="Pessac Centre",
        departure_time=departure_time,
        service_date=service_date.isoformat(),
        trip_id=trip_id,
    )


def _stub_timetable(monkeypatch, rows: dict[date, list]) -> None:
    """Serve ``rows`` per service date in place of the GTFS query."""
    monkeypatch.setattr(
        server,
        "_timetable_for_group",
        lambda engine, group, day, line, direction=None: list(rows.get(day, [])),
    )


class TestUpcomingAcrossDstChanges:
    """The fallback board must reason in elapsed time on the two DST days."""

    def test_autumn_run_that_left_before_the_repeated_hour_is_not_listed(
        self, monkeypatch
    ) -> None:
        """At 02:30 CET, a 26:50:00 run of the 24th left at 02:50 CEST, 40 min ago."""
        eve = date(2026, 10, 24)
        _stub_timetable(monkeypatch, {eve: [_scheduled("NIGHT", "26:50:00", eve)]})
        now = datetime(2026, 10, 25, 1, 30, tzinfo=UTC).astimezone(PARIS)
        assert now.fold == 1

        board = server._upcoming_from_schedule(None, None, now, None, None, 10, {})

        assert board == []

    def test_spring_delay_lands_on_a_wall_clock_time_that_exists(
        self, monkeypatch
    ) -> None:
        """01:55 CET plus ten minutes is 03:05 CEST, never the skipped 02:05."""
        eve = date(2026, 3, 28)
        _stub_timetable(monkeypatch, {eve: [_scheduled("NIGHT", "25:55:00", eve)]})
        now = datetime(2026, 3, 29, 1, 50, tzinfo=PARIS)

        board = server._upcoming_from_schedule(
            None, None, now, None, None, 10, {"NIGHT": 600}
        )

        assert len(board) == 1
        assert board[0].expected.astimezone(PARIS).strftime("%H:%M") == "03:05"


class TestDelayAttribution:
    """A GTFS-RT delay belongs to one run of a trip, even when that run is gone."""

    def test_an_early_run_below_the_cutoff_keeps_its_delay(self, monkeypatch) -> None:
        """A run 15 min early drops off the board without lending its delay to tomorrow."""
        yesterday, today = date(2026, 9, 15), date(2026, 9, 16)
        _stub_timetable(
            monkeypatch,
            {
                yesterday: [_scheduled("NIGHT", "24:40:00", yesterday)],
                today: [_scheduled("NIGHT", "24:40:00", today)],
            },
        )
        now = datetime(2026, 9, 16, 0, 30, tzinfo=PARIS)

        board = server._upcoming_from_schedule(
            None, None, now, None, None, 10, {"NIGHT": -900}
        )

        assert len(board) == 1
        assert board[0].scheduled == datetime(2026, 9, 17, 0, 40, tzinfo=PARIS)
        assert board[0].delay_seconds is None
        assert not board[0].realtime


class TestVehiclePositionsWiring:
    """The tool must fill in what the real-time feed alone cannot know."""

    async def test_fills_in_mode_from_the_static_route_lookup(self, monkeypatch) -> None:
        """A vehicle reported with an UNKNOWN mode must be labelled 'Tram' via route 60."""

        async def one_vehicle(settings, line=None, bbox=None, route_names=None, stop_names=None):
            return [
                VehiclePosition(
                    vehicle_id="v1",
                    line_id="60",
                    line_name="60",
                    mode=TransportMode.UNKNOWN,
                    lat=44.84,
                    lon=-0.58,
                    label="Pessac",
                )
            ]

        monkeypatch.setattr(server.gtfs_rt, "vehicle_positions", one_vehicle)

        out = await _call("vehicle_positions")

        assert "Tram" in out
        assert "Pessac" in out


class TestListLines:
    """A basic sanity check that the tool wiring reaches the static query layer."""

    async def test_filters_by_mode(self) -> None:
        """Filtering to 'tram' must exclude the bus lines from the mini fixture."""
        out = await _call("list_lines", mode="tram")
        assert "Bus" not in out
        assert "Tram" in out


class TestBikeStationsAndParkAndRide:
    """The two Bordeaux Métropole open-data tools, gated on BM_API_TOKEN."""

    def _enable_token(self, monkeypatch) -> None:
        """Swap in a Settings carrying a (fake) BM_API_TOKEN.

        Settings is a frozen dataclass, so the token cannot be patched in
        place; a whole new instance replaces `server._settings` instead.
        """
        import dataclasses

        monkeypatch.setattr(
            server, "_settings", dataclasses.replace(server._settings, saeiv_token="fake-token")
        )

    async def test_bike_stations_without_a_token_explains_how_to_enable_it(self) -> None:
        """The default test settings carry no token: a one-line explanation, not an error."""
        out = await _call("bike_stations")
        assert "BM_API_TOKEN" in out

    async def test_park_and_ride_without_a_token_explains_how_to_enable_it(self) -> None:
        """Same explanation for the other open-data tool."""
        out = await _call("park_and_ride")
        assert "BM_API_TOKEN" in out

    async def test_bike_stations_resolves_near_to_a_stops_position(self, monkeypatch) -> None:
        """`near` is resolved through the normal stop lookup, then passed as coordinates."""
        self._enable_token(monkeypatch)
        seen: dict = {}

        async def fake_bike_stations(settings, latitude, longitude, radius_m, limit):
            seen.update(latitude=latitude, longitude=longitude, radius_m=radius_m, limit=limit)
            return []

        monkeypatch.setattr(server.bm_opendata, "bike_stations", fake_bike_stations)

        out = await _call("bike_stations", near=STATION_ID)

        # STATION_ID expands to its platforms; PLAT_A is the busiest one.
        assert seen["latitude"] == pytest.approx(44.8413)
        assert seen["longitude"] == pytest.approx(-0.5731)
        assert "No bike station found" in out

    async def test_bike_stations_reports_an_unknown_stop(self, monkeypatch) -> None:
        """A `near` value matching no stop must not reach the open-data source at all."""
        self._enable_token(monkeypatch)
        out = await _call("bike_stations", near="Nowhere At All")
        assert "No stop matches" in out

    async def test_park_and_ride_defaults_to_park_and_ride_only(self, monkeypatch) -> None:
        """The include_paid_parking flag must reach the source as park_and_ride_only."""
        self._enable_token(monkeypatch)
        seen: dict = {}

        async def fake_park_and_ride(settings, latitude, longitude, radius_m, limit, **kwargs):
            seen.update(kwargs)
            return []

        monkeypatch.setattr(server.bm_opendata, "park_and_ride", fake_park_and_ride)

        await _call("park_and_ride")
        assert seen["park_and_ride_only"] is True

        await _call("park_and_ride", include_paid_parking=True)
        assert seen["park_and_ride_only"] is False


class TestToolAnnotations:
    """Every tool is read-only: no tool here writes to any store it touches."""

    async def test_every_tool_is_annotated_read_only(self) -> None:
        """All eleven registered tools advertise the read-only MCP hints."""
        async with Client(server.mcp) as client:
            tools = await client.list_tools()
        assert len(tools) == 11
        for tool in tools:
            assert tool.annotations is not None, tool.name
            assert tool.annotations.read_only_hint is True, tool.name
            assert tool.annotations.destructive_hint is False, tool.name
            assert tool.annotations.idempotent_hint is True, tool.name
            assert tool.annotations.title, tool.name


class TestPrompts:
    """The prompt templates must be registered and render without any I/O."""

    async def test_every_prompt_is_listed(self):
        """All five templates are advertised, each with a description."""
        async with Client(server.mcp) as client:
            prompts = await client.list_prompts()
        names = {prompt.name for prompt in prompts}
        assert names == {
            "departures_brief",
            "last_service",
            "line_status",
            "around_here",
            "plan_route",
        }
        assert all(prompt.description for prompt in prompts)

    async def test_optional_arguments_are_optional(self):
        """A prompt with only its mandatory argument still renders."""
        async with Client(server.mcp) as client:
            result = await client.get_prompt("departures_brief", {"stop": "Quinconces"})
        text = result.messages[0].content.text
        assert "Quinconces" in text
        assert "next_departures" in text

    async def test_arguments_reach_the_template(self):
        """Every argument given is woven into the rendered text."""
        async with Client(server.mcp) as client:
            result = await client.get_prompt(
                "last_service",
                {"stop": "Quinconces", "direction": "Pessac", "line": "B"},
            )
        text = result.messages[0].content.text
        assert "Quinconces" in text
        assert "Pessac" in text
        assert "line B" in text

    async def test_rendering_touches_no_engine(self, monkeypatch):
        """Fetching a prompt never triggers the GTFS import."""

        async def _explode() -> None:
            raise AssertionError("a prompt must not open the database")

        monkeypatch.setattr(server, "get_engine", _explode)
        async with Client(server.mcp) as client:
            result = await client.get_prompt("plan_route", {"origin": "A", "destination": "B"})
        assert "plan_trip" in result.messages[0].content.text


class TestCliTransport:
    """--transport/--host/--port, and their env fallback, without a real server.

    ``parse_args`` is a pure function (argv in, Namespace out), so these never
    need to start anything; ``mcp.run`` itself is monkeypatched to a recorder
    for the ``main()`` wiring tests.
    """

    def test_defaults_to_stdio_with_no_flags_and_no_env(self) -> None:
        """With nothing set, the server still starts the way it always has."""
        settings = Settings(database_url="sqlite+pysqlite:///:memory:")
        args = server.parse_args([], settings)
        assert (args.transport, args.host, args.port) == ("stdio", "127.0.0.1", 8000)

    def test_env_supplies_the_defaults_when_no_flag_is_given(self) -> None:
        """Settings built from INFOTBM_* env vars flow through untouched."""
        settings = Settings(
            database_url="sqlite+pysqlite:///:memory:",
            transport="http",
            host="0.0.0.0",
            port=9090,
        )
        args = server.parse_args([], settings)
        assert (args.transport, args.host, args.port) == ("http", "0.0.0.0", 9090)

    def test_cli_flags_override_the_env_backed_defaults(self) -> None:
        """A flag on the command line always wins over its env-derived default."""
        settings = Settings(
            database_url="sqlite+pysqlite:///:memory:",
            transport="http",
            host="0.0.0.0",
            port=9090,
        )
        args = server.parse_args(
            ["--transport", "stdio", "--host", "10.0.0.1", "--port", "1234"], settings
        )
        assert (args.transport, args.host, args.port) == ("stdio", "10.0.0.1", 1234)

    def test_unknown_transport_is_rejected(self) -> None:
        """Argparse's own 'choices' guards against a typo like '--transport htpp'."""
        settings = Settings(database_url="sqlite+pysqlite:///:memory:")
        with pytest.raises(SystemExit):
            server.parse_args(["--transport", "carrier-pigeon"], settings)

    def test_main_runs_stdio_by_default(self, monkeypatch) -> None:
        """main() with no flags must call mcp.run() exactly as it always did."""
        settings = Settings(database_url="sqlite+pysqlite:///:memory:")
        calls: list[tuple[tuple, dict]] = []
        monkeypatch.setattr(server, "_settings", settings)
        monkeypatch.setattr(server.mcp, "run", lambda *a, **kw: calls.append((a, kw)))
        # Keep the real SIGTERM handler out of the pytest process itself.
        monkeypatch.setattr(server, "_terminate_on_sigterm", lambda: None)
        server.main([])
        assert calls == [((), {})]

    def test_stdio_makes_sigterm_exit_with_143(self, monkeypatch) -> None:
        """As PID 1 in a container, stdio mode must still die on `docker stop`."""
        settings = Settings(database_url="sqlite+pysqlite:///:memory:")
        handlers: dict = {}
        exits: list[int] = []
        monkeypatch.setattr(server, "_settings", settings)
        monkeypatch.setattr(server.mcp, "run", lambda *a, **kw: None)
        monkeypatch.setattr(server.signal, "signal", lambda sig, h: handlers.__setitem__(sig, h))
        monkeypatch.setattr(server.os, "_exit", exits.append)
        server.main([])
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert exits == [143]

    def test_http_leaves_sigterm_to_uvicorn(self, monkeypatch) -> None:
        """The http transport leaves SIGTERM to uvicorn's own graceful handler."""
        settings = Settings(database_url="sqlite+pysqlite:///:memory:")
        handlers: dict = {}
        monkeypatch.setattr(server, "_settings", settings)
        monkeypatch.setattr(server.mcp, "run", lambda *a, **kw: None)
        monkeypatch.setattr(server.signal, "signal", lambda sig, h: handlers.__setitem__(sig, h))
        server.main(["--transport", "http"])
        assert handlers == {}

    def test_main_runs_http_with_the_given_host_and_port(self, monkeypatch) -> None:
        """main() with --transport http must pass transport/host/port to mcp.run."""
        settings = Settings(database_url="sqlite+pysqlite:///:memory:")
        calls: list[tuple[tuple, dict]] = []
        monkeypatch.setattr(server, "_settings", settings)
        monkeypatch.setattr(server.mcp, "run", lambda *a, **kw: calls.append((a, kw)))
        server.main(["--transport", "http", "--host", "0.0.0.0", "--port", "9000"])
        assert calls == [((), {"transport": "http", "host": "0.0.0.0", "port": 9000})]
