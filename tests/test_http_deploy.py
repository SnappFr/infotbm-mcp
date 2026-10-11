"""Tests for the HTTP transport's deployment concerns: auth and health.

These build the FastMCP HTTP ASGI app directly (`mcp.http_app(...)`) and drive
it with an in-process `httpx.ASGITransport`, so no socket is ever opened and
no GTFS cache is touched: `/health` must answer cheaply even before the
database is ready, and the bearer-token check is pure request/response logic
that never reaches a tool.
"""

from __future__ import annotations

import httpx
import pytest

from infotbm_mcp import __version__, server
from infotbm_mcp.config import Settings


async def _get(app, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    """Send one GET request straight into an ASGI app, no network involved.

    Parameters
    ----------
    app : ASGIApp
        The application under test.
    path : str
        Request path.
    headers : dict, optional
        Extra request headers, such as ``Authorization``.

    Returns
    -------
    httpx.Response
        The app's response.
    """
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path, headers=headers)


class TestHealthEndpoint:
    """`/health` must answer 200 with no auth and no database access."""

    async def test_health_is_reachable_without_a_token(self) -> None:
        """A liveness probe carries no credential; /health must not demand one."""
        app = server.mcp.http_app(middleware=server._http_middleware(Settings(http_token="secret")))
        response = await _get(app, "/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "version": __version__}

    async def test_health_works_with_no_auth_configured_at_all(self) -> None:
        """The common case (no INFOTBM_HTTP_TOKEN) must also answer 200."""
        app = server.mcp.http_app(middleware=server._http_middleware(Settings()))
        response = await _get(app, "/health")
        assert response.status_code == 200


class TestBearerAuth:
    """The MCP endpoint enforces INFOTBM_HTTP_TOKEN, when one is configured."""

    @pytest.fixture
    def protected_app(self):
        """Build the HTTP app with a fixed bearer token required."""
        settings = Settings(http_token="s3cret")
        return server.mcp.http_app(middleware=server._http_middleware(settings))

    async def test_missing_token_is_rejected(self, protected_app) -> None:
        """No Authorization header at all must be a 401, not a silent pass."""
        response = await _get(protected_app, "/mcp/")
        assert response.status_code == 401

    async def test_wrong_token_is_rejected(self, protected_app) -> None:
        """A present but incorrect token must not be treated as authenticated."""
        response = await _get(
            protected_app, "/mcp/", headers={"Authorization": "Bearer wrong-token"}
        )
        assert response.status_code == 401

    async def test_malformed_scheme_is_rejected(self, protected_app) -> None:
        """A non-bearer scheme (e.g. Basic) must not slip through."""
        response = await _get(protected_app, "/mcp/", headers={"Authorization": "s3cret"})
        assert response.status_code == 401

    async def test_correct_token_is_accepted(self, protected_app) -> None:
        """The right token must reach the app instead of being bounced at 401."""
        response = await _get(
            protected_app, "/mcp/", headers={"Authorization": "Bearer s3cret"}
        )
        # The MCP endpoint itself then rejects a plain GET/handshake-less call,
        # but that is the wrapped app answering, not this middleware: 401 would
        # mean auth failed, anything else means the token was accepted.
        assert response.status_code != 401

    async def test_no_middleware_when_no_token_configured(self) -> None:
        """Settings.http_token unset means _http_middleware returns nothing to add."""
        assert server._http_middleware(Settings()) is None

    async def test_non_ascii_bearer_is_rejected_without_a_server_error(self, protected_app):
        """Malformed credentials receive 401 even when they are not ASCII."""
        transport = httpx.ASGITransport(app=protected_app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/mcp/", headers=[(b"authorization", b"Bearer \xff")])
        assert response.status_code == 401
