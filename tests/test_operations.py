"""Operational HTTP probes and bounded traffic use local state only."""

import httpx
from starlette.requests import Request

from infotbm_mcp import server
from infotbm_mcp.config import Settings, load_settings
from infotbm_mcp.http import RateLimitMiddleware


async def request(app, path, *, client=("127.0.0.1", 1234), headers=None):
    """Send an HTTP request without opening a socket."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=client), base_url="http://test"
    ) as session:
        return await session.get(path, headers=headers)


async def test_readiness_never_initializes_a_cold_cache(monkeypatch):
    """A cold probe reports unavailable without calling the loader."""
    monkeypatch.setattr(server, "_engine", None)
    app = server.mcp.http_app(middleware=server._http_middleware(Settings(http_token="test-only")))
    response = await request(app, "/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "initializing"


async def test_readiness_checks_local_coverage_without_refresh(monkeypatch, mini_gtfs_engine):
    """Populated data is ready, while expired coverage is unavailable."""
    monkeypatch.setattr(server, "_engine", mini_gtfs_engine)
    monkeypatch.setattr(server, "_runtime", None)
    info = {
        "imported_at": "published",
        "stop_count": 10,
        "route_count": 4,
        "feed_end_date": "29991231",
    }
    monkeypatch.setattr(server.gtfs_static, "feed_info", lambda engine: info)
    app = server.mcp.http_app()
    assert (await request(app, "/ready")).status_code == 200
    info["feed_end_date"] = "20000101"
    assert (await request(app, "/ready")).status_code == 503


async def test_metrics_requires_the_configured_bearer_and_has_no_upstream_urls():
    """Operational counters are protected and expose no database connection URL."""
    app = server.mcp.http_app(middleware=server._http_middleware(Settings(http_token="test-only")))
    assert (await request(app, "/metrics")).status_code == 401
    response = await request(app, "/metrics", headers={"Authorization": "Bearer test-only"})
    assert response.status_code == 200
    assert set(response.json()) == {"tools", "cache", "runtime"}
    assert "database_url" not in response.text


async def test_rate_limit_keeps_health_available():
    """A caller reaching its budget receives 429 while probes remain public."""
    app = server.mcp.http_app(middleware=server._http_middleware(Settings(http_rate_limit=2)))
    assert (await request(app, "/metrics")).status_code == 200
    assert (await request(app, "/metrics")).status_code == 200
    response = await request(app, "/metrics")
    assert response.status_code == 429 and int(response.headers["Retry-After"]) >= 1
    assert (await request(app, "/health")).status_code == 200


async def test_global_rate_limit_cannot_be_bypassed_by_new_client_ips():
    """Many distinct callers still share one bounded process budget."""
    app = server.mcp.http_app(middleware=server._http_middleware(Settings(http_rate_limit=1)))
    for index in range(10):
        assert (
            await request(app, "/metrics", client=(f"192.0.2.{index + 1}", 1000))
        ).status_code == 200
    assert (await request(app, "/metrics", client=("192.0.2.100", 1000))).status_code == 429


def test_untrusted_forwarded_ip_is_ignored():
    """A client cannot evade limits by supplying its own forwarded address."""
    middleware = RateLimitMiddleware(None, 10, ("10.0.0.0/8",))
    scope = {
        "type": "http",
        "client": ("192.0.2.1", 1000),
        "headers": [(b"x-forwarded-for", b"198.51.100.2")],
    }
    assert middleware._client(Request(scope)) == "192.0.2.1"
    scope["client"] = ("10.0.0.2", 1000)
    assert middleware._client(Request(scope)) == "198.51.100.2"


def test_operational_environment_options_are_loaded(monkeypatch, tmp_path):
    """Deployment variables reach their typed settings fields."""
    monkeypatch.setenv("INFOTBM_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("INFOTBM_GTFS_RETRY_SECONDS", "45")
    monkeypatch.setenv("INFOTBM_UPSTREAM_CONCURRENCY", "4")
    monkeypatch.setenv("INFOTBM_HTTP_RATE_LIMIT", "120")
    monkeypatch.setenv("INFOTBM_TRUSTED_PROXIES", "10.0.0.0/8, 192.0.2.0/24")
    settings = load_settings()
    assert settings.gtfs_retry_seconds == 45
    assert settings.upstream_concurrency == 4
    assert settings.http_rate_limit == 120
    assert settings.trusted_proxies == ("10.0.0.0/8", "192.0.2.0/24")
