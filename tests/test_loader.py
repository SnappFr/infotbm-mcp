"""Tests for the GTFS static loader: download, freshness check and import.

Everything here runs offline: HTTP calls are served by ``respx`` and every
database is a throwaway SQLite file under ``tmp_path``, never the shared
in-memory ``mini_gtfs_engine`` (that fixture is pre-populated and already has
its indexes built, which does not fit a module whose whole job is building a
database from nothing).
"""

from __future__ import annotations

import io
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import httpx
import pytest
import sqlalchemy as sa

from infotbm_mcp.config import Settings
from infotbm_mcp.db import loader, schema
from infotbm_mcp.db.search import search_stops_by_name

# Base URL every GTFS static request (HEAD or GET) resolves to, apiKey
# stripped: respx matches this against incoming requests regardless of their
# query string, so registering the bare URL covers every apiKey value.
GTFS_URL = loader.GTFS_URL


def _replace_zip_member(payload: bytes, name: str, replacement: str | None) -> bytes:
    """Change or remove a member while preserving the remaining fixture archive."""
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(payload)) as source, zipfile.ZipFile(output, "w") as target:
        for member in source.namelist():
            if member != name:
                target.writestr(member, source.read(member))
            elif replacement is not None:
                target.writestr(member, replacement)
    return output.getvalue()


def _dataset_snapshot(engine: sa.engine.Engine) -> tuple:
    """Capture every core table and metadata to detect any failed-import mutation."""
    with engine.connect() as conn:
        return tuple(
            tuple(conn.execute(sa.select(table)).all()) for table in schema.CORE_TABLES
        )


def _build_gtfs_zip_bytes(*, include_feed_info: bool = True, stop_count: int = 2) -> bytes:
    """Build a minimal-but-valid GTFS static ZIP archive, entirely in memory.

    Parameters
    ----------
    include_feed_info : bool, default True
        Whether to include ``feed_info.txt``. GTFS makes this file optional,
        and :func:`infotbm_mcp.db.loader._read_feed_info` must tolerate its
        absence.
    stop_count : int, default 2
        Number of stops (and matching stop_times rows) to generate, so tests
        can tell two imports apart by their row counts.

    Returns
    -------
    bytes
        The serialized ZIP archive.
    """
    stop_ids = [f"STOP{i}" for i in range(stop_count)]
    stops_rows = "\n".join(
        f"{sid},,Stop {i},44.84{i},-0.57{i},0," for i, sid in enumerate(stop_ids)
    )
    # A departure past midnight (24:08:51) on the last stop, the single most
    # error-prone value in any GTFS time handling (see conftest.py).
    stop_times_rows = "\n".join(
        f"B_WD_1,{sid},{'23:50:00' if i == 0 else '24:08:51'},"
        f"{'23:50:00' if i == 0 else '24:08:51'},{i + 1}"
        for i, sid in enumerate(stop_ids)
    )

    files = {
        "agency.txt": (
            "agency_id,agency_name,agency_url,agency_timezone\n"
            "TBM,TBM,https://www.infotbm.com,Europe/Paris\n"
        ),
        "routes.txt": (
            "route_id,agency_id,route_short_name,route_long_name,route_type,route_color\n"
            "60,TBM,B,Quinconces - Pessac Centre,0,CE0058\n"
            "11,TBM,11,Cours de la Marne - Begles,3,5A5A5A\n"
        ),
        "calendar.txt": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
            "start_date,end_date\n"
            "WEEKDAY,1,1,1,1,1,0,0,20260101,20261231\n"
        ),
        "calendar_dates.txt": ("service_id,date,exception_type\nWEEKDAY,20261225,2\n"),
        "stops.txt": (
            "stop_id,stop_code,stop_name,stop_lat,stop_lon,location_type,parent_station\n"
            f"{stops_rows}\n"
        ),
        "trips.txt": (
            "trip_id,route_id,service_id,trip_headsign,direction_id\n"
            "B_WD_1,60,WEEKDAY,Pessac Centre,0\n"
        ),
        "stop_times.txt": (
            "trip_id,stop_id,arrival_time,departure_time,stop_sequence\n" f"{stop_times_rows}\n"
        ),
    }
    if include_feed_info:
        files["feed_info.txt"] = (
            "feed_publisher_name,feed_publisher_url,feed_lang,feed_version,"
            "feed_start_date,feed_end_date\n"
            "TBM,https://www.infotbm.com,fr,2026.09.18,20260101,20261231\n"
        )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Runtime configuration pointing every path at a throwaway tmp_path tree."""
    return Settings(
        api_key="test-key",
        saeiv_token=None,
        database_url="",
        cache_dir=tmp_path,
        http_timeout=5.0,
    )


@pytest.fixture
def engine(tmp_path: Path):
    """Build a fresh, file-backed SQLite engine with no schema yet.

    File-backed (not ``:memory:``) so :func:`loader.download_gtfs`-adjacent
    tests and this engine never accidentally share state, and so the engine
    can be reopened as :func:`sqlalchemy.create_engine` would in production.

    Yields
    ------
    sqlalchemy.engine.Engine
        An engine pointing at an empty database file.
    """
    eng = sa.create_engine(f"sqlite+pysqlite:///{tmp_path / 'gtfs.sqlite'}", future=True)
    yield eng
    eng.dispose()


def _feed_meta_row(engine: sa.engine.Engine):
    """Fetch the single ``feed_meta`` row (id=1) as a mapping-like Row."""
    with engine.connect() as conn:
        return conn.execute(sa.select(schema.feed_meta).where(schema.feed_meta.c.id == 1)).first()


class TestDownloadGtfs:
    """Streaming download to :attr:`Settings.gtfs_archive`, atomic on failure."""

    def test_streams_response_body_to_expected_path(self, respx_mock, settings) -> None:
        """A successful download lands verbatim at ``settings.gtfs_archive``."""
        payload = _build_gtfs_zip_bytes()
        respx_mock.get(GTFS_URL).mock(return_value=httpx.Response(200, content=payload))

        result = loader.download_gtfs(settings)

        assert result == settings.gtfs_archive
        assert result.read_bytes() == payload
        assert not result.with_suffix(result.suffix + ".part").exists()

    def test_http_failure_does_not_expose_api_key(self, respx_mock, settings) -> None:
        """Returned HTTP errors carry a credential-free request and status message."""
        respx_mock.get(GTFS_URL).mock(return_value=httpx.Response(403))
        with pytest.raises(httpx.HTTPStatusError) as captured:
            loader.download_gtfs(settings)
        assert settings.api_key not in str(captured.value)
        assert settings.api_key not in str(captured.value.request.url)
        assert settings.api_key not in str(captured.value.response.request.url)

    def test_head_failure_logs_no_api_key(self, respx_mock, settings, caplog) -> None:
        """Freshness warnings omit upstream exceptions containing full query URLs."""
        respx_mock.head(GTFS_URL).mock(
            side_effect=httpx.ConnectError(f"connection failed apiKey={settings.api_key}")
        )
        assert loader.remote_etag(settings) is None
        assert settings.api_key not in caplog.text

    def test_http_error_status_leaves_no_file_in_place(self, respx_mock, settings) -> None:
        """A non-2xx response must not create the archive or a leftover .part file."""
        respx_mock.get(GTFS_URL).mock(return_value=httpx.Response(503))

        with pytest.raises(httpx.HTTPStatusError):
            loader.download_gtfs(settings)

        assert not settings.gtfs_archive.exists()
        assert not settings.gtfs_archive.with_suffix(".zip.part").exists()

    def test_network_failure_does_not_overwrite_an_existing_good_archive(
        self, respx_mock, settings
    ) -> None:
        """A dropped connection must never clobber a previously downloaded archive.

        The atomic write-then-rename means a truncated download can only ever
        corrupt the ``.part`` file, never the file callers actually read.
        """
        settings.gtfs_archive.parent.mkdir(parents=True, exist_ok=True)
        settings.gtfs_archive.write_bytes(b"previous good archive")
        respx_mock.get(GTFS_URL).mock(side_effect=httpx.ReadError("connection dropped"))

        with pytest.raises(httpx.ReadError):
            loader.download_gtfs(settings)

        assert settings.gtfs_archive.read_bytes() == b"previous good archive"


class TestRemoteEtag:
    """The cheap HEAD-based freshness check that avoids re-downloading 2M rows."""

    def test_returns_etag_with_surrounding_quotes_stripped(self, respx_mock, settings) -> None:
        """A quoted ETag header must come back bare, ready to compare/store."""
        respx_mock.head(GTFS_URL).mock(
            return_value=httpx.Response(200, headers={"ETag": '"abc123"'})
        )

        assert loader.remote_etag(settings) == "abc123"

    def test_returns_none_when_etag_header_is_absent(self, respx_mock, settings) -> None:
        """No ETag header at all must produce None, not an empty string or a crash."""
        respx_mock.head(GTFS_URL).mock(return_value=httpx.Response(200))

        assert loader.remote_etag(settings) is None

    def test_returns_none_when_mecatran_is_unreachable(self, respx_mock, settings) -> None:
        """A network failure on the HEAD request degrades to None, not an exception."""
        respx_mock.head(GTFS_URL).mock(side_effect=httpx.ConnectError("boom"))

        assert loader.remote_etag(settings) is None


class TestNeedsImport:
    """The refresh guard: the only thing standing between every call and a full reimport."""

    def test_true_on_an_empty_database(self, respx_mock, settings, engine) -> None:
        """No prior import at all must always trigger one, with no network call needed.

        No respx route is registered here on purpose: if this ever called
        Mecatran before checking for an empty database, the unmocked request
        would raise and fail the test.
        """
        assert loader.needs_import(engine, settings) is True

    def test_false_when_stored_etag_matches_remote(self, respx_mock, settings, engine) -> None:
        """A matching ETag means the cache is current: the guard against 2M-row reimports."""
        schema.create_core_tables(engine)
        with engine.begin() as conn:
            conn.execute(sa.insert(schema.feed_meta).values(id=1))
            conn.execute(
                sa.update(schema.feed_meta)
                .where(schema.feed_meta.c.id == 1)
                .values(etag="same-etag", imported_at=datetime.now(UTC))
            )
        respx_mock.head(GTFS_URL).mock(
            return_value=httpx.Response(200, headers={"ETag": "same-etag"})
        )

        assert loader.needs_import(engine, settings) is False

    def test_true_when_stored_etag_differs_from_remote(self, respx_mock, settings, engine) -> None:
        """A changed ETag is the one signal allowed to force a reimport."""
        schema.create_core_tables(engine)
        with engine.begin() as conn:
            conn.execute(sa.insert(schema.feed_meta).values(id=1))
            conn.execute(
                sa.update(schema.feed_meta)
                .where(schema.feed_meta.c.id == 1)
                .values(etag="old-etag", imported_at=datetime.now(UTC))
            )
        respx_mock.head(GTFS_URL).mock(
            return_value=httpx.Response(200, headers={"ETag": "new-etag"})
        )

        assert loader.needs_import(engine, settings) is True

    def test_false_when_remote_unreachable_and_a_cache_already_exists(
        self, respx_mock, settings, engine
    ) -> None:
        """Mecatran being down must never force a (failing) reimport of an existing cache."""
        schema.create_core_tables(engine)
        with engine.begin() as conn:
            conn.execute(sa.insert(schema.feed_meta).values(id=1))
            conn.execute(
                sa.update(schema.feed_meta)
                .where(schema.feed_meta.c.id == 1)
                .values(etag="whatever", imported_at=datetime.now(UTC))
            )
        respx_mock.head(GTFS_URL).mock(side_effect=httpx.ConnectError("boom"))

        assert loader.needs_import(engine, settings) is False

    def test_a_reachable_feed_without_etag_counts_as_verified(
        self, respx_mock, settings, engine, monkeypatch, caplog
    ) -> None:
        """No ETag is a permanent answer, not an outage: no one-minute retry loop."""
        monkeypatch.setattr(loader, "freshness_verified", False)
        monkeypatch.setattr(loader, "_warned_missing_etag", False)
        schema.create_core_tables(engine)
        with engine.begin() as conn:
            conn.execute(sa.insert(schema.feed_meta).values(id=1))
            conn.execute(
                sa.update(schema.feed_meta)
                .where(schema.feed_meta.c.id == 1)
                .values(etag="whatever", imported_at=datetime.now(UTC))
            )
        respx_mock.head(GTFS_URL).mock(return_value=httpx.Response(200))

        assert loader.needs_import(engine, settings) is False
        assert loader.needs_import(engine, settings) is False
        assert loader.freshness_verified is True
        warnings = [r for r in caplog.records if "without an ETag" in r.getMessage()]
        assert len(warnings) == 1

    def test_flags_whether_the_remote_etag_was_actually_compared(
        self, respx_mock, settings, engine, monkeypatch
    ) -> None:
        """The server throttles on this flag, so a blind trust must be visible."""
        monkeypatch.setattr(loader, "freshness_verified", True)
        schema.create_core_tables(engine)
        with engine.begin() as conn:
            conn.execute(sa.insert(schema.feed_meta).values(id=1))
            conn.execute(
                sa.update(schema.feed_meta)
                .where(schema.feed_meta.c.id == 1)
                .values(etag="same-etag", imported_at=datetime.now(UTC))
            )
        route = respx_mock.head(GTFS_URL)

        route.mock(side_effect=httpx.ConnectError("boom"))
        loader.needs_import(engine, settings)
        assert loader.freshness_verified is False

        route.mock(return_value=httpx.Response(200, headers={"ETag": "same-etag"}))
        loader.needs_import(engine, settings)
        assert loader.freshness_verified is True


class TestImportGtfs:
    """Parsing a GTFS ZIP into the SQLite schema: counts, feed_meta, indexes.

    In production, ``ensure_ready()`` always creates the schema and the
    single ``feed_meta`` row (via ``_ensure_feed_meta_row``) before ever
    calling ``import_gtfs()``. These tests reproduce that same precondition
    explicitly, since ``import_gtfs()`` on its own only creates the schema
    (see :meth:`_prepare_engine_for_import`) — what happens when that
    precondition is skipped is pinned down separately, as a bug, below.
    """

    @staticmethod
    def _prepare_engine_for_import(engine: sa.engine.Engine) -> None:
        """Create the schema and the feed_meta row, mirroring ensure_ready()'s setup."""
        schema.create_core_tables(engine)
        loader._ensure_feed_meta_row(engine)

    def test_imports_row_counts_and_feed_meta_from_a_minimal_archive(
        self, settings, engine, tmp_path: Path
    ) -> None:
        """Every table gets its expected row count, and feed_info.txt fills feed_meta."""
        self._prepare_engine_for_import(engine)
        archive_path = tmp_path / "gtfs.zip"
        archive_path.write_bytes(_build_gtfs_zip_bytes(stop_count=2))

        stats = loader.import_gtfs(engine, archive_path)

        assert stats.row_counts == {
            "agency": 1,
            "routes": 2,
            "calendar": 1,
            "calendar_dates": 1,
            "stops": 2,
            "trips": 1,
            "stop_times": 2,
        }
        assert stats.feed_version == "2026.09.18"

        row = _feed_meta_row(engine)
        assert row.feed_version == "2026.09.18"
        assert row.feed_start_date == "20260101"
        assert row.feed_end_date == "20261231"
        assert row.imported_at is not None
        assert row.generation is not None

    def test_stores_a_departure_time_past_midnight_as_is(
        self, settings, engine, tmp_path: Path
    ) -> None:
        """A time like 24:08:51 must survive import unchanged (see schema.py's rationale)."""
        self._prepare_engine_for_import(engine)
        archive_path = tmp_path / "gtfs.zip"
        archive_path.write_bytes(_build_gtfs_zip_bytes(stop_count=2))

        loader.import_gtfs(engine, archive_path)

        with engine.connect() as conn:
            departure_times = [
                row.departure_time
                for row in conn.execute(
                    sa.select(schema.stop_times.c.departure_time).order_by(
                        schema.stop_times.c.stop_sequence
                    )
                )
            ]
        assert departure_times == ["23:50:00", "24:08:51"]

    def test_tolerates_a_missing_feed_info_file(self, settings, engine, tmp_path: Path) -> None:
        """feed_info.txt is optional in GTFS; its absence must not raise."""
        self._prepare_engine_for_import(engine)
        archive_path = tmp_path / "gtfs.zip"
        archive_path.write_bytes(_build_gtfs_zip_bytes(include_feed_info=False))

        stats = loader.import_gtfs(engine, archive_path)

        assert stats.feed_version is None
        row = _feed_meta_row(engine)
        assert row.feed_version is None
        assert row.feed_start_date is None
        assert row.feed_end_date is None

    def test_builds_the_deferred_stop_times_index(self, settings, engine, tmp_path: Path) -> None:
        """The composite index deferred until after the bulk import must exist afterwards."""
        self._prepare_engine_for_import(engine)
        archive_path = tmp_path / "gtfs.zip"
        archive_path.write_bytes(_build_gtfs_zip_bytes())

        loader.import_gtfs(engine, archive_path)

        index_names = {index["name"] for index in sa.inspect(engine).get_indexes("stop_times")}
        assert "ix_stop_times_stop_departure" in index_names

    def test_a_second_import_replaces_rather_than_appends(
        self, settings, engine, tmp_path: Path
    ) -> None:
        """Re-importing must wipe prior rows first, per the module's DELETE-then-insert design."""
        self._prepare_engine_for_import(engine)
        first_archive = tmp_path / "gtfs_v1.zip"
        first_archive.write_bytes(_build_gtfs_zip_bytes(stop_count=2))
        loader.import_gtfs(engine, first_archive)

        second_archive = tmp_path / "gtfs_v2.zip"
        second_archive.write_bytes(_build_gtfs_zip_bytes(stop_count=1))
        stats = loader.import_gtfs(engine, second_archive)

        assert stats.row_counts["stops"] == 1
        with engine.connect() as conn:
            count_stmt = sa.select(sa.func.count()).select_from(schema.stops)
            total_stops = conn.execute(count_stmt).scalar()
        assert total_stops == 1

    def test_import_seeds_feed_meta_when_the_row_is_missing(
        self, settings, engine, tmp_path: Path
    ) -> None:
        """A missing feed_meta row must not silently swallow the imported feed metadata."""
        schema.create_core_tables(engine)  # deliberately skips _ensure_feed_meta_row()
        archive_path = tmp_path / "gtfs.zip"
        archive_path.write_bytes(_build_gtfs_zip_bytes())

        loader.import_gtfs(engine, archive_path)

        row = _feed_meta_row(engine)
        assert row is not None
        assert row.feed_version == "2026.09.18"


class TestAtomicImport:
    """Replacement never exposes partial rows or damages a previously valid dataset."""

    @pytest.mark.parametrize("failure", ["missing", "malformed", "extra_fields", "bad_time"])
    def test_invalid_archive_preserves_all_rows_and_metadata(
        self, engine, tmp_path, failure
    ) -> None:
        """Archive and row validation errors roll back the complete replacement."""
        archive = tmp_path / "gtfs.zip"
        archive.write_bytes(_build_gtfs_zip_bytes())
        loader.import_gtfs(engine, archive)
        previous = _dataset_snapshot(engine)
        payload = _build_gtfs_zip_bytes(stop_count=3)
        if failure == "missing":
            payload = _replace_zip_member(payload, "stop_times.txt", None)
        elif failure == "malformed":
            payload = _replace_zip_member(
                payload, "stops.txt", "stop_id,stop_name,stop_lat,stop_lon\nNEW,New,invalid,0\n"
            )
        elif failure == "extra_fields":
            payload = _replace_zip_member(
                payload, "stops.txt", "stop_id,stop_name\nNEW,New,unexpected\n"
            )
        else:
            payload = _replace_zip_member(
                payload,
                "stop_times.txt",
                "trip_id,stop_id,arrival_time,departure_time,stop_sequence\n"
                "B_WD_1,STOP0,24:99:00,24:99:00,1\n",
            )
        archive.write_bytes(payload)

        with pytest.raises((KeyError, ValueError)):
            loader.import_gtfs(engine, archive)

        assert _dataset_snapshot(engine) == previous
        assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1"]

    def test_mid_import_failure_preserves_dataset_and_search(
        self, engine, tmp_path, monkeypatch
    ) -> None:
        """An error after successful inserts rolls back earlier tables and metadata."""
        archive = tmp_path / "gtfs.zip"
        archive.write_bytes(_build_gtfs_zip_bytes())
        loader.import_gtfs(engine, archive)
        previous = _dataset_snapshot(engine)
        archive.write_bytes(_build_gtfs_zip_bytes(stop_count=3))
        original = loader._bulk_insert

        def fail_after_stops(bind, table, rows, mapper, **kwargs):
            """Fail after the replacement stop rows have actually been inserted."""
            count = original(bind, table, rows, mapper, **kwargs)
            if table is schema.stops:
                raise RuntimeError("injected insertion failure")
            return count

        monkeypatch.setattr(loader, "_bulk_insert", fail_after_stops)
        with pytest.raises(RuntimeError, match="injected insertion failure"):
            loader.import_gtfs(engine, archive)

        assert _dataset_snapshot(engine) == previous
        assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1"]

    def test_warm_reader_sees_old_generation_until_atomic_publication(
        self, engine, tmp_path, monkeypatch
    ) -> None:
        """A second SQLite connection reads old data during a paused replacement."""
        archive = tmp_path / "gtfs.zip"
        archive.write_bytes(_build_gtfs_zip_bytes())
        loader.import_gtfs(engine, archive)
        previous = _dataset_snapshot(engine)
        archive.write_bytes(_build_gtfs_zip_bytes(stop_count=3))
        entered = Event()
        resume = Event()
        original = loader._bulk_insert

        def pause_after_stops(bind, table, rows, mapper, **kwargs):
            """Pause with partially replaced tables still inside the writer transaction."""
            count = original(bind, table, rows, mapper, **kwargs)
            if table is schema.stops:
                entered.set()
                if not resume.wait(5):
                    raise TimeoutError("reader did not resume importer")
            return count

        monkeypatch.setattr(loader, "_bulk_insert", pause_after_stops)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(loader.import_gtfs, engine, archive)
            try:
                assert entered.wait(5)
                assert _dataset_snapshot(engine) == previous
                assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1"]
            finally:
                resume.set()
            stats = future.result(timeout=5)
        assert stats.row_counts["stops"] == 3
        assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1", "STOP2"]
        assert _feed_meta_row(engine).imported_at != previous[-1][0].imported_at
        assert _feed_meta_row(engine).generation != previous[-1][0].generation

    def test_search_setup_failure_publishes_coherent_like_fallback(
        self, engine, tmp_path, monkeypatch
    ) -> None:
        """An unavailable FTS rebuild must not leave the previous search mirror active."""
        from infotbm_mcp.db import search

        archive = tmp_path / "gtfs.zip"
        archive.write_bytes(_build_gtfs_zip_bytes())
        loader.import_gtfs(engine, archive)
        archive.write_bytes(_build_gtfs_zip_bytes(stop_count=3))

        def unavailable_fts(_bind):
            """Simulate a backend search setup error before changing the old mirror."""
            raise sa.exc.OperationalError("create FTS", {}, RuntimeError("unavailable"))

        monkeypatch.setattr(search, "_setup_sqlite_fts", unavailable_fts)
        loader.import_gtfs(engine, archive)

        assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1", "STOP2"]


class TestEnsureReady:
    """The single entry point tools call before a static query."""

    def test_up_to_date_cache_never_downloads(self, respx_mock, settings, engine) -> None:
        """The whole point of the ETag check: a matching cache must cost one HEAD, zero GET."""
        schema.create_core_tables(engine)
        with engine.begin() as conn:
            conn.execute(sa.insert(schema.feed_meta).values(id=1))
            conn.execute(
                sa.update(schema.feed_meta)
                .where(schema.feed_meta.c.id == 1)
                .values(etag="current-etag", imported_at=datetime.now(UTC))
            )
        head_route = respx_mock.head(GTFS_URL).mock(
            return_value=httpx.Response(200, headers={"ETag": "current-etag"})
        )
        get_route = respx_mock.get(GTFS_URL).mock(
            return_value=httpx.Response(200, content=_build_gtfs_zip_bytes())
        )

        result = loader.ensure_ready(engine, settings)

        assert result is None
        assert head_route.call_count == 1
        assert get_route.call_count == 0

    def test_imports_on_an_empty_database(self, respx_mock, settings, engine) -> None:
        """No prior import: ensure_ready must download, import, and record the new ETag."""
        respx_mock.head(GTFS_URL).mock(
            return_value=httpx.Response(200, headers={"ETag": "fresh-etag"})
        )
        get_route = respx_mock.get(GTFS_URL).mock(
            return_value=httpx.Response(200, content=_build_gtfs_zip_bytes())
        )

        stats = loader.ensure_ready(engine, settings)

        assert stats is not None
        assert stats.row_counts["stops"] == 2
        assert get_route.call_count == 1
        row = _feed_meta_row(engine)
        assert row.etag == "fresh-etag"
        assert row.imported_at is not None
        assert row.build_started_at is None
        assert row.build_pid is None
        assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1"]

    def test_failed_refresh_preserves_old_etag_and_releases_owned_lock(
        self, respx_mock, settings, engine, tmp_path, monkeypatch
    ) -> None:
        """A refresh failure keeps rows/version metadata and permits an immediate retry."""
        archive = tmp_path / "old.zip"
        archive.write_bytes(_build_gtfs_zip_bytes())
        loader.import_gtfs(engine, archive)
        with engine.begin() as conn:
            conn.execute(sa.update(schema.feed_meta).values(etag="old-etag"))
        previous = _dataset_snapshot(engine)
        respx_mock.head(GTFS_URL).mock(
            return_value=httpx.Response(200, headers={"ETag": "new-etag"})
        )
        respx_mock.get(GTFS_URL).mock(
            return_value=httpx.Response(200, content=_build_gtfs_zip_bytes(stop_count=3))
        )
        original = loader._bulk_insert

        def interrupted_insert(bind, table, rows, mapper, **kwargs):
            """Fail inside the replacement after some SQL has succeeded."""
            count = original(bind, table, rows, mapper, **kwargs)
            if table is schema.stops:
                raise RuntimeError("interrupted refresh")
            return count

        monkeypatch.setattr(loader, "_bulk_insert", interrupted_insert)
        with pytest.raises(RuntimeError, match="interrupted refresh"):
            loader.ensure_ready(engine, settings)
        assert _dataset_snapshot(engine) == previous

    def test_etag_and_lock_are_published_with_rows(
        self, respx_mock, settings, engine, tmp_path, monkeypatch
    ) -> None:
        """A paused successful refresh keeps old ETag until the new rows commit."""
        archive = tmp_path / "old.zip"
        archive.write_bytes(_build_gtfs_zip_bytes())
        loader.import_gtfs(engine, archive)
        with engine.begin() as conn:
            conn.execute(sa.update(schema.feed_meta).values(etag="old-etag"))
        respx_mock.head(GTFS_URL).mock(
            return_value=httpx.Response(200, headers={"ETag": "new-etag"})
        )
        respx_mock.get(GTFS_URL).mock(
            return_value=httpx.Response(200, content=_build_gtfs_zip_bytes(stop_count=3))
        )
        entered = Event()
        resume = Event()
        original = loader._bulk_insert

        def pause_after_stops(bind, table, rows, mapper, **kwargs):
            """Hold replacement SQL uncommitted while inspecting published metadata."""
            count = original(bind, table, rows, mapper, **kwargs)
            if table is schema.stops:
                entered.set()
                if not resume.wait(5):
                    raise TimeoutError("metadata reader did not resume import")
            return count

        monkeypatch.setattr(loader, "_bulk_insert", pause_after_stops)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(loader.ensure_ready, engine, settings)
            try:
                assert entered.wait(5)
                row = _feed_meta_row(engine)
                assert row.etag == "old-etag"
                assert row.build_pid is not None
                assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1"]
            finally:
                resume.set()
            assert future.result(timeout=5).row_counts["stops"] == 3
        row = _feed_meta_row(engine)
        assert row.etag == "new-etag"
        assert row.build_pid is None
        assert row.build_started_at is None
        assert search_stops_by_name(engine, "Stop") == ["STOP0", "STOP1", "STOP2"]

    def test_reimports_when_the_remote_etag_has_changed(self, respx_mock, settings, engine) -> None:
        """A stale ETag must trigger exactly one fresh download and import."""
        schema.create_core_tables(engine)
        with engine.begin() as conn:
            conn.execute(sa.insert(schema.feed_meta).values(id=1))
            conn.execute(
                sa.update(schema.feed_meta)
                .where(schema.feed_meta.c.id == 1)
                .values(etag="old-etag", imported_at=datetime.now(UTC) - timedelta(days=1))
            )
        respx_mock.head(GTFS_URL).mock(
            return_value=httpx.Response(200, headers={"ETag": "new-etag"})
        )
        get_route = respx_mock.get(GTFS_URL).mock(
            return_value=httpx.Response(200, content=_build_gtfs_zip_bytes(stop_count=1))
        )

        stats = loader.ensure_ready(engine, settings)

        assert stats is not None
        assert get_route.call_count == 1
        row = _feed_meta_row(engine)
        assert row.etag == "new-etag"


class TestBuildLock:
    """The cross-instance build lock (conditional UPDATE protocol on feed_meta).

    Only what a single process can honestly exercise is covered here: the
    lock's state transitions (acquire, contend, go stale, release) and
    ensure_ready's reaction to finding it already held. Whether two real,
    separate OS processes actually serialize on it is a property of
    PostgreSQL/MySQL row locking under the shared UPDATE statement, not of
    this Python code, and is not something a single pytest process can prove
    without simulating another process's timing by hand (see
    test_ensure_ready_waits_then_returns_without_importing below, which does
    exactly that for the one interaction ensure_ready has with the lock).
    """

    def _prepare_feed_meta(self, engine: sa.engine.Engine) -> None:
        """Create the schema and the single feed_meta row, with no lock held yet."""
        schema.create_core_tables(engine)
        loader._ensure_feed_meta_row(engine)

    def test_acquire_succeeds_when_no_lock_is_held(self, engine) -> None:
        """An unlocked feed_meta row must be claimable."""
        self._prepare_feed_meta(engine)

        assert loader._try_acquire_lock(engine, pid=111, now=datetime.now(UTC)) is True

    def test_second_acquire_fails_while_the_first_lock_is_fresh(self, engine) -> None:
        """A second process must not win the lock while the first one still holds it."""
        self._prepare_feed_meta(engine)
        now = datetime.now(UTC)
        assert loader._try_acquire_lock(engine, pid=111, now=now) is True

        assert loader._try_acquire_lock(engine, pid=222, now=now) is False

    def test_stale_lock_is_reclaimable(self, engine) -> None:
        """A lock older than LOCK_STALE_AFTER (a crashed importer) must be reclaimable."""
        self._prepare_feed_meta(engine)
        stale_start = datetime.now(UTC) - loader.LOCK_STALE_AFTER - timedelta(seconds=1)
        assert loader._try_acquire_lock(engine, pid=111, now=stale_start) is True

        assert loader._try_acquire_lock(engine, pid=222, now=datetime.now(UTC)) is True

    def test_previous_owner_cannot_release_reclaimed_lock(self, engine) -> None:
        """Exception cleanup must not clear a lock that another owner reclaimed."""
        self._prepare_feed_meta(engine)
        old = datetime.now(UTC) - loader.LOCK_STALE_AFTER - timedelta(seconds=1)
        current = datetime.now(UTC)
        assert loader._try_acquire_lock(engine, pid=111, now=old)
        assert loader._try_acquire_lock(engine, pid=222, now=current)

        loader._release_lock(engine, pid=111, started_at=old)

        assert _feed_meta_row(engine).build_pid == 222
        assert not loader._try_acquire_lock(engine, pid=333, now=current)

    def test_pid_reuse_cannot_release_newer_lock(self, engine) -> None:
        """Timestamp ownership protects instances on different hosts sharing a PID."""
        self._prepare_feed_meta(engine)
        old = datetime.now(UTC) - loader.LOCK_STALE_AFTER - timedelta(seconds=1)
        current = datetime.now(UTC)
        assert loader._try_acquire_lock(engine, pid=111, now=old)
        assert loader._try_acquire_lock(engine, pid=111, now=current)

        loader._release_lock(engine, pid=111, started_at=old)

        assert _feed_meta_row(engine).build_started_at == current.replace(tzinfo=None)

    def test_lost_owner_cannot_replace_dataset(self, engine, tmp_path) -> None:
        """A stale importer must prove ownership before performing replacement SQL."""
        archive = tmp_path / "gtfs.zip"
        archive.write_bytes(_build_gtfs_zip_bytes())
        loader.import_gtfs(engine, archive)
        previous = _dataset_snapshot(engine)
        current = datetime.now(UTC)
        assert loader._try_acquire_lock(engine, pid=222, now=current)
        archive.write_bytes(_build_gtfs_zip_bytes(stop_count=3))

        with pytest.raises(RuntimeError, match="lock ownership was lost"):
            loader.import_gtfs(
                engine, archive, etag="obsolete", lock_owner=(111, current - timedelta(hours=1))
            )

        assert _dataset_snapshot(engine)[:-1] == previous[:-1]
        assert _feed_meta_row(engine).build_pid == 222

    def test_release_lock_allows_immediate_reacquisition(self, engine) -> None:
        """Releasing the lock must clear it well enough for a fresh acquire to succeed."""
        self._prepare_feed_meta(engine)
        now = datetime.now(UTC)
        loader._try_acquire_lock(engine, pid=111, now=now)

        loader._release_lock(engine, pid=111, started_at=now)

        assert loader._try_acquire_lock(engine, pid=222, now=datetime.now(UTC)) is True

    def test_wait_for_lock_release_returns_true_once_the_lock_clears(
        self, engine, monkeypatch
    ) -> None:
        """Polling must stop and report success as soon as the lock is released.

        ``time.sleep`` is monkeypatched to release the lock as its side
        effect, standing in for a concurrent process finishing its import
        between two polls, without an actual second process or a real sleep.
        """
        self._prepare_feed_meta(engine)
        loader._try_acquire_lock(engine, pid=111, now=datetime.now(UTC))

        def _release_during_sleep(_seconds: float) -> None:
            """Simulate the existing owner releasing its own lock."""
            loader._release_lock(engine, pid=111)

        monkeypatch.setattr(loader.time, "sleep", _release_during_sleep)

        assert loader._wait_for_lock_release(engine) is True

    def test_wait_for_lock_release_times_out_when_the_lock_never_clears(
        self, engine, monkeypatch
    ) -> None:
        """A lock that never clears must report failure, not hang forever."""
        self._prepare_feed_meta(engine)
        loader._try_acquire_lock(engine, pid=111, now=datetime.now(UTC))
        monkeypatch.setattr(loader, "_LOCK_WAIT_TIMEOUT", timedelta(seconds=0))

        assert loader._wait_for_lock_release(engine) is False

    def test_ensure_ready_waits_then_returns_without_importing(
        self, respx_mock, settings, engine, monkeypatch
    ) -> None:
        """The losing side of a race must not download or import anything.

        Simulates another process already holding a fresh lock when
        ensure_ready runs against an empty database (which would otherwise
        need an import). ``time.sleep`` is monkeypatched, as above, to
        release that lock, standing in for the other process finishing.
        """
        self._prepare_feed_meta(engine)
        loader._try_acquire_lock(engine, pid=999, now=datetime.now(UTC))

        def _release_during_sleep(_seconds: float) -> None:
            """Simulate the competing owner finishing its import."""
            loader._release_lock(engine, pid=999)

        monkeypatch.setattr(loader.time, "sleep", _release_during_sleep)
        monkeypatch.setattr(
            loader,
            "download_gtfs",
            lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not download")),
        )

        result = loader.ensure_ready(engine, settings)

        assert result is None

    def test_losing_the_lock_leaves_the_cache_unverified(
        self, settings, engine, monkeypatch
    ) -> None:
        """A loser may see a half-built cache, so the server must recheck it soon."""
        self._prepare_feed_meta(engine)
        loader._try_acquire_lock(engine, pid=999, now=datetime.now(UTC))

        def stale_but_verified(engine, settings) -> bool:
            loader.freshness_verified = True
            return True

        monkeypatch.setattr(loader, "freshness_verified", True)
        monkeypatch.setattr(loader, "needs_import", stale_but_verified)
        monkeypatch.setattr(loader, "_wait_for_lock_release", lambda engine: False)

        assert loader.ensure_ready(engine, settings) is None
        assert loader.freshness_verified is False
