"""Cross-backend tests: the same mini-GTFS dataset on SQLite, PostgreSQL and MySQL.

Marked ``db`` and skipped, per backend, when that backend is not reachable
(see ``compose.test.yaml`` at the repository root), so ``uv run pytest``
stays green with no containers running:

    docker compose -f compose.test.yaml up -d --wait
    uv run pytest -m db -q
    docker compose -f compose.test.yaml down -v

Set ``INFOTBM_REQUIRE_DB=1`` to fail rather than skip unavailable services.
``INFOTBM_TEST_POSTGRES_URL`` and ``INFOTBM_TEST_MYSQL_URL`` override the
defaults; these must point to disposable test databases because fixtures
replace the owned GTFS tables.
"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event

import pytest
import sqlalchemy as sa

from infotbm_mcp.db import loader, schema
from infotbm_mcp.db.search import search_stops_by_name
from infotbm_mcp.sources import gtfs_static

from .conftest import PLAT_A_ID, WEEKDAY_DATE, populate_mini_gtfs
from .test_loader import _build_gtfs_zip_bytes, _replace_zip_member

POSTGRES_URL = os.environ.get(
    "INFOTBM_TEST_POSTGRES_URL", "postgresql+psycopg://tbm:tbm@localhost:5432/tbm"
)
MYSQL_URL = os.environ.get("INFOTBM_TEST_MYSQL_URL", "mysql+pymysql://tbm:tbm@localhost:3306/tbm")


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
    engine = None
    try:
        # Building the engine already imports the DBAPI driver (psycopg,
        # pymysql, ...), which can itself be the missing piece on a machine
        # that only has the base dependency group installed.
        engine = sa.create_engine(url, future=True)
        with engine.connect() as conn:
            conn.execute(sa.text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - backend policy includes missing drivers
        if engine is not None:
            engine.dispose()
        # Configurable database URLs may carry real passwords, so report only
        # the backend and exception category, never its URL or error message.
        message = f"{dialect} backend unavailable ({type(exc).__name__})"
        if os.environ.get("INFOTBM_REQUIRE_DB") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return engine


@pytest.fixture(params=["sqlite", "postgresql", "mysql"])
def backend_engine(request, tmp_path):
    """Provide a clean test database, requiring remote backends only when configured."""
    dialect = request.param
    url = {
        "sqlite": f"sqlite+pysqlite:///{tmp_path / 'tbm.sqlite'}",
        "postgresql": POSTGRES_URL,
        "mysql": MYSQL_URL,
    }[dialect]
    engine = _connect_or_skip(dialect, url)
    schema.metadata.drop_all(engine, tables=schema.CORE_TABLES, checkfirst=True)
    schema.create_core_tables(engine)
    try:
        yield engine
    finally:
        schema.metadata.drop_all(engine, tables=schema.CORE_TABLES, checkfirst=True)
        engine.dispose()


def _published_state(engine):
    """Read row counts and version markers through an independent connection."""
    with engine.connect() as conn:
        counts = tuple(
            conn.execute(sa.select(sa.func.count()).select_from(table)).scalar_one()
            for table in schema.CORE_TABLES
            if table is not schema.feed_meta
        )
        metadata = conn.execute(sa.select(schema.feed_meta)).one()
    return counts, metadata.etag, metadata.generation, metadata.imported_at


@pytest.mark.db
def test_schema_creation_and_midnight_ordering_match_across_backends(
    backend_engine,
) -> None:
    """Schema creation, bulk insert and midnight-crossing ordering behave identically.

    Loads the exact same mini-GTFS dataset used by the rest of the suite
    (see ``conftest.populate_mini_gtfs``) onto each backend and checks that
    the counts and the first/last departure come out the same everywhere.
    """
    engine = backend_engine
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


@pytest.mark.db
@pytest.mark.parametrize("failure", ["missing_member", "malformed_row", "mid_insert"])
def test_failed_import_preserves_published_generation(
    backend_engine, tmp_path, monkeypatch, failure
) -> None:
    """Every supported engine rolls back malformed or interrupted replacements."""
    engine = backend_engine
    archive = tmp_path / "gtfs.zip"
    archive.write_bytes(_build_gtfs_zip_bytes())
    loader.import_gtfs(engine, archive)
    previous = _published_state(engine)
    payload = _build_gtfs_zip_bytes(stop_count=3)
    if failure == "missing_member":
        payload = _replace_zip_member(payload, "stop_times.txt", None)
    elif failure == "malformed_row":
        payload = _replace_zip_member(
            payload, "stop_times.txt", "trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
            "B_WD_1,STOP0,24:00:00,24:00:00,invalid\n"
        )
    else:
        original = loader._bulk_insert

        def interrupted_insert(bind, table, rows, mapper, **kwargs):
            """Raise after replacement rows are inserted but before publication."""
            count = original(bind, table, rows, mapper, **kwargs)
            if table is schema.stops:
                raise RuntimeError("injected backend import failure")
            return count

        monkeypatch.setattr(loader, "_bulk_insert", interrupted_insert)
    archive.write_bytes(payload)

    with pytest.raises((KeyError, ValueError, RuntimeError)):
        loader.import_gtfs(engine, archive)

    assert _published_state(engine) == previous
    assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1"]


@pytest.mark.db
def test_reader_observes_atomic_rows_metadata_and_search(
    backend_engine, tmp_path, monkeypatch
) -> None:
    """A live second connection sees the complete old dataset throughout replacement."""
    engine = backend_engine
    archive = tmp_path / "gtfs.zip"
    archive.write_bytes(_build_gtfs_zip_bytes())
    loader.import_gtfs(engine, archive)
    previous = _published_state(engine)
    archive.write_bytes(_build_gtfs_zip_bytes(stop_count=3))
    started = datetime.now(UTC)
    assert loader._try_acquire_lock(engine, pid=101, now=started)
    entered = Event()
    resume = Event()
    original = loader._bulk_insert

    def pause_replacement(bind, table, rows, mapper, **kwargs):
        """Pause the writer after inserting stops, while later tables are incomplete."""
        count = original(bind, table, rows, mapper, **kwargs)
        if table is schema.stops:
            entered.set()
            if not resume.wait(15):
                raise TimeoutError("backend reader did not resume import")
        return count

    monkeypatch.setattr(loader, "_bulk_insert", pause_replacement)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            loader.import_gtfs, engine, archive, etag="replacement", lock_owner=(101, started)
        )
        try:
            assert entered.wait(15)
            assert _published_state(engine) == previous
            assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1"]
        finally:
            resume.set()
        assert future.result(timeout=15).row_counts["stops"] == 3

    published = _published_state(engine)
    assert published[0] == (1, 2, 1, 1, 3, 1, 3)
    assert published[1] == "replacement"
    assert published[2] != previous[2]
    assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1", "STOP2"]
    with engine.connect() as conn:
        metadata = conn.execute(sa.select(schema.feed_meta)).one()
    assert metadata.build_pid is None
    assert metadata.build_started_at is None


@pytest.mark.db
def test_lock_contention_owner_release_and_timeout(backend_engine, monkeypatch) -> None:
    """Concurrent instances acquire once; stale owner cleanup cannot unlock a successor."""
    engine = backend_engine
    loader._ensure_feed_meta_row(engine)
    rendezvous = Barrier(2)
    now = datetime.now(UTC)

    def claim(pid):
        """Attempt both conditional updates at the same point in real threads."""
        rendezvous.wait(timeout=5)
        return pid, loader._try_acquire_lock(engine, pid=pid, now=now)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, (101, 202)))
    winners = [pid for pid, acquired in results if acquired]
    assert len(winners) == 1
    owner = winners[0]
    loader._release_lock(engine, pid=999, started_at=now)
    monkeypatch.setattr(loader, "_LOCK_WAIT_TIMEOUT", timedelta(seconds=0))
    assert loader._wait_for_lock_release(engine) is False
    loader._release_lock(engine, pid=owner, started_at=now)
    monkeypatch.setattr(loader, "_LOCK_WAIT_TIMEOUT", timedelta(seconds=1))
    assert loader._wait_for_lock_release(engine) is True
    stale = now - loader.LOCK_STALE_AFTER - timedelta(seconds=1)
    assert loader._try_acquire_lock(engine, pid=101, now=stale)
    assert loader._try_acquire_lock(engine, pid=101, now=now)
    loader._release_lock(engine, pid=101, started_at=stale)
    assert not loader._try_acquire_lock(engine, pid=202, now=now)


@pytest.mark.db
def test_successful_imports_always_advance_generation(
    backend_engine, tmp_path, monkeypatch
) -> None:
    """Rapid imports invalidate caches independently of database timestamp precision."""
    engine = backend_engine

    class FixedDateTime(datetime):
        """Keep import timestamps identical to reproduce low-precision invalidation."""

        @classmethod
        def now(cls, tz=None):
            """Return the same timestamp for both successive successful imports."""
            return datetime(2026, 10, 11, 12, tzinfo=tz)

    monkeypatch.setattr(loader, "datetime", FixedDateTime)
    archive = tmp_path / "gtfs.zip"
    archive.write_bytes(_build_gtfs_zip_bytes())
    loader.import_gtfs(engine, archive)
    first_state = _published_state(engine)
    loader.import_gtfs(engine, archive)
    second_state = _published_state(engine)
    first = first_state[2]
    second = second_state[2]
    assert first_state[3] == second_state[3]
    assert first is not None
    assert second is not None
    assert first != second


def test_required_backend_mode_fails_when_a_driver_is_missing(monkeypatch) -> None:
    """CI cannot turn missing backend dependencies into a successful skipped test."""
    monkeypatch.setenv("INFOTBM_REQUIRE_DB", "1")

    def missing_driver(*args, **kwargs):
        """Reproduce a driver unavailable before any database connection is opened."""
        raise ModuleNotFoundError("synthetic missing DBAPI")

    monkeypatch.setattr(sa, "create_engine", missing_driver)
    with pytest.raises(pytest.fail.Exception, match="postgresql backend unavailable"):
        _connect_or_skip("postgresql", POSTGRES_URL)


def test_optional_backend_mode_skips_without_exposing_url(monkeypatch) -> None:
    """Local optional backends skip with a credential-free diagnostic."""
    monkeypatch.delenv("INFOTBM_REQUIRE_DB", raising=False)

    def inaccessible_backend(*args, **kwargs):
        """Simulate a connection exception containing the configured password."""
        raise RuntimeError("synthetic credential in upstream failure")

    monkeypatch.setattr(sa, "create_engine", inaccessible_backend)
    with pytest.raises(pytest.skip.Exception) as skipped:
        _connect_or_skip("mysql", "mysql+pymysql://user:secret@host/db")
    assert "secret" not in str(skipped.value)
