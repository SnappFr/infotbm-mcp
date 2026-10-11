"""Tests for the SIRI-Lite real-time departures client.

Everything here runs offline: respx intercepts httpx and serves the recorded
fixtures in ``tests/fixtures/``, so the parsing logic is exercised against a
real (if slightly redacted) Mecatran response rather than a hand-rolled one.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest

from infotbm_mcp.cache import TTLCache
from infotbm_mcp.config import MECATRAN_BASE, Settings
from infotbm_mcp.source_quality import source_status
from infotbm_mcp.sources import siri

FIXTURES = Path(__file__).parent / "fixtures"
STOP_MONITORING_URL = f"{MECATRAN_BASE}/siri/2.0/bordeaux/stop-monitoring.json"
LINES_DISCOVERY_URL = f"{MECATRAN_BASE}/siri/2.0/bordeaux/lines-discovery.json"
CHECK_STATUS_URL = f"{MECATRAN_BASE}/siri/2.0/bordeaux/check-status.json"


@pytest.mark.parametrize("failure", ["http", "timeout"])
async def test_errors_and_http_logs_never_disclose_credentials(
    respx_mock, settings, caplog, failure
) -> None:
    """Status and transport errors expose safe typed fields and redacted logs."""
    caplog.set_level(logging.DEBUG)
    route = respx_mock.get(CHECK_STATUS_URL)
    if failure == "http":
        route.mock(return_value=httpx.Response(403))
    else:
        route.mock(side_effect=httpx.ReadTimeout(f"AccountKey={settings.api_key}"))
    ok, detail = await siri.check_status(settings)
    assert not ok
    assert settings.api_key not in detail
    assert settings.api_key not in caplog.text
    assert source_status("siri:check-status").status == "unavailable"


async def test_check_status_requests_are_cached_and_concurrent_misses_coalesce(
    respx_mock, settings
) -> None:
    """Concurrent status calls share one request during the 20-second TTL."""
    route = respx_mock.get(CHECK_STATUS_URL).mock(
        return_value=httpx.Response(200, json=_load("siri_check_status.json"))
    )
    results = await asyncio.gather(*(siri.check_status(settings) for _ in range(10)))
    assert results == [(True, None)] * 10
    assert route.call_count == 1


async def test_platform_status_false_is_unavailable_instead_of_an_empty_board(
    respx_mock, settings
) -> None:
    """A failed SIRI platform delivery cannot mean that no departures exist."""
    respx_mock.get(STOP_MONITORING_URL).mock(return_value=httpx.Response(200, json={
        "Siri": {"ServiceDelivery": {"StopMonitoringDelivery": [
            {"Status": False, "ErrorCondition": {"OtherError": settings.api_key}}
        ]}}
    }))
    with pytest.raises(siri.SiriError) as caught:
        await siri.next_departures(settings, "platform")
    assert caught.value.category == "upstream_status"
    assert settings.api_key not in str(caught.value)
    assert source_status("siri:stop-monitoring:platform").status == "unavailable"


def _load(name: str) -> dict:
    """Load a recorded SIRI-Lite fixture as a dict."""
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def settings() -> Settings:
    """Runtime configuration good enough for a client test: no real key needed."""
    return Settings(api_key="test-key", database_url="sqlite+pysqlite:///:memory:")


@pytest.fixture(autouse=True)
def _reset_module_cache() -> None:
    """Give every test a cold cache: the module-level cache otherwise leaks state."""
    siri._cache = TTLCache()


def _mock_stop_monitoring(respx_mock):
    """Serve the recorded stop-monitoring and lines-discovery fixtures."""
    stop_monitoring = respx_mock.get(STOP_MONITORING_URL).mock(
        return_value=httpx.Response(200, json=_load("siri_stop_monitoring_9196.json"))
    )
    respx_mock.get(LINES_DISCOVERY_URL).mock(
        return_value=httpx.Response(200, json=_load("siri_lines_discovery.json"))
    )
    return stop_monitoring


class TestNextDepartures:
    """Parsing a real stop-monitoring payload into Departure models."""

    async def test_builds_the_expected_monitoring_ref(self, respx_mock, settings) -> None:
        """A plain GTFS stop_id is wrapped into SIRI's MonitoringRef format."""
        stop_monitoring = _mock_stop_monitoring(respx_mock)

        await siri.next_departures(settings, "9196")

        sent = stop_monitoring.calls.last.request.url.params
        assert sent["MonitoringRef"] == "bordeaux:StopPoint:BP:9196:LOC"

    async def test_decodes_line_ref_and_resolves_the_short_line_code(
        self, respx_mock, settings
    ) -> None:
        """'bordeaux:Line:05:LOC' becomes line_id '05' and line_name '5' via lines-discovery."""
        _mock_stop_monitoring(respx_mock)

        departures = await siri.next_departures(settings, "9196")

        by_route_id = {d.line_id: d for d in departures}
        assert by_route_id["05"].line_name == "5"
        assert by_route_id["16"].line_name == "16"

    async def test_computes_delay_from_the_two_timestamps(self, respx_mock, settings) -> None:
        """Delay is derived from expected minus scheduled, never trusted from a field."""
        _mock_stop_monitoring(respx_mock)

        departures = await siri.next_departures(settings, "9196")

        line_16 = next(d for d in departures if d.line_id == "16")
        # Aimed 23:19:30Z, expected 23:19:37Z.
        assert line_16.delay_seconds == 7

    async def test_tolerates_a_visit_with_no_expected_time(self, respx_mock, settings) -> None:
        """A visit missing ExpectedDepartureTime/ExpectedArrivalTime must not raise."""
        _mock_stop_monitoring(respx_mock)

        departures = await siri.next_departures(settings, "9196")

        line_501 = next(d for d in departures if d.line_id == "501")
        assert line_501.expected is None
        assert line_501.delay_seconds is None
        assert line_501.scheduled is not None

    async def test_filters_by_line_case_insensitively(self, respx_mock, settings) -> None:
        """Requesting line '5' must not also return line '16' or line 'N3'."""
        _mock_stop_monitoring(respx_mock)

        departures = await siri.next_departures(settings, "9196", line="5")

        assert len(departures) == 1
        assert departures[0].line_id == "05"

    async def test_http_error_raises_siri_error_not_httpx(self, respx_mock, settings) -> None:
        """A failing upstream call must surface as SiriError, never a raw httpx exception."""
        respx_mock.get(STOP_MONITORING_URL).mock(return_value=httpx.Response(500))

        with pytest.raises(siri.SiriError):
            await siri.next_departures(settings, "9196")

    async def test_malformed_response_shape_raises_siri_error(self, respx_mock, settings) -> None:
        """A 200 response with none of the expected SIRI structure is still an error."""
        respx_mock.get(STOP_MONITORING_URL).mock(return_value=httpx.Response(200, json={}))

        with pytest.raises(siri.SiriError):
            await siri.next_departures(settings, "9196")


class TestCheckStatus:
    """The feed_status tool relies on this to report SIRI health."""

    async def test_reports_healthy_when_upstream_says_status_true(
        self, respx_mock, settings
    ) -> None:
        """The recorded fixture reports Status: true, so this must return (True, None)."""
        respx_mock.get(CHECK_STATUS_URL).mock(
            return_value=httpx.Response(200, json=_load("siri_check_status.json"))
        )

        ok, detail = await siri.check_status(settings)

        assert ok is True
        assert detail is None

    async def test_reports_unhealthy_when_status_is_false(self, respx_mock, settings) -> None:
        """An explicit Status: false must be surfaced, not treated as success."""
        respx_mock.get(CHECK_STATUS_URL).mock(
            return_value=httpx.Response(
                200, json={"Siri": {"CheckStatusDelivery": {"Status": False}}}
            )
        )

        ok, detail = await siri.check_status(settings)

        assert ok is False
        assert detail is not None

    async def test_http_failure_is_reported_not_raised(self, respx_mock, settings) -> None:
        """check_status must degrade to (False, reason) instead of propagating SiriError."""
        respx_mock.get(CHECK_STATUS_URL).mock(side_effect=httpx.ConnectError("boom"))

        ok, detail = await siri.check_status(settings)

        assert ok is False
        assert detail is not None
