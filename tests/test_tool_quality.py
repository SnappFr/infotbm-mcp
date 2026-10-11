"""Hermetic MCP integration coverage for quality, structured results and bounds."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastmcp import Client
from google.transit import gtfs_realtime_pb2

from infotbm_mcp import server, source_quality
from infotbm_mcp.cache import TTLCache, cache_metrics
from infotbm_mcp.config import MECATRAN_BASE, SAEIV_BASE, Settings
from infotbm_mcp.models import Departure, VehiclePosition
from infotbm_mcp.sources import bm_opendata, gtfs_rt, saeiv, siri

from .conftest import (
    BUS_STOP1_ID,
    GAMBETTA1_ID,
    GAMBETTA2_ID,
    PLAT_A_ID,
    STATION_ID,
    WEEKDAY_DATE,
    frozen_datetime,
)


@pytest.fixture(autouse=True)
def hermetic_server(monkeypatch, mini_gtfs_engine, tmp_path) -> dict[str, int]:
    """Use the miniature database, reset source state and forbid feed downloads."""
    calls = {"engine": 0}

    async def engine():
        """Return only local fixture data and count actual engine access."""
        calls["engine"] += 1
        return mini_gtfs_engine

    def forbidden_loader(*args, **kwargs):
        """Fail immediately if a tool unexpectedly attempts feed maintenance."""
        raise AssertionError("Integration tests must not run the GTFS loader")

    async def no_alerts(*args, **kwargs):
        """Provide a successful empty alerts source without network activity."""
        source_quality.record_source("gtfsrt:alerts", empty=True)
        return []

    async def no_updates(*args, **kwargs):
        """Provide a successful empty trip-update source without network activity."""
        source_quality.record_source("gtfsrt:trip_updates", empty=True)
        return gtfs_rt.StopTripUpdates()

    monkeypatch.setattr(server, "get_engine", engine)
    monkeypatch.setattr(server, "_runtime", None)
    monkeypatch.setattr(server, "_settings", Settings(
        api_key="synthetic-mcp-api-key", database_url="sqlite+pysqlite:///:memory:",
        cache_dir=tmp_path,
    ))
    monkeypatch.setattr(server, "_name_cache", None)
    monkeypatch.setattr(server, "_mode_cache", None)
    monkeypatch.setattr(server.loader, "ensure_ready", forbidden_loader)
    monkeypatch.setattr(gtfs_rt, "service_alerts", no_alerts)
    monkeypatch.setattr(gtfs_rt, "stop_trip_updates", no_updates)
    monkeypatch.setattr(source_quality, "_statuses", {})
    for module in (siri, gtfs_rt, saeiv, bm_opendata):
        monkeypatch.setattr(module, "_cache", TTLCache())
    return calls


async def call_tool(tool: str, **arguments):
    """Exercise actual MCP serialization through its in-memory client."""
    async with Client(server.mcp) as client:
        return await client.call_tool(tool, arguments)


def payload(result) -> dict:
    """Require structured text to match the readable MCP content exactly."""
    assert result.structured_content is not None
    assert result.structured_content["text"] == result.content[0].text
    return result.structured_content


async def test_stop_results_keep_identifiers_and_labels_in_structured_data() -> None:
    """Machine-readable stop entries correspond to the labels in the displayed table."""
    answer = payload(await call_tool("find_stop", query="Gambetta"))
    assert answer["status"] == "ok"
    assert {entry["id"] for entry in answer["data"]} == {GAMBETTA1_ID, GAMBETTA2_ID}
    for entry in answer["data"]:
        assert entry["name"] in answer["text"]
        assert entry["id"] in answer["text"]


async def test_cold_cache_failure_returns_sanitized_unavailability(monkeypatch) -> None:
    """A first-import outage gives an actionable result without exposing exception text."""
    from infotbm_mcp.runtime import CacheUnavailableError

    async def unavailable():
        """Simulate a cold cache during its failed-import retry deadline."""
        raise CacheUnavailableError("apiKey=synthetic-private-value")

    monkeypatch.setattr(server, "get_engine", unavailable)
    answer = payload(await call_tool("find_stop", query="Gambetta"))
    assert answer["status"] == "unavailable"
    assert "Retry" in answer["text"]
    assert "synthetic-private-value" not in json.dumps(answer)


async def test_ambiguous_stop_alternatives_keep_names_and_identifiers() -> None:
    """Ambiguous partial matches offer alternatives instead of selecting a station."""
    answer = payload(await call_tool("next_departures", stop="Gamb"))
    assert answer["status"] == "ambiguous"
    assert {entry["stop_id"] for entry in answer["data"]} == {GAMBETTA1_ID, GAMBETTA2_ID}
    for entry in answer["data"]:
        assert entry["name"] in answer["text"]
        assert entry["stop_id"] in answer["text"]


@pytest.mark.parametrize("tool,layer", [
    ("bike_stations", "CI_VCUB_P"), ("park_and_ride", "ST_PARK_P"),
])
async def test_bm_outage_and_valid_empty_are_distinct_through_mcp(
    monkeypatch, respx_mock, caplog, tool, layer
) -> None:
    """Chat and structured clients both distinguish an outage from absent stations."""
    caplog.set_level(logging.INFO)
    settings = replace(server.get_settings(), saeiv_token="synthetic-mcp-bm-token")
    monkeypatch.setattr(server, "_settings", settings)
    route = respx_mock.get(f"{SAEIV_BASE}/{layer}").mock(
        return_value=httpx.Response(200, json={"type": "FeatureCollection", "features": []})
    )
    empty = payload(await call_tool(tool))
    assert empty["status"] == "empty"
    assert empty["data"] == []
    assert empty["sources"][0]["status"] == "empty"
    assert "unavailable" not in empty["text"].lower()
    bm_opendata._cache = TTLCache()
    route.mock(return_value=httpx.Response(403, json={"error": settings.saeiv_token}))
    outage = payload(await call_tool(tool))
    assert outage["status"] == "unavailable"
    assert outage["data"] == []
    assert "cannot be determined" in outage["text"]
    assert outage["sources"][0]["status"] == "unavailable"
    assert settings.saeiv_token not in json.dumps(outage)
    assert settings.saeiv_token not in caplog.text


async def test_ordinary_vehicle_answer_marks_stale_observations_and_reuses_retrieval(
    respx_mock
) -> None:
    """Normal position queries reveal old data without presenting a cache hit as retrieval."""
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    message.header.timestamp = int((datetime.now(UTC) - timedelta(minutes=10)).timestamp())
    entity = message.entity.add(id="vehicle")
    entity.vehicle.vehicle.id = "V1"
    entity.vehicle.trip.route_id = "60"
    entity.vehicle.position.latitude = 44.84
    entity.vehicle.position.longitude = -0.57
    entity.vehicle.timestamp = message.header.timestamp
    route = respx_mock.get(f"{MECATRAN_BASE}/gtfsfeed/vehicles/bordeaux").mock(
        return_value=httpx.Response(200, content=message.SerializeToString())
    )
    async with Client(server.mcp) as client:
        first = payload(await client.call_tool("vehicle_positions", {}))
        second = payload(await client.call_tool("vehicle_positions", {}))
    assert first["status"] == second["status"] == "stale"
    assert first["data"][0]["vehicle_id"] == "V1"
    assert first["sources"][0]["observed_at"] is not None
    assert first["sources"][0]["retrieved_at"] == second["sources"][0]["retrieved_at"]
    assert "stale" in first["text"]
    assert route.call_count == 1


async def test_vehicle_source_authentication_error_keeps_credentials_out_of_mcp(
    respx_mock, caplog
) -> None:
    """Actual source failures remain sanitized after tool formatting and serialization."""
    caplog.set_level(logging.INFO)
    respx_mock.get(f"{MECATRAN_BASE}/gtfsfeed/vehicles/bordeaux").mock(
        return_value=httpx.Response(403)
    )
    answer = payload(await call_tool("vehicle_positions"))
    assert answer["status"] == "unavailable"
    assert answer["sources"][0]["status"] == "unavailable"
    assert server.get_settings().api_key not in json.dumps(answer)
    assert server.get_settings().api_key not in caplog.text


async def test_cached_vehicle_quality_is_not_contaminated_by_another_api_key_failure(
    monkeypatch, respx_mock
) -> None:
    """An unrelated failed request cannot replace the metadata of a healthy cache entry."""
    original = server.get_settings()
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    message.header.timestamp = int(datetime.now(UTC).timestamp())
    entity = message.entity.add(id="vehicle")
    entity.vehicle.vehicle.id = "V1"
    entity.vehicle.position.latitude = 44.84
    entity.vehicle.position.longitude = -0.57
    route = respx_mock.get(f"{MECATRAN_BASE}/gtfsfeed/vehicles/bordeaux").mock(side_effect=[
        httpx.Response(200, content=message.SerializeToString()), httpx.Response(403),
    ])
    first = payload(await call_tool("vehicle_positions"))
    monkeypatch.setattr(server, "_settings", replace(original, api_key="synthetic-other-key"))
    failed = payload(await call_tool("vehicle_positions"))
    assert failed["status"] == "unavailable"
    monkeypatch.setattr(server, "_settings", original)
    cached = payload(await call_tool("vehicle_positions"))
    assert cached["status"] == "ok"
    assert cached["sources"][0]["status"] == "ok"
    assert first["sources"][0]["retrieved_at"] == cached["sources"][0]["retrieved_at"]
    assert route.call_count == 2


async def test_cached_bm_failure_keeps_its_own_quality_after_another_token_succeeds(
    monkeypatch, respx_mock
) -> None:
    """A negative cache hit remains unavailable with its original attempt timestamp."""
    original = server.get_settings()
    bad = replace(original, saeiv_token="synthetic-bad-token")
    good = replace(original, saeiv_token="synthetic-good-token")
    route = respx_mock.get(f"{SAEIV_BASE}/CI_VCUB_P").mock(side_effect=[
        httpx.Response(403), httpx.Response(200, json={"features": []}),
    ])
    monkeypatch.setattr(server, "_settings", bad)
    first = payload(await call_tool("bike_stations"))
    monkeypatch.setattr(server, "_settings", good)
    healthy = payload(await call_tool("bike_stations"))
    assert healthy["status"] == "empty"
    monkeypatch.setattr(server, "_settings", bad)
    cached = payload(await call_tool("bike_stations"))
    assert cached["status"] == "unavailable"
    assert first["sources"][0]["retrieved_at"] == cached["sources"][0]["retrieved_at"]
    assert route.call_count == 2


async def test_legacy_successful_source_result_does_not_inherit_historical_registry_state(
    monkeypatch
) -> None:
    """A source without observation metadata cannot borrow an unrelated earlier state."""
    source_quality.record_source(
        "gtfsrt:vehicles", observed_at=datetime.now(UTC) - timedelta(hours=1)
    )

    async def legacy_positions(settings, **kwargs):
        """Simulate an older adapter that returns only models, without metadata."""
        return [VehiclePosition(vehicle_id="fresh", lat=44.84, lon=-0.57)]

    monkeypatch.setattr(gtfs_rt, "vehicle_positions", legacy_positions)
    answer = payload(await call_tool("vehicle_positions"))
    assert answer["status"] == "ok"
    assert not any(source["status"] == "stale" for source in answer["sources"])


async def test_legacy_empty_siri_result_does_not_inherit_a_previous_failure(monkeypatch) -> None:
    """Fallback reasons must describe this request rather than historical source failures."""
    now = datetime.combine(WEEKDAY_DATE, datetime.min.time(), ZoneInfo("Europe/Paris"))
    monkeypatch.setattr(server, "datetime", frozen_datetime(now.replace(hour=7)))
    source_quality.record_source(f"siri:stop-monitoring:{BUS_STOP1_ID}", unavailable=True)

    async def legacy_empty(settings, stop_id, **kwargs):
        """Return a successful empty board from a list-only adapter."""
        return []

    monkeypatch.setattr(siri, "next_departures", legacy_empty)
    answer = payload(await call_tool("next_departures", stop=BUS_STOP1_ID))
    assert "unavailable" not in answer["fallback_reason"].lower()
    assert not any(source["status"] == "unavailable" for source in answer["sources"])


async def test_partial_platform_outage_is_visible_alongside_live_departures(monkeypatch) -> None:
    """One failed platform cannot hide a healthy platform or appear wholly healthy."""
    now = datetime.now(UTC)

    async def platform(settings, stop_id, **kwargs):
        """Return one platform prediction and fail its sibling safely."""
        source = f"siri:stop-monitoring:{stop_id}"
        if stop_id == PLAT_A_ID:
            source_quality.record_source(source, observed_at=now)
            return [Departure(line_name="B", destination="Pessac", expected=now)]
        error = siri.SiriError(source, "timeout")
        source_quality.record_source(source, unavailable=True, detail=str(error))
        raise error

    monkeypatch.setattr(siri, "next_departures", platform)
    answer = payload(await call_tool("next_departures", stop=STATION_ID))
    assert answer["status"] == "partial"
    assert len(answer["data"]) == 1
    assert answer["data"][0]["destination"] == "Pessac"
    assert any(source["status"] == "unavailable" for source in answer["sources"])
    assert "unavailable" in answer["text"]


async def test_siri_failure_static_fallback_is_explicit_and_does_not_disclose_keys(
    monkeypatch, respx_mock, caplog
) -> None:
    """A failed live source still yields labelled schedule data and a safe fallback reason."""
    caplog.set_level(logging.INFO)
    now = datetime.combine(WEEKDAY_DATE, datetime.min.time(), ZoneInfo("Europe/Paris"))
    monkeypatch.setattr(server, "datetime", frozen_datetime(now.replace(hour=7)))
    respx_mock.get(f"{MECATRAN_BASE}/siri/2.0/bordeaux/stop-monitoring.json").mock(
        return_value=httpx.Response(403)
    )
    answer = payload(await call_tool("next_departures", stop=BUS_STOP1_ID))
    assert answer["data"]
    assert all(not departure["realtime"] for departure in answer["data"])
    assert answer["fallback_reason"] is not None
    assert "unavailable" in answer["fallback_reason"].lower()
    assert any(source["status"] == "unavailable" for source in answer["sources"])
    assert "Fallback:" in answer["text"]
    assert "scheduled only" in answer["text"]
    assert server.get_settings().api_key not in json.dumps(answer)
    assert server.get_settings().api_key not in caplog.text


@pytest.mark.parametrize("exact", [True, False])
async def test_schedule_fallback_uses_exact_stop_delay_and_labels_trip_estimate(
    monkeypatch, exact
) -> None:
    """The MCP board selects the stop prediction and labels its less precise fallback."""
    now = datetime.combine(WEEKDAY_DATE, datetime.min.time(), ZoneInfo("Europe/Paris"))
    monkeypatch.setattr(server, "datetime", frozen_datetime(now.replace(hour=7)))

    async def empty_platform(settings, stop_id, **kwargs):
        """Provide an available platform with no current SIRI prediction."""
        source_quality.record_source(f"siri:stop-monitoring:{stop_id}", empty=True)
        return []

    async def delays(settings):
        """Return different trip-level and stop-specific delay values."""
        source_quality.record_source("gtfsrt:trip_updates", observed_at=datetime.now(UTC))
        return gtfs_rt.StopTripUpdates(
            by_stop={("BUS11_WD_1", BUS_STOP1_ID): 180} if exact else {},
            by_trip={"BUS11_WD_1": 60},
        )

    monkeypatch.setattr(siri, "next_departures", empty_platform)
    monkeypatch.setattr(gtfs_rt, "stop_trip_updates", delays)
    answer = payload(await call_tool("next_departures", stop=BUS_STOP1_ID))
    departure = answer["data"][0]
    assert departure["delay_seconds"] == (180 if exact else 60)
    assert departure["delay_is_estimate"] is (not exact)
    assert departure["realtime"] is True
    assert ("trip-level delay estimate" in answer["text"]) is (not exact)
    assert answer["fallback_reason"] is not None


async def test_successful_bike_result_matches_rendered_name_and_availability(
    monkeypatch, respx_mock
) -> None:
    """Successful source models survive MCP serialization with readable availability."""
    monkeypatch.setattr(server, "_settings", replace(
        server.get_settings(), saeiv_token="synthetic-mcp-bm-token"
    ))
    respx_mock.get(f"{SAEIV_BASE}/CI_VCUB_P").mock(return_value=httpx.Response(200, json={
        "type": "FeatureCollection", "features": [{
            "type": "Feature", "geometry": {"type": "Point", "coordinates": [-0.57, 44.84]},
            "properties": {"gid": 7, "nom": "StructuredStation", "nbvelos": 3,
                           "nbplaces": 9, "etat": "CONNECTEE"},
        }],
    }))
    answer = payload(await call_tool("bike_stations"))
    station = answer["data"][0]
    assert answer["status"] == "ok"
    assert station["id"] == "7"
    assert station["name"] == "StructuredStation"
    assert station["bikes_available"] == 3
    assert station["docks_available"] == 9
    assert station["name"] in answer["text"]
    assert "3" in answer["text"] and "9" in answer["text"]


async def test_valid_boundary_length_and_coordinates_are_accepted(hermetic_server) -> None:
    """Validation allows the documented boundaries rather than rejecting valid values."""
    for arguments in (
        {"query": "x" * 256},
        {"latitude": 90, "longitude": 180},
        {"latitude": -90, "longitude": -180},
    ):
        answer = payload(await call_tool("find_stop", **arguments))
        assert answer["status"] == "empty"
    assert hermetic_server["engine"] == 3


async def test_all_text_arguments_are_bounded_and_rejected_before_source_work(
    hermetic_server, respx_mock
) -> None:
    """Every public string parameter advertises and enforces its length limit."""
    before = cache_metrics().get("upstream_requests", 0)
    tested = 0
    async with Client(server.mcp) as client:
        for tool in await client.list_tools():
            properties = tool.input_schema.get("properties", {})
            defaults = {name: "valid" for name in tool.input_schema.get("required", [])}
            for name, definition in properties.items():
                variants = definition.get("anyOf", [definition])
                string = next(
                    (variant for variant in variants if variant.get("type") == "string"), None
                )
                if string is None:
                    continue
                assert 0 < string["maxLength"] <= 256
                arguments = {**defaults, name: "x" * (string["maxLength"] + 1)}
                answer = await client.call_tool(tool.name, arguments, raise_on_error=False)
                assert answer.is_error, (tool.name, name)
                tested += 1
    assert tested >= 20
    assert hermetic_server["engine"] == 0
    assert cache_metrics().get("upstream_requests", 0) == before
    assert not respx_mock.calls


@pytest.mark.parametrize("tool", ["find_stop", "bike_stations", "park_and_ride"])
@pytest.mark.parametrize("coordinates", [
    {"latitude": 91, "longitude": 0}, {"latitude": -91, "longitude": 0},
    {"latitude": 0, "longitude": 181}, {"latitude": 0, "longitude": -181},
])
async def test_invalid_coordinates_are_rejected_before_engine_or_upstream(
    hermetic_server, respx_mock, tool, coordinates
) -> None:
    """Public coordinate bounds are validated before tools can perform work."""
    before = cache_metrics().get("upstream_requests", 0)
    async with Client(server.mcp) as client:
        answer = await client.call_tool(tool, coordinates, raise_on_error=False)
    assert answer.is_error
    assert hermetic_server["engine"] == 0
    assert cache_metrics().get("upstream_requests", 0) == before
    assert not respx_mock.calls
