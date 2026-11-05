"""Tests for the bm_opendata (VCub bikes / P+R) open-data source.

Like ``test_saeiv.py``, no recorded fixture exists for this API, so every
response here is a small, realistic GeoJSON FeatureCollection built from the
fields verified live against the XtraData layers (see ``bm_opendata.py``'s
module docstring). Nothing
ever reaches the real ``data.bordeaux-metropole.fr`` host and no token, real
or fake, is required for the no-token paths.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from infotbm_mcp.cache import TTLCache
from infotbm_mcp.config import SAEIV_BASE, Settings
from infotbm_mcp.source_quality import QualityList
from infotbm_mcp.sources import bm_opendata

BIKES_URL = f"{SAEIV_BASE}/{bm_opendata._BIKES_LAYER}"
PARKINGS_URL = f"{SAEIV_BASE}/{bm_opendata._PARKINGS_LAYER}"

# Two real-shaped VCub stations (Meriadeck, Saint-Bruno), and a park-and-ride
# plus an ordinary paid car park (Meunier), matching the fields observed on
# opendata.bordeaux-metropole.fr's public mirror of ci_vcub_p/st_park_p.
MERIADECK = {
    "gid": 1,
    "nom": "Meriadeck",
    "nbvelos": 3,
    "nbclassiq": "3",
    "nbelec": 0,
    "nbplaces": 39,
    "etat": "CONNECTEE",
}
SAINT_BRUNO = {
    "gid": 2,
    "nom": "Saint-Bruno - Hotel de Region",
    "nbvelos": 15,
    "nbclassiq": "10",
    "nbelec": 5,
    "nbplaces": 0,
    "etat": "CONNECTEE",
}
PARC_RELAIS_CANTINOLLE = {
    "gid": 623,
    "nom": "Parc Relais Cantinolle",
    "ta_type": "PAYANT_TARIF_PARC_RELAIS",
    "np_total": 620,
    "np_pr": 620,
    "libres": 601,
    "etat": "LIBRE",
}
MEUNIER_PAID_PARKING = {
    "gid": 247,
    "nom": "Meunier - Saint Jean",
    "ta_type": "PAYANT_TARIF_HORAIRE",
    "np_total": 330,
    "np_pr": 0,
    "libres": 0,
    "etat": "COMPLET",
}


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
    """Give every test a cold cache: the cached layers otherwise leak state."""
    bm_opendata._cache = TTLCache()


@pytest.fixture
def settings_no_token() -> Settings:
    """Runtime configuration with the open-data layers disabled."""
    return Settings(api_key="test-key", saeiv_token=None, database_url="sqlite+pysqlite:///:memory:")


@pytest.fixture
def settings_with_token() -> Settings:
    """Runtime configuration with a (fake) open-data token configured."""
    return Settings(
        api_key="test-key", saeiv_token="fake-token", database_url="sqlite+pysqlite:///:memory:"
    )


class TestDisabledWithoutToken:
    """The nominal case for most users: no BM_API_TOKEN configured at all."""

    def test_is_enabled_is_false(self, settings_no_token: Settings) -> None:
        """is_enabled must reflect the absence of a token exactly."""
        assert bm_opendata.is_enabled(settings_no_token) is False

    async def test_bike_stations_returns_empty_without_any_network_call(
        self, respx_mock, settings_no_token: Settings
    ) -> None:
        """No token must short-circuit before any HTTP request is attempted."""
        assert await bm_opendata.bike_stations(settings_no_token) == []

    async def test_park_and_ride_returns_empty_without_any_network_call(
        self, respx_mock, settings_no_token: Settings
    ) -> None:
        """Same short-circuit for park-and-ride."""
        assert await bm_opendata.park_and_ride(settings_no_token) == []


class TestBikeStations:
    """Fetching and parsing VCub bike stations once a token is configured."""

    async def test_parses_every_station_including_the_classic_electric_split(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """Both stations come back, with the classic/electric split preserved."""
        respx_mock.get(BIKES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature(MERIADECK, -0.58437, 44.83803),
                        _feature(SAINT_BRUNO, -0.59028, 44.83784),
                    ]
                ),
            )
        )

        stations = await bm_opendata.bike_stations(settings_with_token)

        assert len(stations) == 2
        meriadeck = next(s for s in stations if s.name == "Meriadeck")
        assert meriadeck.bikes_available == 3
        assert meriadeck.classic_bikes_available == 3
        assert meriadeck.electric_bikes_available == 0
        assert meriadeck.docks_available == 39
        assert meriadeck.status == "CONNECTEE"
        assert meriadeck.lat == pytest.approx(44.83803)
        assert meriadeck.lon == pytest.approx(-0.58437)

    async def test_stations_without_a_position_are_dropped(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """A station this source cannot place on a map is not a usable answer."""
        respx_mock.get(BIKES_URL).mock(
            return_value=httpx.Response(200, json=_collection([_feature(MERIADECK)]))
        )

        assert await bm_opendata.bike_stations(settings_with_token) == []

    async def test_distance_filter_and_sort(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """A radius keeps only the nearby station, and results sort nearest first."""
        respx_mock.get(BIKES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature(MERIADECK, -0.58437, 44.83803),
                        _feature(SAINT_BRUNO, -0.59028, 44.83784),
                    ]
                ),
            )
        )

        # A point right on top of Saint-Bruno: Meriadeck is roughly 500 m away.
        nearby = await bm_opendata.bike_stations(
            settings_with_token, latitude=44.83784, longitude=-0.59028, radius_m=100
        )

        assert [s.name for s in nearby] == ["Saint-Bruno - Hotel de Region"]
        assert nearby[0].distance_m == pytest.approx(0.0, abs=1.0)

    async def test_without_a_position_results_are_alphabetical(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """No reference point means no distance to sort by: fall back to name order."""
        respx_mock.get(BIKES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature(SAINT_BRUNO, -0.59028, 44.83784),
                        _feature(MERIADECK, -0.58437, 44.83803),
                    ]
                ),
            )
        )

        stations = await bm_opendata.bike_stations(settings_with_token)

        assert [s.name for s in stations] == ["Meriadeck", "Saint-Bruno - Hotel de Region"]
        assert all(s.distance_m is None for s in stations)

    async def test_limit_caps_the_result(self, respx_mock, settings_with_token: Settings) -> None:
        """The limit is honoured after sorting."""
        respx_mock.get(BIKES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature(MERIADECK, -0.58437, 44.83803),
                        _feature(SAINT_BRUNO, -0.59028, 44.83784),
                    ]
                ),
            )
        )

        stations = await bm_opendata.bike_stations(settings_with_token, limit=1)

        assert len(stations) == 1


class TestParkAndRide:
    """Fetching and parsing car parks, filtered to P+R by default."""

    async def test_only_park_and_ride_lots_are_returned_by_default(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """The layer mixes ordinary paid parking with P+R; only P+R comes back."""
        respx_mock.get(PARKINGS_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature(PARC_RELAIS_CANTINOLLE, -0.669668, 44.8918038),
                        _feature(MEUNIER_PAID_PARKING, -0.5633484, 44.8291288),
                    ]
                ),
            )
        )

        parkings = await bm_opendata.park_and_ride(settings_with_token)

        assert [p.name for p in parkings] == ["Parc Relais Cantinolle"]
        assert parkings[0].is_park_and_ride is True
        assert parkings[0].capacity == 620
        assert parkings[0].free_spaces == 601
        assert parkings[0].status == "LIBRE"

    async def test_park_and_ride_only_false_includes_ordinary_paid_parking(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """Passing park_and_ride_only=False surfaces the ordinary paid car park too."""
        respx_mock.get(PARKINGS_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature(PARC_RELAIS_CANTINOLLE, -0.669668, 44.8918038),
                        _feature(MEUNIER_PAID_PARKING, -0.5633484, 44.8291288),
                    ]
                ),
            )
        )

        parkings = await bm_opendata.park_and_ride(settings_with_token, park_and_ride_only=False)

        assert {p.name for p in parkings} == {"Parc Relais Cantinolle", "Meunier - Saint Jean"}
        meunier = next(p for p in parkings if p.name == "Meunier - Saint Jean")
        assert meunier.is_park_and_ride is False

    async def test_distance_filter_and_sort(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """Distance filtering and nearest-first sorting apply here too."""
        far_pr = {**PARC_RELAIS_CANTINOLLE, "gid": 999, "nom": "Far P+R"}
        respx_mock.get(PARKINGS_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature(PARC_RELAIS_CANTINOLLE, -0.669668, 44.8918038),
                        _feature(far_pr, -0.90, 45.10),
                    ]
                ),
            )
        )

        nearby = await bm_opendata.park_and_ride(
            settings_with_token, latitude=44.8918038, longitude=-0.669668, radius_m=1000
        )

        assert [p.name for p in nearby] == ["Parc Relais Cantinolle"]


class TestGracefulDegradation:
    """A bonus layer must never let its own failures propagate to the caller."""

    async def test_outage_and_valid_empty_have_different_quality(
        self, respx_mock, settings_with_token, caplog
    ) -> None:
        """Empty station data cannot silently masquerade as a source outage."""
        route = respx_mock.get(BIKES_URL).mock(
            return_value=httpx.Response(200, json=_collection([]))
        )
        empty = await bm_opendata.bike_stations(settings_with_token)
        assert isinstance(empty, QualityList)
        assert empty.quality.status == "empty"
        bm_opendata._cache = TTLCache()
        route.mock(
            return_value=httpx.Response(403, json={"error": settings_with_token.saeiv_token})
        )
        outage = await bm_opendata.bike_stations(settings_with_token)
        assert outage == []
        assert outage.quality.status == "unavailable"
        assert settings_with_token.saeiv_token not in caplog.text
        assert settings_with_token.saeiv_token not in outage.quality.detail
        await bm_opendata.bike_stations(settings_with_token)
        assert route.call_count == 2
        again = await bm_opendata.bike_stations(settings_with_token)
        assert again.quality.retrieved_at == outage.quality.retrieved_at

    async def test_network_failure_returns_empty_list(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """A connection error must not raise out of bike_stations."""
        respx_mock.get(BIKES_URL).mock(side_effect=httpx.ConnectError("boom"))

        assert await bm_opendata.bike_stations(settings_with_token) == []

    async def test_invalid_key_error_body_returns_empty_list(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """An XtraData error body (bad key) must degrade to an empty list."""
        respx_mock.get(PARKINGS_URL).mock(
            return_value=httpx.Response(403, json={"error": "Cle logicielle invalide"})
        )

        assert await bm_opendata.park_and_ride(settings_with_token) == []

    async def test_malformed_json_body_returns_empty_list(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """A 200 response whose body is not valid JSON must not raise."""
        respx_mock.get(BIKES_URL).mock(return_value=httpx.Response(200, content=b"not json"))

        assert await bm_opendata.bike_stations(settings_with_token) == []

    async def test_result_is_cached_for_the_ttl(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """A second call within the TTL must not trigger a second HTTP request."""
        route = respx_mock.get(BIKES_URL).mock(
            return_value=httpx.Response(200, json=_collection([_feature(MERIADECK, -0.58, 44.84)]))
        )

        await bm_opendata.bike_stations(settings_with_token)
        await bm_opendata.bike_stations(settings_with_token)

        assert route.call_count == 1


def _iso(delta_seconds: int) -> str:
    """Return an ISO 8601 timestamp (UTC) ``delta_seconds`` before now."""
    return (datetime.now(UTC) - timedelta(seconds=delta_seconds)).isoformat(timespec="seconds")


class TestObservationTime:
    """The bike layer reports its feed refresh time; the park layer must not."""

    async def test_bike_observed_at_is_newest_mdate(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """observed_at equals the newest mdate among the features."""
        older, newer = _iso(60), _iso(20)
        respx_mock.get(BIKES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature({**MERIADECK, "mdate": older}, -0.58, 44.84),
                        _feature({**SAINT_BRUNO, "mdate": newer}, -0.59, 44.83),
                    ]
                ),
            )
        )

        result = await bm_opendata.bike_stations(settings_with_token)

        assert result.quality.observed_at == datetime.fromisoformat(newer)
        assert result.quality.status == "ok"

    async def test_old_mdate_makes_bike_quality_stale(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """An mdate older than 300 s marks the result stale."""
        respx_mock.get(BIKES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection([_feature({**MERIADECK, "mdate": _iso(900)}, -0.58, 44.84)]),
            )
        )

        result = await bm_opendata.bike_stations(settings_with_token)

        assert result.quality.status == "stale"

    async def test_missing_or_unparseable_mdate_leaves_observed_at_none(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """No usable mdate means observed_at None and status ok, without crashing."""
        respx_mock.get(BIKES_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [
                        _feature(MERIADECK, -0.58, 44.84),
                        _feature({**SAINT_BRUNO, "mdate": "not-a-date"}, -0.59, 44.83),
                    ]
                ),
            )
        )

        result = await bm_opendata.bike_stations(settings_with_token)

        assert result.quality.observed_at is None
        assert result.quality.status == "ok"

    async def test_park_and_ride_ignores_mdate(
        self, respx_mock, settings_with_token: Settings
    ) -> None:
        """ST_PARK_P mdate is a record edit date, so observed_at stays None."""
        respx_mock.get(PARKINGS_URL).mock(
            return_value=httpx.Response(
                200,
                json=_collection(
                    [_feature({**PARC_RELAIS_CANTINOLLE, "mdate": _iso(10)}, -0.5, 44.8)]
                ),
            )
        )

        result = await bm_opendata.park_and_ride(settings_with_token)

        assert result.quality.observed_at is None
