"""Relational cache for the GTFS static feed.

Submodules
----------
schema
    Portable SQLAlchemy Core table definitions (SQLite, PostgreSQL, MySQL).
loader
    Download, chunked import and lazy refresh of the GTFS static feed.
search
    Stop-name search, with an engine-specific strategy behind a universal
    LIKE fallback.

Nothing is re-exported here on purpose: importing this package must not
eagerly pull in ``httpx`` or open a database connection. Import the
submodule you need directly, for example ``from infotbm_mcp.db import
schema``.
"""

from __future__ import annotations
