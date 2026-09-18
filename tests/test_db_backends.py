"""Cross-backend tests: the same mini-GTFS dataset on SQLite, PostgreSQL and MySQL.

Marked ``db`` and skipped, per backend, when that backend is not reachable
(see ``compose.test.yaml`` at the repository root), so ``uv run pytest``
stays green with no containers running:

    docker compose -f compose.test.yaml up -d --wait
    uv run pytest -m db -q
    docker compose -f compose.test.yaml down -v
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from infotbm_mcp.db import schema
from infotbm_mcp.sources import gtfs_static

from .conftest import PLAT_A_ID, WEEKDAY_DATE, populate_mini_gtfs

POSTGRES_URL = "postgresql+psycopg://tbm:tbm@localhost:5432/tbm"
MYSQL_URL = "mysql+pymysql://tbm:tbm@localhost:3306/tbm"


def _connect_or_skip(dialect: str, url: str) -> sa.engine.Engine:
    """Build an engine for ``url``, skipping the test if it cannot connect.

    Parameters
    ----------
    dialect : str
        Human-readable backend name, used only in the skip message.
    url : str
        SQLAlchemy URL to connect to.

    Returns
    -------
    sqlalchemy.engine.Engine
        A live engine, guaranteed to answer a trivial query.
    """
    try:
        # Building the engine already imports the DBAPI driver (psycopg,
        # pymysql, ...), which can itself be the missing piece on a machine
        # that only has the base dependency group installed.
        engine = sa.create_engine(url, future=True)
        with engine.connect() as conn:
            conn.execute(sa.text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - report the exact reason, then skip
        pytest.skip(f"{dialect} backend not reachable at {url}: {exc}")
    return engine


@pytest.mark.db
@pytest.mark.parametrize(
    ("dialect", "url"),
    [
        ("sqlite", None),  # Built against a temp file below; always reachable.
        ("postgresql", POSTGRES_URL),
        ("mysql", MYSQL_URL),
    ],
)
def test_schema_creation_and_midnight_ordering_match_across_backends(
    dialect: str, url: str, tmp_path
) -> None:
    """Schema creation, bulk insert and midnight-crossing ordering behave identically.

    Loads the exact same mini-GTFS dataset used by the rest of the suite
    (see ``conftest.populate_mini_gtfs``) onto each backend and checks that
    the counts and the first/last departure come out the same everywhere.
    """
    if dialect == "sqlite":
        url = f"sqlite+pysqlite:///{tmp_path / 'tbm.sqlite'}"

    engine = _connect_or_skip(dialect, url)
    try:
        # Start from a clean slate: these containers are reused between runs,
        # so a leftover table from an earlier run would skew the counts.
        schema.metadata.drop_all(engine, tables=schema.CORE_TABLES, checkfirst=True)
        # three engines in a row, and schema.create_indexes() needs this
        # between each one.

        schema.create_core_tables(engine)
        populate_mini_gtfs(engine)
        schema.create_indexes(engine)

        info = gtfs_static.feed_info(engine)
        assert info["stop_count"] == 10
        assert info["route_count"] == 4

        first, last = gtfs_static.first_last_departure(engine, PLAT_A_ID, WEEKDAY_DATE)
        assert first is not None
        assert last is not None
        assert first.departure_time == "06:00:00"
        assert last.departure_time == "25:22:31"
    finally:
        schema.metadata.drop_all(engine, tables=schema.CORE_TABLES, checkfirst=True)
        engine.dispose()
