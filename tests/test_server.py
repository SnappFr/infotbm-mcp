"""End-to-end tests for the MCP tools, driven through an in-memory MCP client.

The GTFS cache is swapped for the mini-GTFS fixture and every network source
(SIRI, GTFS-RT) is stubbed out per test, so these exercise the real tool
wiring (resolution, formatting, fallbacks) without ever touching the network
or downloading anything.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastmcp import Client

from infotbm_mcp import server
from infotbm_mcp.config import Settings
from infotbm_mcp.models import Departure, TransportMode, VehiclePosition

from .conftest import STATION_ID, WEEKDAY_DATE, frozen_datetime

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
    monkeypatch.setattr(
        server.loader, "ensure_ready", lambda engine, settings, force=False: None
    )


async def _call(tool: str, **arguments) -> str:
    """Call one MCP tool through an in-memory client and return its text."""
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments)
        return result.data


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


class TestNextDeparturesFallback:
    """When real time has nothing to say, the printed timetable must fill in."""

    async def test_falls_back_to_the_schedule_when_realtime_is_empty(self, monkeypatch) -> None:
        """An empty SIRI response must yield a scheduled board, not a blank one."""

        async def no_realtime(settings, stop_id, line=None, limit=10):
            return []

        monkeypatch.setattr(server.siri, "next_departures", no_realtime)
        monkeypatch.setattr(
            server, "datetime", frozen_datetime(datetime(2026, 9, 15, 7, 0, tzinfo=PARIS))
        )

        out = await _call("next_departures", stop=STATION_ID)

        assert "timetable for 2026-09-15" in out
        assert "No departures reported" not in out
        assert "06:00" in out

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
        assert "line_stops" in result.messages[0].content.text
