"""Verify planner options and published alerts through the actual MCP client."""

from unittest.mock import AsyncMock, Mock

import pytest
from fastmcp import Client

from infotbm_mcp import server
from infotbm_mcp.config import Settings
from infotbm_mcp.models import Itinerary, ServiceAlert, TransportMode, TripLeg

from .conftest import PESSAC_ID, PLAT_A_ID, TRAM_ROUTE_ID, WEEKDAY_DATE


@pytest.fixture
async def client(monkeypatch, mini_gtfs_engine, tmp_path):
    """Use local GTFS resolution and explicit offline upstream stubs.

    Yields
    ------
    fastmcp.Client
        Connected client exercising the registered tool and validation schema.
    """
    monkeypatch.setattr(server, "_engine", mini_gtfs_engine)
    monkeypatch.setattr(server, "_runtime", None)
    monkeypatch.setattr(server, "_name_cache", None)
    monkeypatch.setattr(server, "_mode_cache", None)
    monkeypatch.setattr(server, "_settings", Settings(
        api_key="test-key", database_url="sqlite+pysqlite:///:memory:", cache_dir=tmp_path,
    ))
    monkeypatch.setattr(server, "get_engine", AsyncMock(return_value=mini_gtfs_engine))
    monkeypatch.setattr(server.gtfs_rt, "service_alerts", AsyncMock(return_value=[]))
    async with Client(server.mcp) as connected:
        yield connected


def _itinerary() -> Itinerary:
    """Build one scheduled direct tram as a stable backend response.

    Returns
    -------
    Itinerary
        A scheduled journey without a cancellation assertion.
    """
    return Itinerary(service_date=WEEKDAY_DATE.isoformat(), legs=[TripLeg(
        line_name="B", line_id=TRAM_ROUTE_ID, mode=TransportMode.TRAM,
        destination="Pessac Centre", trip_id="B_WD_D0_1",
        board_stop_id=PLAT_A_ID, board_stop_name="Quinconces - Quai A",
        departure_time="06:00:00", alight_stop_id=PESSAC_ID,
        alight_stop_name="Pessac Centre", arrival_time="06:15:00",
    )])


@pytest.mark.parametrize("deadline, expected", [("07:30", "07:30:00"), ("01:00", "25:00:00")])
async def test_arrival_deadline_is_forwarded_without_next_day_retry(
    client, monkeypatch, deadline, expected,
) -> None:
    """An empty arrival-by answer stays within the requested service deadline."""
    backend = Mock(return_value=[])
    monkeypatch.setattr(server.planner, "plan_trips", backend)
    response = await client.call_tool("plan_trip", {
        "origin": PLAT_A_ID, "destination": PESSAC_ID,
        "service_date": WEEKDAY_DATE.isoformat(), "arrival_time": deadline,
    })
    backend.assert_called_once()
    assert backend.call_args.args[3] == WEEKDAY_DATE
    assert backend.call_args.args[4] == expected
    assert backend.call_args.kwargs["arrive_by"] is True
    assert response.data["status"] == "empty"
    assert response.data["data"]["itineraries"] == []
    assert "first journeys of the" not in response.content[0].text


async def test_conflicting_times_are_rejected_before_engine_lookup(client) -> None:
    """Mutually exclusive clocks fail before any database initialization."""
    response = await client.call_tool("plan_trip", {
        "origin": PLAT_A_ID, "destination": PESSAC_ID,
        "departure_time": "06:00", "arrival_time": "07:00",
    })
    server.get_engine.assert_not_awaited()
    assert response.data["status"] == "invalid_input"
    assert "Choose departure_time or arrival_time" in response.content[0].text


async def test_transfer_and_walking_options_reach_the_backend(client, monkeypatch) -> None:
    """The registered schema forwards independent constraints without dropping them."""
    backend = Mock(return_value=[_itinerary()])
    monkeypatch.setattr(server.planner, "plan_trips", backend)
    response = await client.call_tool("plan_trip", {
        "origin": PLAT_A_ID, "destination": PESSAC_ID,
        "service_date": WEEKDAY_DATE.isoformat(), "departure_time": "05:30",
        "max_transfers": 2, "min_transfer_seconds": 345,
        "max_walk_meters": 180, "walking_speed_mps": 1.1,
    })
    backend.assert_called_once()
    assert backend.call_args.kwargs == {
        "max_transfers": 2, "min_transfer_seconds": 345, "max_walk_meters": 180,
        "walking_speed_mps": 1.1, "arrive_by": False,
    }
    assert response.data["data"]["search_exhaustive"] is False
    assert response.data["data"]["walking_distance_is_estimated"] is True


async def test_only_relevant_alerts_decorate_a_still_scheduled_itinerary(
    client, monkeypatch,
) -> None:
    """A line alert adds context without cancelling a specific scheduled vehicle."""
    monkeypatch.setattr(server.planner, "plan_trips", Mock(return_value=[_itinerary()]))
    monkeypatch.setattr(server.gtfs_rt, "service_alerts", AsyncMock(return_value=[
        ServiceAlert(id="related", header="Tram B diversion", effect="DETOUR",
                     line_ids=[TRAM_ROUTE_ID], line_names=["B"]),
        ServiceAlert(id="unrelated", header="Bus 11 disruption", effect="DETOUR",
                     line_ids=["11"], line_names=["11"]),
    ]))
    response = await client.call_tool("plan_trip", {
        "origin": PLAT_A_ID, "destination": PESSAC_ID,
        "service_date": WEEKDAY_DATE.isoformat(), "departure_time": "05:30",
    })
    text = response.content[0].text
    assert "Tram B diversion" in text
    assert "Bus 11 disruption" not in text
    assert "Scheduled times only" in text
    assert "cancel" not in text.lower()
    payload = response.data["data"]
    assert [alert["id"] for alert in payload["alerts"]] == ["related"]
    assert payload["itineraries"][0]["legs"][0]["trip_id"] == "B_WD_D0_1"
