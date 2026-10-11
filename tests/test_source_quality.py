"""Source observations distinguish stale, unavailable and empty payloads."""

from datetime import UTC, datetime, timedelta

import httpx

from infotbm_mcp import source_quality
from infotbm_mcp.cache import TTLCache
from infotbm_mcp.config import SAEIV_BASE, Settings
from infotbm_mcp.models import VehiclePosition
from infotbm_mcp.source_quality import QualityList, SourceQuality, parse_observation
from infotbm_mcp.sources import saeiv


def test_staleness_uses_observation_time_and_preserves_retrieval() -> None:
    """A fresh HTTP response can still contain old upstream observations."""
    now = datetime.now(UTC)
    quality = SourceQuality("test", "ok", now - timedelta(seconds=121), now)
    current = quality.current(now)
    assert current.status == "stale"
    assert current.retrieved_at == now
    assert current.age_seconds == 121
    assert current.as_dict()["retrieved_at"] == now.isoformat()


def test_unavailable_and_empty_remain_distinct_with_legacy_list_behavior() -> None:
    """Both results have no rows while their explicit states remain different."""
    empty = QualityList([], quality=SourceQuality("test", "empty"))
    outage = QualityList([], quality=SourceQuality("test", "unavailable"))
    assert empty == outage == []
    assert empty.quality.status == "empty"
    assert outage.quality.status == "unavailable"


def test_unknown_observation_is_not_invented_from_retrieval_time() -> None:
    """Unknown upstream timestamps stay absent even after successful retrieval."""
    quality = SourceQuality("test", "ok", retrieved_at=datetime.now(UTC)).current()
    assert quality.observed_at is None
    assert quality.age_seconds is None
    assert parse_observation("malformed") is None
    assert parse_observation("2026-10-11T00:00:00Z").tzinfo is not None


async def test_cached_saeiv_quality_is_not_contaminated_by_a_failed_other_filter(
    monkeypatch, respx_mock
) -> None:
    """A healthy whole-network cache keeps its state after a filtered request fails."""
    monkeypatch.setattr(saeiv, "_cache", TTLCache())
    monkeypatch.setattr(source_quality, "_statuses", {})
    settings = Settings(api_key="synthetic-key", saeiv_token="synthetic-token")
    respx_mock.get(f"{SAEIV_BASE}/SV_LIGNE_A").mock(return_value=httpx.Response(200, json={
        "features": [{"properties": {"gid": 1, "libelle": "Lianes 11"}}],
    }))
    route = respx_mock.get(f"{SAEIV_BASE}/SV_VEHIC_P").mock(side_effect=[
        httpx.Response(200, json={"features": [{"properties": {"gid": 1, "rs_sv_ligne_a": 1}}]}),
        httpx.Response(403),
    ])
    first = await saeiv.fetch_vehicles(settings)
    failed = await saeiv.fetch_vehicles(settings, line_name="11")
    assert failed.quality.status == "unavailable"
    cached = await saeiv.fetch_vehicles(settings)
    assert cached.quality.status == "ok"
    assert cached.quality.retrieved_at == first.quality.retrieved_at
    assert source_quality.source_status("xtradata:SV_VEHIC_P").status == "ok"
    assert route.call_count == 2


async def test_saeiv_enrichment_preserves_gtfs_quality_and_attaches_its_own_snapshot(
    monkeypatch
) -> None:
    """Optional enrichment carries separate quality while preserving the primary source."""
    primary = SourceQuality("gtfsrt:vehicles", "ok", retrieved_at=datetime.now(UTC))
    enrichment = SourceQuality("xtradata:SV_VEHIC_P", "unavailable", retrieved_at=datetime.now(UTC))
    vehicles = QualityList([
        VehiclePosition(vehicle_id="V", line_name="11", lat=44.84, lon=-0.57)
    ], quality=primary)

    async def failed(settings, line_name=None):
        """Return a captured failure whose registry state may differ later."""
        return QualityList([], quality=enrichment)

    monkeypatch.setattr(saeiv, "fetch_vehicles", failed)
    result = await saeiv.enrich_vehicles(Settings(saeiv_token="synthetic-token"), vehicles)
    assert result is vehicles
    assert result.quality.retrieved_at == primary.retrieved_at
    assert result.enrichment_quality == enrichment


async def test_successful_saeiv_enrichment_preserves_primary_metadata(monkeypatch) -> None:
    """Returning copied enriched models cannot discard the GTFS source snapshot."""
    primary = SourceQuality("gtfsrt:vehicles", "ok", retrieved_at=datetime.now(UTC))
    enrichment = SourceQuality("xtradata:SV_VEHIC_P", "ok", retrieved_at=datetime.now(UTC))
    vehicle = VehiclePosition(vehicle_id="V", line_name="11", lat=44.84, lon=-0.57)
    vehicles = QualityList([vehicle], quality=primary)

    async def successful(settings, line_name=None):
        """Provide one near SAEIV match with fresh source metadata."""
        return QualityList([
            {"gid": 1, "line_libelle": "Lianes 11", "lat": 44.84, "lon": -0.57,
             "retard": 90, "pmr": True}
        ], quality=enrichment)

    monkeypatch.setattr(saeiv, "fetch_vehicles", successful)
    result = await saeiv.enrich_vehicles(Settings(saeiv_token="synthetic-token"), vehicles)
    assert isinstance(result, QualityList)
    assert result.quality == primary
    assert result.enrichment_quality == enrichment
    assert result[0].delay_seconds == 90
    assert vehicle.delay_seconds is None
