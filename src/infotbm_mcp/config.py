"""Runtime configuration for the infotbm MCP server.

All settings come from environment variables so the server can run unchanged
from a local shell, a container, or a Claude Code MCP declaration.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

import coloredlogs

# Mecatran publishes this key openly on transport.data.gouv.fr; it is not a
# secret and shipping it as the default is what makes the server work with zero
# configuration. Override it with TBM_API_KEY if Keolis ever rotates it.
PUBLIC_MECATRAN_KEY = "opendata-bordeaux-metropole-flux-gtfs-rt"

MECATRAN_BASE = "https://bdx.mecatran.com/utw/ws"
SAEIV_BASE = "https://data.bordeaux-metropole.fr/geojson/features"
GEOCODER_BASE = "https://data.geopf.fr/geocodage"


def _default_cache_dir() -> Path:
    """Return the directory holding the GTFS download and the SQLite cache.

    Returns
    -------
    Path
        ``$XDG_CACHE_HOME/infotbm-mcp`` when the variable is set, otherwise
        ``~/.cache/infotbm-mcp``.
    """
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "infotbm-mcp"


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of the server configuration.

    Attributes
    ----------
    api_key : str
        Mecatran API key, sent as ``apiKey`` on GTFS endpoints and as
        ``AccountKey`` on SIRI endpoints. The two services genuinely use
        different parameter names for the same credential.
    saeiv_token : str or None
        Bordeaux Métropole XtraData key enabling the optional SAEIV
        enrichment. When ``None`` the enrichment is skipped silently.
    database_url : str
        SQLAlchemy URL of the GTFS cache. Defaults to a SQLite file inside
        :attr:`cache_dir`; PostgreSQL and MySQL URLs are equally supported.
    cache_dir : Path
        Directory for the downloaded GTFS archive and the default database.
    vehicles_ttl : int
        Seconds a GTFS-RT vehicle-position response stays fresh in memory.
    alerts_ttl : int
        Seconds a GTFS-RT service-alert response stays fresh in memory.
    http_timeout : float
        Per-request timeout, in seconds, for every upstream call.
    gtfs_check_interval : int
        Minimum seconds between two freshness checks of the GTFS static feed.
        The feed is regenerated about once a day, so checking its ``ETag`` on
        every tool call only adds a Mecatran round trip to each answer. Zero
        checks on every call.
    transport : str
        MCP transport `main()` starts by default: ``"stdio"`` or ``"http"``.
        A CLI flag of the same name overrides this at startup; it never
        affects a server already running.
    host : str
        Interface the HTTP transport binds to. Ignored for stdio.
    port : int
        Port the HTTP transport listens on. Ignored for stdio.
    http_token : str or None
        Bearer token the HTTP transport requires on every MCP request
        (``Authorization: Bearer <token>``) when set. ``None`` (the default)
        leaves the endpoint unauthenticated, which is fine on loopback but not
        for a host reachable from outside the machine. Ignored for stdio and
        never logged. ``/health`` stays unauthenticated regardless, since a
        liveness probe cannot be expected to carry a credential.
    """

    api_key: str = PUBLIC_MECATRAN_KEY
    saeiv_token: str | None = None
    database_url: str = ""
    cache_dir: Path = field(default_factory=_default_cache_dir)
    vehicles_ttl: int = 15
    alerts_ttl: int = 30
    http_timeout: float = 30.0
    gtfs_check_interval: int = 3600
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8000
    http_token: str | None = None
    gtfs_retry_seconds: int = 60
    upstream_concurrency: int = 8
    http_rate_limit: int = 0
    trusted_proxies: tuple[str, ...] = ()

    @property
    def gtfs_archive(self) -> Path:
        """Return the on-disk path of the downloaded GTFS ZIP.

        Returns
        -------
        Path
            Location of the cached ``gtfs.zip``.
        """
        return self.cache_dir / "gtfs.zip"


def load_settings() -> Settings:
    """Build a :class:`Settings` instance from the environment.

    Returns
    -------
    Settings
        Configuration with defaults applied. The cache directory is created if
        it does not exist so callers never have to check.
    """
    # Path("") is Path("."), which is truthy, so test the raw string instead.
    raw_cache = os.environ.get("INFOTBM_CACHE_DIR", "").strip()
    cache_dir = Path(raw_cache).expanduser() if raw_cache else _default_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)

    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        database_url = f"sqlite+pysqlite:///{cache_dir / 'gtfs.sqlite'}"

    return Settings(
        api_key=os.environ.get("TBM_API_KEY", PUBLIC_MECATRAN_KEY),
        saeiv_token=os.environ.get("BM_API_TOKEN") or None,
        database_url=database_url,
        cache_dir=cache_dir,
        vehicles_ttl=int(os.environ.get("INFOTBM_VEHICLES_TTL", "15")),
        alerts_ttl=int(os.environ.get("INFOTBM_ALERTS_TTL", "30")),
        http_timeout=float(os.environ.get("INFOTBM_HTTP_TIMEOUT", "30")),
        gtfs_check_interval=int(os.environ.get("INFOTBM_GTFS_CHECK_INTERVAL", "3600")),
        transport=os.environ.get("INFOTBM_TRANSPORT", "stdio"),
        host=os.environ.get("INFOTBM_HOST", "127.0.0.1"),
        port=int(os.environ.get("INFOTBM_PORT", "8000")),
        http_token=os.environ.get("INFOTBM_HTTP_TOKEN") or None,
        gtfs_retry_seconds=max(1, int(os.environ.get("INFOTBM_GTFS_RETRY_SECONDS", "60"))),
        upstream_concurrency=max(1, int(os.environ.get("INFOTBM_UPSTREAM_CONCURRENCY", "8"))),
        http_rate_limit=max(0, int(os.environ.get("INFOTBM_HTTP_RATE_LIMIT", "0"))),
        trusted_proxies=tuple(
            value.strip()
            for value in os.environ.get("INFOTBM_TRUSTED_PROXIES", "").split(",")
            if value.strip()
        ),
    )


def setup_logging() -> logging.Logger:
    """Install coloured logging and return the package logger.

    The level is read from ``INFOTBM_LOG_LEVEL`` and defaults to ``INFO``.
    Output goes to stderr, because stdout carries the MCP protocol itself.

    Returns
    -------
    logging.Logger
        The ``infotbm_mcp`` logger, ready to use.
    """
    level = os.environ.get("INFOTBM_LOG_LEVEL", "INFO").upper()
    logger = logging.getLogger("infotbm_mcp")
    coloredlogs.install(
        level=level,
        logger=logger,
        fmt="%(asctime)s %(levelname)-8s %(name)s %(message)s",
        stream=sys.stderr,
    )
    # Request URLs include credentials in query strings on several feeds.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return logger
