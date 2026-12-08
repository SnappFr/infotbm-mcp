"""Tests for the IGN geocoder source and the find_place tool built on it.

Every response is a trimmed copy of what ``data.geopf.fr`` answered live on
2026-12-08. Nothing here reaches the network.
"""

from __future__ import annotations

import logging

import httpx
import pytest
import sqlalchemy as sa
from fastmcp import Client

from infotbm_mcp import server, source_quality
from infotbm_mcp.cache import TTLCache, cache_metrics
from infotbm_mcp.config import GEOCODER_BASE, Settings
from infotbm_mcp.db import schema
from infotbm_mcp.formatting import format_places
from infotbm_mcp.models import Place, Stop
from infotbm_mcp.sources import geocoder, gtfs_static

from .conftest import GAMBETTA1_ID, ISOLATED_ID, PLAT_A_ID, PLAT_C_ID, STATION_ID

SEARCH_URL = f"{GEOCODER_BASE}/search"


def _feature(lon: float, lat: float, **properties) -> dict:
    """Build one GeoJSON feature as the geocoder publishes it."""
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": properties,
    }


# Right next to the fixture's Quinconces station.
ADDRESS = _feature(
    -0.5732, 44.8414, label="12 Rue Sainte-Catherine 33000 Bordeaux", score=0.9875,
    name="12 Rue Sainte-Catherine", city="Bordeaux", type="housenumber", _type="address",
)
# Same wording, wrong end of the country: the upstream search is national.
TOULOUSE = _feature(
    1.446275, 43.59072, label="12 Rue Sainte Catherine 31400 Toulouse", score=0.999,
    name="12 Rue Sainte Catherine", city="Toulouse", type="housenumber", _type="address",
)
# The POI index publishes lists where the address index publishes strings.
MUSEUM = _feature(
    -0.550044, 44.862418, name=["la Cité du Vin"], toponym="la Cité du Vin",
    category=["musée", "zone d'activité ou d'intérêt"], city=["Bordeaux"], score=0.778,
    _type="poi",
)
TRAM_STOP = _feature(
    -0.553236, 44.860733, name=["la Cité du Vin"], toponym="la Cité du Vin",
    category=["station de tramway", "transport"], city=["Bordeaux"], score=0.776, _type="poi",
)


def _answer(*features) -> httpx.Response:
    """Wrap features in a successful GeoJSON collection."""
    return httpx.Response(200, json={"type": "FeatureCollection", "features": list(features)})


@pytest.fixture(autouse=True)
def settings(monkeypatch, mini_gtfs_engine, tmp_path) -> Settings:
    """Wire the server to the miniature feed with cold caches."""
    configured = Settings(
        api_key="test-key", database_url="sqlite+pysqlite:///:memory:", cache_dir=tmp_path
    )

    async def engine():
        """Return the fixture database instead of importing a feed."""
        return mini_gtfs_engine

    monkeypatch.setattr(server, "get_engine", engine)
    monkeypatch.setattr(server, "_runtime", None)
    monkeypatch.setattr(server, "_settings", configured)
    monkeypatch.setattr(source_quality, "_statuses", {})
    monkeypatch.setattr(geocoder, "_cache", TTLCache())
    return configured


async def _find_place(**arguments) -> dict:
    """Call the tool through MCP and return its structured payload."""
    async with Client(server.mcp) as client:
        result = await client.call_tool("find_place", arguments)
    assert result.structured_content["text"] == result.content[0].text
    return result.structured_content


class TestNormalizeQuery:
    """Queries are rewritten to what the upstream accepts."""

    @pytest.mark.parametrize(("raw", "expected"), [
        ("  cité   du vin ", "cité du vin"),
        ("'Cité du Vin'", "Cité du Vin'"),
        ("- 12 rue X", "12 rue X"),
        ("École", "École"),
        ("_!?", ""),
    ])
    def test_whitespace_and_leading_punctuation_are_removed(self, raw, expected) -> None:
        """Leading punctuation is an HTTP 400 upstream; accented letters are not."""
        assert geocoder.normalize_query(raw) == expected


class TestSearch:
    """Parsing, filtering and caching of geocoder answers."""

    async def test_an_address_keeps_its_full_label(self, settings, respx_mock) -> None:
        """Addresses carry a ready-made label, city included."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(ADDRESS))
        assert list(await geocoder.search(settings, "12 rue Sainte-Catherine")) == [
            Place(
                name="12 Rue Sainte-Catherine 33000 Bordeaux", kind="housenumber",
                lat=44.8414, lon=-0.5732, score=0.9875,
            )
        ]

    async def test_a_landmark_is_named_with_its_city(self, settings, respx_mock) -> None:
        """Landmarks have no label, and publish their fields as lists."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(MUSEUM))
        (place,) = await geocoder.search(settings, "cité du vin")
        assert (place.name, place.kind) == ("la Cité du Vin, Bordeaux", "musée")

    async def test_a_landmark_without_a_city_keeps_its_bare_name(
        self, settings, respx_mock
    ) -> None:
        """A commune has no city of its own."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(_feature(
            -0.652861, 44.800664, name=["Pessac"], toponym="Pessac", city=None,
            category=["administratif", "commune"], score=0.899,
        )))
        (place,) = await geocoder.search(settings, "Pessac")
        assert place.name == "Pessac"

    async def test_places_outside_the_area_are_dropped(self, settings, respx_mock) -> None:
        """A better match in Toulouse must not beat the one in Bordeaux."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(TOULOUSE, ADDRESS))
        names = [place.name for place in await geocoder.search(settings, "12 rue")]
        assert names == ["12 Rue Sainte-Catherine 33000 Bordeaux"]

    async def test_results_are_sorted_by_score(self, settings, respx_mock) -> None:
        """The two indexes are merged, so upstream order is not relied upon."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(TRAM_STOP, ADDRESS, MUSEUM))
        scores = [place.score for place in await geocoder.search(settings, "anything")]
        assert scores == [0.9875, 0.778, 0.776]

    @pytest.mark.parametrize("broken", [
        None,
        "text",
        {},
        {"properties": None, "geometry": None},
        {"properties": {"label": "X", "score": 1}, "geometry": {"coordinates": []}},
        {"properties": {"label": "X", "score": 1}, "geometry": {"coordinates": ["a", "b"]}},
        {"properties": {"label": "X"}, "geometry": {"coordinates": [-0.57, 44.84]}},
        {"properties": {"score": 1}, "geometry": {"coordinates": [-0.57, 44.84]}},
    ])
    async def test_a_malformed_feature_does_not_hide_the_others(
        self, settings, respx_mock, broken
    ) -> None:
        """One unusable feature is skipped, not fatal."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(broken, ADDRESS))
        assert len(await geocoder.search(settings, "12 rue")) == 1

    async def test_both_indexes_are_queried_around_bordeaux(self, settings, respx_mock) -> None:
        """Addresses and landmarks come from one request biased on the network."""
        route = respx_mock.get(SEARCH_URL).mock(return_value=_answer())
        await geocoder.search(settings, "cité du vin")
        params = route.calls.last.request.url.params
        assert params["q"] == "cité du vin"
        assert params["index"] == "address,poi"
        assert float(params["lat"]) == pytest.approx(44.84, abs=0.01)
        assert float(params["lon"]) == pytest.approx(-0.57, abs=0.01)

    async def test_repeated_queries_are_cached_whatever_their_case(
        self, settings, respx_mock
    ) -> None:
        """Asking again must not bother the upstream."""
        route = respx_mock.get(SEARCH_URL).mock(return_value=_answer(MUSEUM))
        await geocoder.search(settings, "Cité du Vin")
        await geocoder.search(settings, "cité du vin")
        assert route.call_count == 1

    @pytest.mark.parametrize(("response", "category"), [
        (httpx.Response(500), "http_error"),
        (httpx.Response(429), "http_error"),
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.ConnectError("down"), "transport"),
        (httpx.Response(200, text="<html>"), "invalid_json"),
        (httpx.Response(200, json=[]), "invalid_payload"),
        (httpx.Response(200, json={"features": None}), "invalid_payload"),
    ])
    async def test_failures_raise_and_are_recorded(
        self, settings, respx_mock, response, category
    ) -> None:
        """An outage is never mistaken for an empty answer."""
        respx_mock.get(SEARCH_URL).mock(side_effect=[response])
        with pytest.raises(geocoder.GeocoderError) as raised:
            await geocoder.search(settings, "12 rue")
        assert raised.value.category == category
        assert source_quality.source_status("geocoder").status == "unavailable"

    @pytest.mark.parametrize("response", [_answer(ADDRESS), httpx.Response(500)])
    async def test_the_query_is_never_logged_nor_kept_in_errors(
        self, settings, respx_mock, caplog, response
    ) -> None:
        """A query can be somebody's home address."""
        respx_mock.get(SEARCH_URL).mock(return_value=response)
        # Only this package: httpx has its own level, pinned by setup_logging().
        with caplog.at_level(logging.DEBUG, logger="infotbm_mcp"):
            try:
                await geocoder.search(settings, "secretstreet")
            except geocoder.GeocoderError as exc:
                assert "secretstreet" not in str(exc)
                # A chained httpx error would print the URL in a traceback.
                assert exc.__suppress_context__
        ours = [r.getMessage() for r in caplog.records if r.name.startswith("infotbm_mcp")]
        assert not any("secretstreet" in message for message in ours)
        assert not any("secretstreet" in name for name in cache_metrics())
        assert list(source_quality._statuses) == ["geocoder"]


class TestServedStationsNear:
    """Only places where a passenger can board are offered."""

    def test_platforms_are_folded_into_their_station(self, mini_gtfs_engine) -> None:
        """Three platforms and their station are one answer, with every line."""
        stops = gtfs_static.served_stations_near(mini_gtfs_engine, 44.8412, -0.5732, 100, 5)
        assert [(stop.id, stop.lines) for stop in stops] == [(STATION_ID, ["B"])]
        assert stops[0].is_station

    def test_the_station_is_found_through_a_platform_alone(self, mini_gtfs_engine) -> None:
        """The distance is the closest platform's, even with the station out of range."""
        stops = gtfs_static.served_stations_near(mini_gtfs_engine, 44.8413, -0.5731, 5, 5)
        assert [stop.id for stop in stops] == [STATION_ID]
        assert stops[0].distance_m == pytest.approx(0, abs=1)

    def test_unserved_stops_are_dropped(self, mini_gtfs_engine) -> None:
        """The isolated homonym has no service: nobody can board there."""
        assert gtfs_static.served_stations_near(mini_gtfs_engine, 44.85, -0.60, 100, 5) == []

    def test_results_are_sorted_by_distance_and_limited(self, mini_gtfs_engine) -> None:
        """Nearest first, and no more than asked."""
        stops = gtfs_static.served_stations_near(mini_gtfs_engine, 44.8412, -0.5732, 5000, 2)
        assert [stop.id for stop in stops] == [STATION_ID, GAMBETTA1_ID]

    def test_nothing_in_range_is_an_empty_list(self, mini_gtfs_engine) -> None:
        """Far from everything, there is nothing to list."""
        assert gtfs_static.served_stations_near(mini_gtfs_engine, 45.5, -0.5, 500, 5) == []

    def test_every_served_place_in_range_is_listed(self, mini_gtfs_engine) -> None:
        """Nothing is lost between the raw rows and the stations, and nothing doubles."""
        stops = gtfs_static.served_stations_near(mini_gtfs_engine, 44.8412, -0.5732, 5000, 10)
        assert len(stops) == len({stop.id for stop in stops}) >= 4

    def test_a_crowd_of_unserved_stops_does_not_hide_a_served_one(self, mini_gtfs_engine) -> None:
        """Unserved stops are dropped before the limit applies, however many there are."""
        technical = [
            {
                "stop_id": f"TECH{number}", "stop_code": None, "stop_name": "Dépôt",
                "name_normalized": "depot", "stop_lat": 44.8412, "stop_lon": -0.5732,
                "location_type": 0, "parent_station": None,
            }
            for number in range(100)
        ]
        with mini_gtfs_engine.begin() as conn:
            conn.execute(sa.insert(schema.stops), technical)
        stops = gtfs_static.served_stations_near(mini_gtfs_engine, 44.8412, -0.5732, 5000, 2)
        assert [stop.id for stop in stops] == [STATION_ID, GAMBETTA1_ID]


class TestFindPlaceTool:
    """The tool, called through a real MCP client."""

    async def test_an_address_comes_with_its_stops(self, respx_mock) -> None:
        """The nominal case: one place, and a stop id plan_trip accepts."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(ADDRESS))
        answer = await _find_place(query="12 rue Sainte-Catherine", radius_m=200)
        assert answer["status"] == "ok"
        assert answer["sources"][0]["source"] == "geocoder"
        (place,) = answer["data"]
        assert [stop["id"] for stop in place["stops"]] == [STATION_ID]
        assert "12 Rue Sainte-Catherine 33000 Bordeaux [housenumber]" in answer["text"]
        assert "44.841400, -0.573200 - match 99%" in answer["text"]
        assert f"Quinconces (id {STATION_ID}) [station]" in answer["text"]
        assert "lines B" in answer["text"]
        assert "Ask which one" not in answer["text"]
        for hidden in (PLAT_A_ID, PLAT_C_ID, ISOLATED_ID):
            assert f"id {hidden}" not in answer["text"]

    async def test_several_candidates_are_all_shown(self, respx_mock) -> None:
        """Homonyms are offered as a choice rather than picked silently."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(MUSEUM, TRAM_STOP))
        answer = await _find_place(query="cité du vin")
        assert "[musée]" in answer["text"] and "[station de tramway]" in answer["text"]
        assert "Ask which one is meant" in answer["text"]

    @pytest.mark.parametrize(("second", "warned"), [("La cité du Vin", True), ("Achard", False)])
    def test_homonymous_stops_point_to_the_name(self, second, warned) -> None:
        """The closest 'La Cité du Vin' is a pier: its id alone finds no tram."""
        stops = [Stop(id="BCITVIN", name="La Cité du Vin"), Stop(id="TFLO12B", name=second)]
        place = Place(name="X", lat=44.8, lon=-0.5, score=1, stops=stops)
        assert ("give plan_trip the name" in format_places([place], "x", 800)) is warned

    async def test_the_limit_caps_the_places_listed(self, respx_mock) -> None:
        """Only the best matches survive a small limit."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(MUSEUM, TRAM_STOP, ADDRESS))
        assert len((await _find_place(query="anything", limit=1))["data"]) == 1

    async def test_a_place_without_any_stop_says_so(self, respx_mock) -> None:
        """Being out of reach is an answer, not an omission."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(MUSEUM))
        answer = await _find_place(query="cité du vin", radius_m=300)
        assert "No served stop within 300 m." in answer["text"]

    async def test_an_unknown_place_is_empty(self, respx_mock) -> None:
        """Only matches elsewhere in France: nothing to offer."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(TOULOUSE))
        answer = await _find_place(query="12 rue Sainte-Catherine")
        assert answer["status"] == "empty"
        assert "No place found around Bordeaux" in answer["text"]

    async def test_an_outage_is_reported_as_such(self, respx_mock) -> None:
        """The geocoder being down must not read as 'no such place'."""
        respx_mock.get(SEARCH_URL).mock(return_value=httpx.Response(503))
        answer = await _find_place(query="cité du vin")
        assert answer["status"] == "unavailable"
        assert "Address lookup is unavailable" in answer["text"]
        assert "No place found" not in answer["text"]

    async def test_punctuation_alone_never_reaches_the_upstream(self, respx_mock) -> None:
        """Long enough for the schema, but empty once cleaned up."""
        answer = await _find_place(query="?!...")
        assert "at least 3" in answer["text"]
        assert not respx_mock.calls

    async def test_cached_places_do_not_keep_stops_from_another_radius(self, respx_mock) -> None:
        """Places are cached without stops, so each call computes its own."""
        respx_mock.get(SEARCH_URL).mock(return_value=_answer(ADDRESS))
        wide = await _find_place(query="12 rue Sainte-Catherine", radius_m=5000)
        narrow = await _find_place(query="12 rue Sainte-Catherine", radius_m=100)
        assert len(wide["data"][0]["stops"]) > len(narrow["data"][0]["stops"]) == 1

    async def test_an_unknown_stop_points_to_find_place(self) -> None:
        """plan_trip given a landmark must lead to the right tool."""
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "plan_trip", {"origin": "Nowhere At All", "destination": STATION_ID}
            )
        assert "find_place" in result.content[0].text
