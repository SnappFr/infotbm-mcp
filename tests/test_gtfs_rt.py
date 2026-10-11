"""Tests for the GTFS-RT (protobuf) real-time client.

Everything here runs offline against the recorded fixtures in
``tests/fixtures/``: real vehicle positions, trip updates and alerts,
captured from the live Bordeaux feed and replayed through respx.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from google.transit import gtfs_realtime_pb2

from infotbm_mcp.cache import TTLCache
from infotbm_mcp.config import MECATRAN_BASE, Settings
from infotbm_mcp.source_quality import source_status
from infotbm_mcp.sources import gtfs_rt

from .conftest import frozen_datetime

FIXTURES = Path(__file__).parent / "fixtures"
VEHICLES_URL = f"{MECATRAN_BASE}/gtfsfeed/vehicles/bordeaux"
TRIP_UPDATES_URL = f"{MECATRAN_BASE}/gtfsfeed/realtime/bordeaux"
ALERTS_URL = f"{MECATRAN_BASE}/gtfsfeed/alerts/bordeaux"


@pytest.mark.parametrize("failure", ["http", "timeout"])
async def test_errors_and_health_logs_never_disclose_credentials(
    respx_mock, settings, caplog, failure
) -> None:
    """GTFS health and request logs never contain configured API credentials."""
    caplog.set_level(logging.DEBUG)
    route = respx_mock.get(VEHICLES_URL)
    if failure == "http":
        route.mock(return_value=httpx.Response(403))
    else:
        route.mock(side_effect=httpx.ConnectError(f"apiKey={settings.api_key}"))
    health = await gtfs_rt.feed_health(settings, "vehicles")
    assert not health.available
    assert settings.api_key not in health.detail
    assert settings.api_key not in caplog.text


async def test_cached_quality_retains_retrieval_time_and_marks_old_feed_stale(
    respx_mock, settings
) -> None:
    """A cache hit keeps the retrieval time of the actual upstream request."""
    respx_mock.get(VEHICLES_URL).mock(
        return_value=httpx.Response(200, content=_bytes("gtfs_rt_vehicles.pb"))
    )
    await gtfs_rt.vehicle_positions(settings)
    first = source_status("gtfsrt:vehicles")
    await gtfs_rt.vehicle_positions(settings)
    second = source_status("gtfsrt:vehicles")
    assert first.retrieved_at == second.retrieved_at
    assert second.observed_at is not None
    assert second.status == "stale"


async def test_stop_delay_prefers_requested_stop_and_labels_trip_estimate(
    respx_mock, settings
) -> None:
    """Later stops use their own departure delay, including an explicit zero."""
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    entity = message.entity.add(id="trip")
    entity.trip_update.trip.trip_id = "T"
    first = entity.trip_update.stop_time_update.add(stop_id="A", stop_sequence=1)
    first.arrival.delay = 60
    second = entity.trip_update.stop_time_update.add(stop_id="B", stop_sequence=2)
    second.arrival.delay = 90
    second.departure.delay = 0
    respx_mock.get(TRIP_UPDATES_URL).mock(
        return_value=httpx.Response(200, content=message.SerializeToString())
    )
    index = await gtfs_rt.stop_trip_updates(settings)
    assert index.for_stop("T", "B").delay_seconds == 0
    assert not index.for_stop("T", "B").is_estimate
    assert index.for_stop("T", stop_sequence=2).delay_seconds == 0
    assert index.for_stop("T", "unknown").delay_seconds == 60
    assert index.for_stop("T", "unknown").is_estimate
    assert index.for_stop("missing", "B") is None
    assert await gtfs_rt.trip_updates(settings) == {"T": 60}

# The alerts fixture's own generation timestamp: comfortably inside the first
# alert's active_period and comfortably before a later alert's period even
# starts, so active-period tests do not depend on the real wall clock.
ALERTS_FIXTURE_NOW = datetime.fromtimestamp(1789686924, tz=UTC)


def _bytes(name: str) -> bytes:
    """Load a recorded GTFS-RT protobuf fixture as raw bytes."""
    return (FIXTURES / name).read_bytes()


@pytest.fixture
def settings() -> Settings:
    """Runtime configuration good enough for a client test: no real key needed."""
    return Settings(api_key="test-key", database_url="sqlite+pysqlite:///:memory:")


@pytest.fixture(autouse=True)
def _reset_module_cache() -> None:
    """Give every test a cold cache: the module-level cache otherwise leaks state."""
    gtfs_rt._cache = TTLCache()


class TestVehiclePositions:
    """Parsing a real vehicle-positions feed into VehiclePosition models."""

    async def test_converts_speed_from_metres_per_second_to_kmh(
        self, respx_mock, settings
    ) -> None:
        """The feed reports m/s; passengers think in km/h."""
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(200, content=_bytes("gtfs_rt_vehicles.pb"))
        )

        vehicles = await gtfs_rt.vehicle_positions(settings)

        bus = next(v for v in vehicles if v.line_id == "15")
        assert bus.speed_kmh == pytest.approx(6.94444465637207 * 3.6)

    async def test_line_filter_only_matches_a_mapped_short_name(
        self, respx_mock, settings
    ) -> None:
        """Without route_names, filtering by the short name 'B' finds nothing.

        This pins down the documented, slightly surprising behaviour: the
        raw route_id ('60') always works as a filter, but the human-readable
        short name only works once a route_names mapping is supplied.
        """
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(200, content=_bytes("gtfs_rt_vehicles.pb"))
        )

        without_mapping = await gtfs_rt.vehicle_positions(settings, line="B")
        with_raw_id = await gtfs_rt.vehicle_positions(settings, line="60")
        with_mapping = await gtfs_rt.vehicle_positions(
            settings, line="B", route_names={"60": "B"}
        )

        assert without_mapping == []
        assert len(with_raw_id) == 9
        assert len(with_mapping) == 9
        assert {v.vehicle_id for v in with_raw_id} == {v.vehicle_id for v in with_mapping}

    async def test_bounding_box_excludes_vehicles_outside_it(self, respx_mock, settings) -> None:
        """A tight bbox around one known vehicle must exclude the other 76."""
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(200, content=_bytes("gtfs_rt_vehicles.pb"))
        )

        vehicles = await gtfs_rt.vehicle_positions(
            settings, bbox=(-0.61, 44.79, -0.60, 44.81)
        )

        assert [v.vehicle_id for v in vehicles] == ["ineo-tram:2305"]

    async def test_resolves_current_stop_via_mapping_falling_back_to_raw_id(
        self, respx_mock, settings
    ) -> None:
        """A stop_names mapping turns a raw stop_id into a readable name."""
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(200, content=_bytes("gtfs_rt_vehicles.pb"))
        )

        without_mapping = await gtfs_rt.vehicle_positions(settings)
        with_mapping = await gtfs_rt.vehicle_positions(
            settings, stop_names={"3736": "Palais de Justice"}
        )

        tram_without = next(v for v in without_mapping if v.vehicle_id == "ineo-tram:2305")
        tram_with = next(v for v in with_mapping if v.vehicle_id == "ineo-tram:2305")
        assert tram_without.current_stop == "3736"
        assert tram_with.current_stop == "Palais de Justice"

    async def test_maps_vehicle_stop_status_enum_to_a_readable_string(
        self, respx_mock, settings
    ) -> None:
        """The protobuf enum value must become one of the documented status strings."""
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(200, content=_bytes("gtfs_rt_vehicles.pb"))
        )

        vehicles = await gtfs_rt.vehicle_positions(settings)

        assert {v.status for v in vehicles} <= {"incoming_at", "stopped_at", "in_transit_to"}
        assert any(v.status is not None for v in vehicles)

    async def test_http_error_raises_gtfs_rt_error_not_httpx(self, respx_mock, settings) -> None:
        """A failing upstream call must surface as GtfsRtError, never a raw httpx exception."""
        respx_mock.get(VEHICLES_URL).mock(return_value=httpx.Response(503))

        with pytest.raises(gtfs_rt.GtfsRtError):
            await gtfs_rt.vehicle_positions(settings)

    async def test_invalid_protobuf_raises_gtfs_rt_error(self, respx_mock, settings) -> None:
        """A 200 response whose body is not valid protobuf must not raise a raw DecodeError."""
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(200, content=b"not a protobuf message, garbage bytes")
        )

        with pytest.raises(gtfs_rt.GtfsRtError):
            await gtfs_rt.vehicle_positions(settings)


class TestTripUpdates:
    """Delay extraction: arrival is checked before departure, per trip."""

    async def test_prefers_arrival_delay_over_departure_delay(self, respx_mock, settings) -> None:
        """When both are present on the first usable stop, arrival wins."""
        respx_mock.get(TRIP_UPDATES_URL).mock(
            return_value=httpx.Response(200, content=_bytes("gtfs_rt_trip_updates.pb"))
        )

        delays = await gtfs_rt.trip_updates(settings)

        assert delays["b_268441283_17"] == -1110

    async def test_omits_a_trip_with_no_delay_anywhere(self, respx_mock, settings) -> None:
        """A trip whose stop_time_update entries carry no delay field is skipped."""
        message = gtfs_realtime_pb2.FeedMessage()
        message.header.gtfs_realtime_version = "2.0"

        with_delay = message.entity.add()
        with_delay.id = "1"
        with_delay.trip_update.trip.trip_id = "trip-with-delay"
        stu = with_delay.trip_update.stop_time_update.add()
        stu.departure.delay = 42

        without_delay = message.entity.add()
        without_delay.id = "2"
        without_delay.trip_update.trip.trip_id = "trip-without-delay"
        stu2 = without_delay.trip_update.stop_time_update.add()
        stu2.stop_id = "some-stop"  # no arrival/departure delay set at all

        respx_mock.get(TRIP_UPDATES_URL).mock(
            return_value=httpx.Response(200, content=message.SerializeToString())
        )

        delays = await gtfs_rt.trip_updates(settings)

        assert delays == {"trip-with-delay": 42}


class TestServiceAlerts:
    """Alerts carry French text and are scoped to lines, never to stops."""

    async def test_extracts_french_text_and_enum_names(self, respx_mock, settings) -> None:
        """header/effect/cause must be readable strings, not raw protobuf enums."""
        respx_mock.get(ALERTS_URL).mock(
            return_value=httpx.Response(200, content=_bytes("gtfs_rt_alerts.pb"))
        )

        alerts = await gtfs_rt.service_alerts(settings, active_only=False)

        market_alert = next(a for a in alerts if "Marché de Bassens" in a.header)
        assert market_alert.effect == "other_effect"
        assert market_alert.cause == "unknown_cause"
        assert market_alert.line_ids == ["07", "460"]

    async def test_filters_by_line_via_route_names_mapping(self, respx_mock, settings) -> None:
        """Restricting to line 'B' (route 460 renamed) excludes every other alert."""
        respx_mock.get(ALERTS_URL).mock(
            return_value=httpx.Response(200, content=_bytes("gtfs_rt_alerts.pb"))
        )

        alerts = await gtfs_rt.service_alerts(
            settings, line="B", route_names={"460": "B"}, active_only=False
        )

        assert alerts
        assert all("B" in a.line_names for a in alerts)

    async def test_active_only_excludes_a_period_that_has_not_started_yet(
        self, respx_mock, settings, monkeypatch
    ) -> None:
        """An alert whose active_period starts after 'now' must be excluded by default."""
        respx_mock.get(ALERTS_URL).mock(
            return_value=httpx.Response(200, content=_bytes("gtfs_rt_alerts.pb"))
        )
        monkeypatch.setattr(gtfs_rt, "datetime", frozen_datetime(ALERTS_FIXTURE_NOW))

        active = await gtfs_rt.service_alerts(settings, active_only=True)
        every_alert = await gtfs_rt.service_alerts(settings, active_only=False)

        assert "RTA:26584" not in {a.id for a in active}
        assert "RTA:26584" in {a.id for a in every_alert}

    async def test_http_error_raises_gtfs_rt_error_not_httpx(self, respx_mock, settings) -> None:
        """A failing upstream call must surface as GtfsRtError, never a raw httpx exception."""
        respx_mock.get(ALERTS_URL).mock(side_effect=httpx.ConnectError("boom"))

        with pytest.raises(gtfs_rt.GtfsRtError):
            await gtfs_rt.service_alerts(settings)

    async def test_records_a_stop_id_when_informed_entity_carries_one(
        self, respx_mock, settings
    ) -> None:
        """The GTFS-RT spec allows a stop-scoped informed_entity; it must survive parsing.

        Built inline rather than as a recorded fixture: the live feed never
        actually carries a stop_id (see the module docstring), so there is
        nothing to record, but the parser must still not drop the field.
        """
        message = gtfs_realtime_pb2.FeedMessage()
        message.header.gtfs_realtime_version = "2.0"
        entity = message.entity.add()
        entity.id = "stop-scoped"
        entity.alert.header_text.translation.add(text="Arrêt fermé", language="fr")
        informed = entity.alert.informed_entity.add()
        informed.stop_id = "PLAT_A"

        respx_mock.get(ALERTS_URL).mock(
            return_value=httpx.Response(200, content=message.SerializeToString())
        )

        alerts = await gtfs_rt.service_alerts(settings, active_only=False)

        assert alerts[0].stop_ids == ["PLAT_A"]
        assert alerts[0].line_ids == []


class TestFeedHealth:
    """feed_status relies on this to never raise, even for a broken feed."""

    async def test_reports_available_with_age_and_entity_count(
        self, respx_mock, settings, monkeypatch
    ) -> None:
        """A healthy feed reports its entity count and an age computed from 'now'."""
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(200, content=_bytes("gtfs_rt_vehicles.pb"))
        )
        later = datetime.fromtimestamp(1789686924 + 42, tz=UTC)
        monkeypatch.setattr(gtfs_rt, "datetime", frozen_datetime(later))

        health = await gtfs_rt.feed_health(settings, "vehicles")

        assert health.available is True
        assert health.entity_count == 77
        assert health.age_seconds == pytest.approx(42.0)

    async def test_reports_unavailable_instead_of_raising(self, respx_mock, settings) -> None:
        """feed_health must catch GtfsRtError and turn it into an unavailable report."""
        respx_mock.get(VEHICLES_URL).mock(return_value=httpx.Response(500))

        health = await gtfs_rt.feed_health(settings, "vehicles")

        assert health.available is False
        assert health.detail is not None
