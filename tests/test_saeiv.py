"""Tests for the SAEIV (XtraData) enrichment source.

No recorded fixture exists for this API (unlike GTFS-RT's protobuf captures),
so every response here is a small, realistic GeoJSON FeatureCollection built
from the fields documented in ``saeiv.py`` itself, served offline via
``respx``. Nothing ever reaches the real ``data.bordeaux-metropole.fr`` host
and no token, real or fake, is required for the no-token paths.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from infotbm_mcp.cache import TTLCache
from infotbm_mcp.config import SAEIV_BASE, Settings
from infotbm_mcp.models import VehiclePosition
from infotbm_mcp.sources import saeiv

LINES_URL = f"{SAEIV_BASE}/{saeiv._LINES_LAYER}"
VEHICLES_URL = f"{SAEIV_BASE}/{saeiv._VEHICLES_LAYER}"
DEVIATIONS_URL = f"{SAEIV_BASE}/{saeiv._DEVIATIONS_LAYER}"

# Two SAEIV lines whose libelle both plausibly end with GTFS short name "11",
# covering the "several candidate gids" branch of fetch_vehicles/enrich_vehicles.
LINE_LIANES_11 = {"gid": 1, "libelle": "Lianes 11"}
LINE_DIRECTE_11 = {"gid": 3, "libelle": "Directe 11"}
LINE_TRAM_A = {"gid": 2, "libelle": "Tram A"}


def _feature(
    properties: dict[str, Any], lon: float | None = None, lat: float | None = None
) -> dict:
    """Build one GeoJSON Feature, optionally with a Point geometry."""
    feature: dict[str, Any] = {"type": "Feature", "properties": properties}
    if lon is not None and lat is not None:
        feature["geometry"] = {"type": "Point", "coordinates": [lon, lat]}
    return feature


def _collection(features: list[dict[str, Any]]) -> dict[str, Any]:
    """Wrap features in a GeoJSON FeatureCollection, as XtraData responds."""
    return {"type": "FeatureCollection", "features": features}


@pytest.fixture(autouse=True)
def _reset_module_cache() -> None:
    """Give every test a cold cache: the cached SV_LIGNE_A layer otherwise leaks state."""
    saeiv._cache = TTLCache()


@pytest.fixture
def settings_no_token() -> Settings:
    """Runtime configuration with SAEIV disabled: the default for most deployments."""
    return Settings(api_key="test-key", saeiv_token=None, database_url="sqlite+pysqlite:///:memory:")


@pytest.fixture
def settings_with_token() -> Settings:
    """Runtime configuration with a (fake) SAEIV token configured."""
    return Settings(
        api_key="test-key", saeiv_token="fake-token", database_url="sqlite+pysqlite:///:memory:"
    )


class TestDisabledWithoutToken:
    """The nominal case for most users: no BM_API_TOKEN configured at all."""

    def test_is_enabled_is_false(self, settings_no_token: Settings) -> None:
        """is_enabled must reflect the absence of a token exactly."""
        assert saeiv.is_enabled(settings_no_token) is False

    async def test_fetch_vehicles_returns_empty_without_any_network_call(
        self, respx_mock, settings_no_token: Settings
    ) -> None:
        """No token must short-circuit before any HTTP request is attempted.

        No respx route is registered: an unexpected call would raise and
        fail the test.
        """
        assert await saeiv.fetch_vehicles(settings_no_token) == []

    async def test_fetch_deviations_returns_empty_without_any_network_call(
        self, respx_mock, settings_no_token: Settings
    ) -> None:
        """Same short-circuit for deviations."""
        assert await saeiv.fetch_deviations(settings_no_token) == []

    async def test_enrich_vehicles_returns_the_input_list_unchanged(
        self, respx_mock, settings_no_token: Settings
    ) -> None:
        """Enrichment must be a true no-op: the very same list object comes back."""
        vehicles = [VehiclePosition(vehicle_id="v1", lat=44.84, lon=-0.57)]

        result = await saeiv.enrich_vehicles(settings_no_token, vehicles)

        assert result is vehicles
        assert result[0].delay_seconds is None
        assert result[0].wheelchair_accessible is None

    async def test_nothing_is_logged_when_saeiv_is_disabled(
        self, respx_mock, settings_no_token: Settings, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The no-token path is nominal, not degraded: it must not warn or error."""
        caplog.set_level("WARNING", logger="infotbm_mcp")
        vehicles = [VehiclePosition(vehicle_id="v1", lat=44.84, lon=-0.57)]

        await saeiv.fetch_vehicles(settings_no_token)
        await saeiv.fetch_deviations(settings_no_token)
        await saeiv.enrich_vehicles(settings_no_token, vehicles)

        assert caplog.records == []


class TestFetchVehiclesWithToken:
    """Fetching and normalising live SAEIV vehicles once a token is configured."""

    async def test_vehicle_layer_coalesces_is_cached_and_returns_independent_rows(
        self, respx_mock, settings_with_token, monkeypatch
    ) -> None:
        """Vehicle caching lasts 15 seconds without sharing mutable enrichments."""
        now = [0.0]
        monkeypatch.setattr("infotbm_mcp.cache.time.monotonic", lambda: now[0])
        respx_mock.get(LINES_URL).mock(
            return_value=httpx.Response(200, json=_collection([_feature(LINE_LIANES_11)]))
        )
        route = respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(200, json=_collection([
                _feature({"gid": 501, "rs_sv_ligne_a": 1})
            ]))
        )
        results = await asyncio.gather(
            *(saeiv.fetch_vehicles(settings_with_token) for _ in range(8))
        )
        assert route.call_count == 1
        results[0][0]["gid"] = "mutated"
        assert results[1][0]["gid"] == 501
        now[0] = 16
        await saeiv.fetch_vehicles(settings_with_token)
        assert route.call_count == 2

    async def test_returns_every_vehicle_joined_with_its_line_libelle(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """Without a line filter, every vehicle comes back with line_libelle resolved."""
        respx_mock.get(LINES_URL).mock(
            return_value=httpx.Response(200, json=_collection([_feature(LINE_LIANES_11)]))
        )
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [_feature({"gid": 501, "rs_sv_ligne_a": 1, "retard": 30}, -0.57, 44.84)]
                ),
            )
        )

        vehicles = await saeiv.fetch_vehicles(settings_with_token)

        assert len(vehicles) == 1
        assert vehicles[0]["line_libelle"] == "Lianes 11"
        assert vehicles[0]["lat"] == 44.84
        assert vehicles[0]["lon"] == -0.57

    async def test_line_filter_keeps_only_vehicles_on_a_matching_line(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """Filtering by short name '11' must exclude a vehicle on an unrelated line.

        Two SAEIV lines ('Lianes 11' and 'Directe 11') both match short name
        '11', which forces the client-side filtering branch (the XtraData
        'in a set' filter syntax is undocumented, see fetch_vehicles). A
        third line ('Tram A') must never appear in the result.
        """
        respx_mock.get(LINES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [_feature(LINE_LIANES_11), _feature(LINE_DIRECTE_11), _feature(LINE_TRAM_A)]
                ),
            )
        )
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature({"gid": 501, "rs_sv_ligne_a": 1}, -0.57, 44.84),
                        _feature({"gid": 502, "rs_sv_ligne_a": 3}, -0.58, 44.85),
                        _feature({"gid": 503, "rs_sv_ligne_a": 2}, -0.59, 44.86),
                    ]
                ),
            )
        )

        vehicles = await saeiv.fetch_vehicles(settings_with_token, line_name="11")

        assert {v["gid"] for v in vehicles} == {501, 502}
        assert all(v["rs_sv_ligne_a"] != 2 for v in vehicles)

    async def test_no_matching_line_returns_empty_rather_than_the_unfiltered_set(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """An honest failure: a short name with no matching SAEIV label yields nothing."""
        respx_mock.get(LINES_URL).mock(
            return_value=httpx.Response(200, json=_collection([_feature(LINE_TRAM_A)]))
        )
        vehicles_route = respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(200, json=_collection([]))
        )

        vehicles = await saeiv.fetch_vehicles(settings_with_token, line_name="99")

        assert vehicles == []
        assert vehicles_route.call_count == 0


class TestEnrichVehicles:
    """Joining GTFS-RT VehiclePosition entries with SAEIV delay/PMR data."""

    async def test_adds_delay_and_wheelchair_fields_to_a_matching_vehicle(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """A close, same-line SAEIV vehicle must fill delay_seconds and wheelchair_accessible."""
        respx_mock.get(LINES_URL).mock(
            return_value=httpx.Response(200, json=_collection([_feature(LINE_LIANES_11)]))
        )
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature(
                            {"gid": 501, "rs_sv_ligne_a": 1, "retard": 42, "pmr": True},
                            -0.5701,
                            44.8401,
                        )
                    ]
                ),
            )
        )
        original = VehiclePosition(vehicle_id="v1", line_name="11", lat=44.8400, lon=-0.5700)

        enriched = await saeiv.enrich_vehicles(settings_with_token, [original])

        assert len(enriched) == 1
        assert enriched[0].delay_seconds == 42
        assert enriched[0].wheelchair_accessible is True
        # The input model itself must never be mutated: enrichment copies.
        assert original.delay_seconds is None

    async def test_output_length_matches_input_when_nothing_matches(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """A SAEIV vehicle on a different, unrelated line must not shrink the output."""
        respx_mock.get(LINES_URL).mock(
            return_value=httpx.Response(200, json=_collection([_feature(LINE_TRAM_A)]))
        )
        respx_mock.get(VEHICLES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection([_feature({"gid": 501, "rs_sv_ligne_a": 2}, -0.57, 44.84)]),
            )
        )
        vehicles = [
            VehiclePosition(vehicle_id="v1", line_name="11", lat=44.8400, lon=-0.5700),
            VehiclePosition(vehicle_id="v2", line_name="11", lat=44.9000, lon=-0.6000),
        ]

        enriched = await saeiv.enrich_vehicles(settings_with_token, vehicles)

        assert len(enriched) == 2
        assert [v.vehicle_id for v in enriched] == ["v1", "v2"]
        assert all(v.delay_seconds is None for v in enriched)

    async def test_output_length_matches_input_when_saeiv_returns_no_vehicles(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """An empty SAEIV vehicle layer must still return one entry per input vehicle."""
        respx_mock.get(LINES_URL).mock(
            return_value=httpx.Response(200, json=_collection([_feature(LINE_LIANES_11)]))
        )
        respx_mock.get(VEHICLES_URL).mock(return_value=httpx.Response(200, json=_collection([])))
        vehicles = [VehiclePosition(vehicle_id="v1", line_name="11", lat=44.84, lon=-0.57)]

        enriched = await saeiv.enrich_vehicles(settings_with_token, vehicles)

        assert len(enriched) == 1
        assert enriched[0].delay_seconds is None

    async def test_output_length_matches_input_when_the_saeiv_api_is_unreachable(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """A total SAEIV outage must degrade to a pass-through, never drop a vehicle."""
        respx_mock.get(LINES_URL).mock(side_effect=httpx.ConnectError("boom"))
        respx_mock.get(VEHICLES_URL).mock(side_effect=httpx.ConnectError("boom"))
        vehicles = [
            VehiclePosition(vehicle_id="v1", line_name="11", lat=44.84, lon=-0.57),
            VehiclePosition(vehicle_id="v2", line_name="A", lat=44.85, lon=-0.58),
        ]

        enriched = await saeiv.enrich_vehicles(settings_with_token, vehicles)

        assert len(enriched) == 2
        assert [v.vehicle_id for v in enriched] == ["v1", "v2"]


class TestInvalidKeyDetection:
    """XtraData signals a bad key via the JSON body, not a consistent HTTP status."""

    @pytest.mark.parametrize("status_code", [200, 400, 403])
    async def test_error_body_is_detected_regardless_of_http_status(
        self, respx_mock, settings_with_token: Settings, status_code: int
    ) -> None:
        """Every observed status for an invalid key (200, 400, 403) must be treated as a failure."""
        respx_mock.get(DEVIATIONS_URL).mock(
            return_value=httpx.Response(
                status_code, json={"error": "Clé logicielle invalide"}
            )
        )

        deviations = await saeiv.fetch_deviations(settings_with_token)

        assert deviations == []


class TestGracefulDegradation:
    """A bonus layer must never let its own failures propagate to the caller."""

    async def test_a_failed_lines_fetch_is_not_cached(
        self, respx_mock, settings_with_token: Settings, monkeypatch
    ) -> None:
        """One SV_LIGNE_A failure must not disable line labels for the whole TTL."""
        respx_mock.get(LINES_URL).mock(
            side_effect=[
                httpx.Response(500, json={}),
                httpx.Response(200, json=_collection([_feature(LINE_LIANES_11)])),
            ]
        )
        client = httpx.AsyncClient()
        now = [0.0]
        monkeypatch.setattr("infotbm_mcp.cache.time.monotonic", lambda: now[0])
        try:
            assert await saeiv._lines_layer(settings_with_token, client) == []
            assert await saeiv._lines_layer(settings_with_token, client) == []
            now[0] = 6
            lines = await saeiv._lines_layer(settings_with_token, client)
        finally:
            await client.aclose()

        assert [line["libelle"] for line in lines] == ["Lianes 11"]

    async def test_network_failure_returns_empty_list(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """A connection error must not raise out of fetch_deviations."""
        respx_mock.get(DEVIATIONS_URL).mock(side_effect=httpx.ConnectError("boom"))

        assert await saeiv.fetch_deviations(settings_with_token) == []

    async def test_malformed_json_body_returns_empty_list(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """A 200 response whose body is not valid JSON must not raise."""
        respx_mock.get(DEVIATIONS_URL).mock(
            return_value=httpx.Response(200, content=b"not json at all")
        )

        assert await saeiv.fetch_deviations(settings_with_token) == []

    async def test_neither_failure_mode_propagates_through_enrich_vehicles(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """The same malformed-body degradation must hold for the enrichment entry point."""
        respx_mock.get(LINES_URL).mock(return_value=httpx.Response(200, content=b"not json"))
        respx_mock.get(VEHICLES_URL).mock(return_value=httpx.Response(200, content=b"not json"))
        vehicles = [VehiclePosition(vehicle_id="v1", line_name="11", lat=44.84, lon=-0.57)]

        enriched = await saeiv.enrich_vehicles(settings_with_token, vehicles)

        assert len(enriched) == 1
        assert enriched[0].delay_seconds is None
