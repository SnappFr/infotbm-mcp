"""HTTP authentication and bounded caller rate limits, separate from tools."""

from __future__ import annotations

import hmac
from collections import OrderedDict
from ipaddress import ip_address, ip_network
from time import monotonic

from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import Settings


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Require a bearer credential except for inexpensive public probes."""

    def __init__(self, app, token: str) -> None:
        """Store credential bytes without exposing the credential in output.

        Parameters
        ----------
        app : ASGIApp
            Wrapped HTTP application.
        token : str
            Configured bearer credential.
        """
        super().__init__(app)
        self._token = token.encode("utf-8")

    async def dispatch(self, request: Request, call_next):
        """Reject missing, malformed or incorrect credentials with HTTP 401.

        Parameters
        ----------
        request : Request
            Incoming request.
        call_next : Callable
            Wrapped handler.

        Returns
        -------
        Response
            Public probe response, authorized handler result, or rejection.
        """
        if request.url.path in {"/health", "/ready"}:
            return await call_next(request)
        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            credential.encode("utf-8"), self._token
        ):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Bound global traffic and per-client requests with finite bookkeeping."""

    def __init__(self, app, requests_per_minute: int, trusted_proxies: tuple[str, ...] = ()):
        """Initialize fixed-window limits and explicitly trusted proxy networks.

        Parameters
        ----------
        app : ASGIApp
            Wrapped HTTP application.
        requests_per_minute : int
            Per-client request budget; global budget is ten times this value.
        trusted_proxies : tuple of str
            CIDRs permitted to supply forwarded client addresses.
        """
        super().__init__(app)
        self.limit = requests_per_minute
        self.proxies = tuple(ip_network(cidr) for cidr in trusted_proxies)
        self.clients: OrderedDict[str, tuple[int, int]] = OrderedDict()
        self.window = -1
        self.total = 0

    def _client(self, request: Request) -> str:
        """Resolve the client through only a verified trusted proxy chain.

        Parameters
        ----------
        request : Request
            Incoming request with transport peer address.

        Returns
        -------
        str
            Canonical client IP, or the transport peer if invalid.
        """
        peer = request.client.host if request.client else "unknown"
        try:
            current = ip_address(peer)
            forwarded = request.headers.get("x-forwarded-for", "").split(",")
            for item in reversed(forwarded):
                if not any(current in network for network in self.proxies) or not item.strip():
                    break
                current = ip_address(item.strip())
            return str(current)
        except ValueError:
            return peer

    async def dispatch(self, request: Request, call_next):
        """Limit costly HTTP traffic while keeping probes independent.

        Parameters
        ----------
        request : Request
            Incoming request.
        call_next : Callable
            Wrapped application handler.

        Returns
        -------
        Response
            Handler response or HTTP 429 with a retry deadline.
        """
        if request.url.path in {"/health", "/ready"}:
            return await call_next(request)
        now = monotonic()
        window = int(now // 60)
        if window != self.window:
            self.window, self.total = window, 0
            self.clients.clear()
        client = self._client(request)
        _, count = self.clients.get(client, (window, 0))
        if count >= self.limit or self.total >= self.limit * 10:
            return JSONResponse(
                {"error": "rate_limited"},
                status_code=429,
                headers={"Retry-After": str(max(1, 60 - int(now % 60)))},
            )
        self.total += 1
        self.clients[client] = (window, count + 1)
        self.clients.move_to_end(client)
        if len(self.clients) > 1024:
            self.clients.popitem(last=False)
        return await call_next(request)


def http_middleware(settings: Settings) -> list[Middleware] | None:
    """Build authentication and optional bounded rate limiting.

    Parameters
    ----------
    settings : Settings
        HTTP deployment configuration.

    Returns
    -------
    list of Middleware or None
        Configured middleware, or framework defaults when both are disabled.
    """
    middleware = []
    if settings.http_token:
        middleware.append(Middleware(BearerAuthMiddleware, token=settings.http_token))
    if settings.http_rate_limit:
        middleware.append(
            Middleware(
                RateLimitMiddleware,
                requests_per_minute=settings.http_rate_limit,
                trusted_proxies=settings.trusted_proxies,
            )
        )
    return middleware or None
