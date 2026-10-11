"""Download, chunked import and lazy refresh of the GTFS static feed.

The Mecatran endpoint always answers ``200 OK`` and ignores conditional GET
headers (``If-None-Match`` is not honoured), so freshness is checked with a
cheap ``HEAD`` request (about 0.3s) compared against the ``ETag`` stored in
``feed_meta``, never with a conditional ``GET``.

Every table is loaded through the same generic, chunked ``executemany`` path
(see :func:`_bulk_insert`): one CSV file streamed straight out of the ZIP
member, mapped row by row into the table's column types, and flushed in fixed
-size batches. This is a deliberate simplification: a single code path for
SQLite, PostgreSQL and MySQL is worth more than the extra throughput of a
driver-specific bulk-copy mechanism (SQLite's ``executemany``, Postgres'
``COPY``, MySQL's ``LOAD DATA``) for a feed this size (~2M rows total).

Nothing is ever decompressed to disk and no CSV file is loaded whole into
memory: :func:`_iter_csv_rows` opens one ZIP member as a streamed, text-wrapped
file object and hands rows to :class:`csv.DictReader` lazily.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import time
import zipfile
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from infotbm_mcp.config import MECATRAN_BASE, Settings
from infotbm_mcp.db import schema
from infotbm_mcp.db.search import normalize_name, setup_search

logger = logging.getLogger("infotbm_mcp.db.loader")

#: Mecatran's static GTFS endpoint for the Bordeaux network, apiKey appended by callers.
GTFS_URL = f"{MECATRAN_BASE}/gtfsfeed/static/bordeaux"
#: Rows accumulated in memory before each executemany() flush.
_CHUNK_SIZE = 5_000
#: A build lock older than this is considered abandoned (crashed importer) and reclaimable.
LOCK_STALE_AFTER = timedelta(minutes=10)
#: How long a losing process waits for the lock holder to finish before giving up.
_LOCK_WAIT_TIMEOUT = timedelta(seconds=60)
#: Delay between polls while waiting for a concurrent import to finish.
_LOCK_POLL_INTERVAL = 1.0

#: Whether the last :func:`ensure_ready` call can vouch for the cache. False
#: after an unreachable Mecatran, where the cache was trusted blind, and after
#: losing the build lock to another instance, whose import may still be half
#: done: the server reads this to retry soon instead of trusting the cache for
#: a whole ``gtfs_check_interval``.
freshness_verified = True
# A Mecatran that answers HEAD without an ETag does so on every check; one
# warning per process says it, a warning per check would only be noise.
_warned_missing_etag = False


@dataclass
class ImportStats:
    """Summary of a completed GTFS static import.

    Attributes
    ----------
    row_counts : dict[str, int]
        Number of rows inserted, keyed by table name.
    duration_seconds : float
        Wall-clock time spent importing (parsing and inserting), download
        time excluded.
    feed_version : str or None
        Feed version string read from ``feed_info.txt``, when present.
    """

    row_counts: dict[str, int] = field(default_factory=dict)
    duration_seconds: float = 0.0
    feed_version: str | None = None


def download_gtfs(settings: Settings) -> Path:
    """Stream the GTFS static ZIP to :attr:`Settings.gtfs_archive`.

    The archive is written to a temporary path first and atomically renamed
    into place afterwards, so a crash or a network failure mid-download never
    leaves a truncated ``gtfs.zip`` that a later run would mistake for good.

    Parameters
    ----------
    settings : infotbm_mcp.config.Settings
        Runtime configuration; provides the API key and the destination path.

    Returns
    -------
    pathlib.Path
        Path to the downloaded archive, equal to ``settings.gtfs_archive``.

    Raises
    ------
    httpx.HTTPError
        If the download fails or Mecatran returns a non-2xx status.
    """
    url = f"{GTFS_URL}?apiKey={settings.api_key}"
    destination = settings.gtfs_archive
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + ".part")

    logger.info("Downloading GTFS static feed from Mecatran to %s", destination)
    try:
        with httpx.Client(timeout=settings.http_timeout) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                with partial.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        handle.write(chunk)
    except httpx.HTTPError as exc:
        partial.unlink(missing_ok=True)
        request = httpx.Request("GET", GTFS_URL)
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            raise httpx.HTTPStatusError(
                f"GTFS download failed (HTTP {status})",
                request=request,
                response=httpx.Response(status, request=request),
            ) from None
        raise type(exc)(
            f"GTFS download failed ({type(exc).__name__})", request=request
        ) from None

    partial.replace(destination)
    logger.info("Downloaded %.1f MiB", destination.stat().st_size / (1024 * 1024))
    return destination


def _head_etag(settings: Settings) -> tuple[bool, str | None]:
    """Send the ``HEAD`` request and tell an outage from a missing header.

    Parameters
    ----------
    settings : infotbm_mcp.config.Settings
        Runtime configuration; provides the API key.

    Returns
    -------
    tuple of (bool, str or None)
        Whether Mecatran answered with a 2xx status, and the ``ETag`` with
        surrounding quotes stripped (``None`` when absent or unreachable).
    """
    url = f"{GTFS_URL}?apiKey={settings.api_key}"
    try:
        with httpx.Client(timeout=settings.http_timeout) as client:
            response = client.head(url)
            response.raise_for_status()
    except httpx.HTTPError as exc:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        logger.warning(
            "GTFS freshness check failed (%s, status=%s)", type(exc).__name__, status
        )
        return False, None

    etag = response.headers.get("etag")
    return True, (etag.strip('"') if etag else None)


def remote_etag(settings: Settings) -> str | None:
    """Fetch the current ``ETag`` of the GTFS feed via ``HEAD``.

    Mecatran ignores ``If-None-Match`` and always answers ``200`` to a
    conditional ``GET``, so freshness must be checked out-of-band with this
    cheap ``HEAD`` request instead.

    Parameters
    ----------
    settings : infotbm_mcp.config.Settings
        Runtime configuration; provides the API key.

    Returns
    -------
    str or None
        The remote ``ETag`` with surrounding quotes stripped, or ``None`` if
        Mecatran could not be reached or sent no ``ETag`` header. A ``None``
        is not fatal: callers treat it as "cannot tell, assume unchanged"
        rather than forcing a re-download.
    """
    return _head_etag(settings)[1]


def needs_import(engine: Engine, settings: Settings) -> bool:
    """Decide whether the local cache must be (re)imported.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database holding (or about to hold) the GTFS cache.
    settings : infotbm_mcp.config.Settings
        Runtime configuration; provides the API key used to query Mecatran.

    Returns
    -------
    bool
        ``True`` when there is no prior successful import, or when the
        remote ``ETag`` differs from the one stored in ``feed_meta``.
        ``False`` when the stored data already matches the remote feed, or
        when Mecatran cannot be reached at all (in which case the existing
        cache, if any, is trusted rather than forcing a failing download).
        That last case also sets :data:`freshness_verified` to False. A
        Mecatran that answers without an ``ETag`` counts as verified: it was
        reachable, and asking again a minute later would get the same
        non-answer, so there is nothing to gain from a short retry.
    """
    schema.create_core_tables(engine)
    _ensure_feed_meta_row(engine)

    with engine.connect() as conn:
        row = conn.execute(
            sa.select(schema.feed_meta.c.etag, schema.feed_meta.c.imported_at).where(
                schema.feed_meta.c.id == 1
            )
        ).first()

    global freshness_verified, _warned_missing_etag
    if row is None or row.imported_at is None:
        freshness_verified = True
        return True

    reachable, remote = _head_etag(settings)
    freshness_verified = reachable
    if not reachable:
        return False
    if remote is None:
        if not _warned_missing_etag:
            logger.warning(
                "Mecatran answered HEAD without an ETag; the GTFS cache cannot "
                "be checked for updates and is kept as is"
            )
            _warned_missing_etag = True
        return False
    return row.etag != remote


def ensure_ready(engine: Engine, settings: Settings, force: bool = False) -> ImportStats | None:
    """Lazily make sure the local GTFS cache is present and current.

    This is the single entry point MCP tools call before running a static
    query: it downloads and imports the feed only when needed (missing cache,
    stale ``ETag``, or `force`), and otherwise returns immediately.

    When several server instances share one PostgreSQL/MySQL database, only
    one of them performs the import; the others wait briefly for it to
    finish (see the build lock protocol documented on
    :mod:`infotbm_mcp.db.schema`) and then return without importing.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database.
    settings : infotbm_mcp.config.Settings
        Runtime configuration.
    force : bool, default False
        Import unconditionally, bypassing the ``ETag`` freshness check.

    Returns
    -------
    ImportStats or None
        Statistics of the import that was just performed, or ``None`` when
        no import was needed (or this process lost the build-lock race and
        another instance handled it).
    """
    schema.create_core_tables(engine)
    _ensure_feed_meta_row(engine)

    if not force and not needs_import(engine, settings):
        return None

    pid = os.getpid()
    now = datetime.now(UTC)
    if not _try_acquire_lock(engine, pid, now):
        # Whichever way the wait ends, this process did not see the import
        # complete through its own eyes: on a timeout the tables may be half
        # rebuilt. Flag it so the server rechecks in a minute, not an hour.
        global freshness_verified
        freshness_verified = False
        logger.info("Another process is already importing the GTFS feed; waiting for it")
        if _wait_for_lock_release(engine):
            logger.info("Concurrent GTFS import finished; nothing more to do here")
        else:
            logger.warning(
                "Timed out waiting for the concurrent GTFS import; "
                "continuing without importing in this process"
            )
        return None

    try:
        # Captured before the download starts: the feed content and its ETag
        # are assumed stable for the few seconds the download takes.
        etag = remote_etag(settings)
        archive_path = download_gtfs(settings)
        stats = import_gtfs(engine, archive_path, etag=etag, lock_owner=(pid, now))
        return stats
    except Exception:
        _release_lock(engine, pid=pid, started_at=now)
        raise


def import_gtfs(
    engine: Engine,
    archive_path: Path,
    *,
    etag: str | None = None,
    lock_owner: tuple[int, datetime] | None = None,
) -> ImportStats:
    """Import the GTFS static feed from a local ZIP archive.

    Validate required members before replacement, then publish rows, feed
    metadata and the SQLite search mirror in one transaction. A failed import
    leaves the previous complete dataset intact. MySQL index DDL runs before
    replacement because it implicitly commits transactions.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database. Its schema is created first if missing.
    archive_path : pathlib.Path
        Local path to the downloaded GTFS ZIP, as returned by
        :func:`download_gtfs`.
    etag : str or None, optional
        Remote version to publish when called by the build-lock owner.
    lock_owner : tuple of (int, datetime.datetime) or None, optional
        Exact lock identity. Publication fails if ownership was lost.

    Returns
    -------
    ImportStats
        Row counts per table and the total import duration. ``feed_version``
        is filled from ``feed_info.txt`` when the archive publishes one.

    Raises
    ------
    KeyError
        If the archive is missing a required GTFS file (``stops.txt``,
        ``routes.txt``, ...).
    """
    started = time.monotonic()
    stats = ImportStats()
    with zipfile.ZipFile(archive_path) as archive:
        tables = (
            (schema.agency, _map_agency),
            (schema.routes, _map_route),
            (schema.calendar, _map_calendar),
            (schema.calendar_dates, _map_calendar_date),
            (schema.stops, _map_stop),
            (schema.trips, _map_trip),
            (schema.stop_times, _map_stop_time),
        )
        missing = {f"{table.name}.txt" for table, _ in tables} - set(archive.namelist())
        if missing:
            raise KeyError(f"Missing required GTFS members: {', '.join(sorted(missing))}")
        feed_version, feed_start, feed_end = _read_feed_info(archive)
        schema.create_core_tables(engine)
        _ensure_feed_meta_row(engine)
        if engine.dialect.name == "mysql":
            schema.create_indexes(engine)
            setup_search(engine)

        with engine.begin() as conn:
            if lock_owner is not None:
                pid, lock_started = lock_owner
                if engine.dialect.name == "mysql":
                    lock_started = lock_started.replace(microsecond=0)
                # This conditional write also holds the singleton row lock
                # until commit, preventing stale takeover during replacement.
                owned = conn.execute(
                    sa.update(schema.feed_meta)
                    .where(schema.feed_meta.c.id == 1)
                    .where(schema.feed_meta.c.build_pid == pid)
                    .where(schema.feed_meta.c.build_started_at == lock_started)
                    .values(build_pid=pid)
                )
                if owned.rowcount != 1:
                    raise RuntimeError("GTFS build lock ownership was lost")
            for table, _ in tables:
                conn.execute(table.delete())
            for table, mapper in tables:
                stats.row_counts[table.name] = _bulk_insert(
                    conn, table, _iter_csv_rows(archive, f"{table.name}.txt"), mapper
                )
            if engine.dialect.name != "mysql":
                schema.create_indexes(conn)
                setup_search(conn)
            values = {
                "feed_version": feed_version,
                "feed_start_date": feed_start,
                "feed_end_date": feed_end,
                "imported_at": datetime.now(UTC),
                "generation": str(uuid4()),
            }
            if lock_owner is not None:
                values.update(etag=etag, build_started_at=None, build_pid=None)
            conn.execute(
                sa.update(schema.feed_meta).where(schema.feed_meta.c.id == 1).values(**values)
            )

    stats.feed_version = feed_version
    stats.duration_seconds = time.monotonic() - started
    logger.info(
        "GTFS import complete in %.1fs: %s",
        stats.duration_seconds,
        ", ".join(f"{table}={count}" for table, count in stats.row_counts.items()),
    )
    return stats


def _iter_csv_rows(archive: zipfile.ZipFile, filename: str):
    """Stream one CSV member of a GTFS ZIP as dict rows.

    Neither the ZIP member nor the CSV file is ever fully materialised: the
    member is opened as a binary stream, wrapped as text, and handed row by
    row to :class:`csv.DictReader`.

    Parameters
    ----------
    archive : zipfile.ZipFile
        Open GTFS archive.
    filename : str
        Member name inside the archive, for example ``"stops.txt"``.

    Yields
    ------
    dict[str, str]
        One CSV row, keyed by header name.
    """
    with archive.open(filename) as raw:
        # utf-8-sig transparently strips a leading BOM, which some GTFS
        # producers (Mecatran included, on some files) prepend.
        text_stream = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        reader = csv.DictReader(text_stream, strict=True)
        if not reader.fieldnames or len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise ValueError(f"Invalid GTFS CSV header in {filename}")
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"Invalid GTFS CSV row in {filename}, line {reader.line_num}")
            yield row


def _bulk_insert(
    engine: Engine | Connection,
    table: sa.Table,
    rows: Any,
    row_mapper: Any,
    chunk_size: int = _CHUNK_SIZE,
) -> int:
    """Insert rows into a table via chunked, generic ``executemany``.

    This is the one insertion path used for every table on every supported
    engine: no driver-specific bulk-load mechanism, by design (see the
    module docstring for the rationale).

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine or sqlalchemy.engine.Connection
        Database, or the shared replacement transaction's connection.
    table : sqlalchemy.Table
        Destination table.
    rows : Iterable[dict[str, str]]
        Raw CSV rows, as produced by :func:`_iter_csv_rows`.
    row_mapper : Callable[[dict[str, str]], dict[str, Any] | None]
        Converts one raw CSV row into a dict of column values ready for
        insertion, or returns ``None`` to skip the row.
    chunk_size : int, default 5000
        Number of mapped rows accumulated before each ``executemany`` flush.

    Returns
    -------
    int
        Total number of rows inserted.
    """
    statement = sa.insert(table)
    required_columns = tuple(
        column.name
        for column in table.columns
        if not column.nullable
        and column.default is None
        and column.server_default is None
        and not (
            column.primary_key
            and column.autoincrement in (True, "auto")
            and isinstance(column.type, sa.Integer)
        )
    )
    buffer: list[dict[str, Any]] = []
    total = 0
    with (engine.begin() if isinstance(engine, Engine) else nullcontext(engine)) as conn:
        for raw_row in rows:
            mapped = row_mapper(raw_row)
            if mapped is None:
                continue
            for column in required_columns:
                if mapped.get(column) in (None, ""):
                    raise ValueError(f"Missing required GTFS value: {table.name}.{column}")
            buffer.append(mapped)
            if len(buffer) >= chunk_size:
                conn.execute(statement, buffer)
                total += len(buffer)
                buffer.clear()
        if buffer:
            conn.execute(statement, buffer)
            total += len(buffer)
    return total


def _blank_to_none(value: str | None) -> str | None:
    """Turn an empty CSV field into ``None`` instead of an empty string.

    Parameters
    ----------
    value : str or None
        Raw CSV field value.

    Returns
    -------
    str or None
        ``None`` when `value` is missing or empty, `value` unchanged
        otherwise.
    """
    return value if value else None


def _map_agency(row: dict[str, str]) -> dict[str, Any]:
    """Map one ``agency.txt`` row to ``agency`` table columns.

    Parameters
    ----------
    row : dict[str, str]
        Raw CSV row.

    Returns
    -------
    dict[str, Any]
        Column values ready for insertion.
    """
    return {
        "agency_id": row["agency_id"],
        "agency_name": row["agency_name"],
        "agency_url": _blank_to_none(row.get("agency_url")),
        "agency_timezone": _blank_to_none(row.get("agency_timezone")),
    }


def _map_route(row: dict[str, str]) -> dict[str, Any]:
    """Map one ``routes.txt`` row to ``routes`` table columns.

    Parameters
    ----------
    row : dict[str, str]
        Raw CSV row.

    Returns
    -------
    dict[str, Any]
        Column values ready for insertion.
    """
    return {
        "route_id": row["route_id"],
        "agency_id": _blank_to_none(row.get("agency_id")),
        "route_short_name": _blank_to_none(row.get("route_short_name")),
        "route_long_name": _blank_to_none(row.get("route_long_name")),
        "route_type": int(row["route_type"]),
        "route_color": _blank_to_none(row.get("route_color")),
    }


def _map_calendar(row: dict[str, str]) -> dict[str, Any]:
    """Map one ``calendar.txt`` row to ``calendar`` table columns.

    Parameters
    ----------
    row : dict[str, str]
        Raw CSV row.

    Returns
    -------
    dict[str, Any]
        Column values ready for insertion.
    """
    return {
        "service_id": row["service_id"],
        "monday": int(row["monday"]),
        "tuesday": int(row["tuesday"]),
        "wednesday": int(row["wednesday"]),
        "thursday": int(row["thursday"]),
        "friday": int(row["friday"]),
        "saturday": int(row["saturday"]),
        "sunday": int(row["sunday"]),
        "start_date": row["start_date"],
        "end_date": row["end_date"],
    }


def _map_calendar_date(row: dict[str, str]) -> dict[str, Any]:
    """Map one ``calendar_dates.txt`` row to ``calendar_dates`` table columns.

    Parameters
    ----------
    row : dict[str, str]
        Raw CSV row.

    Returns
    -------
    dict[str, Any]
        Column values ready for insertion.
    """
    return {
        "service_id": row["service_id"],
        "date": row["date"],
        "exception_type": int(row["exception_type"]),
    }


def _map_stop(row: dict[str, str]) -> dict[str, Any]:
    """Map one ``stops.txt`` row to ``stops`` table columns.

    Also computes ``name_normalized`` here, once, at import time, so every
    search strategy in :mod:`infotbm_mcp.db.search` can rely on it being
    already present instead of normalising at query time.

    Parameters
    ----------
    row : dict[str, str]
        Raw CSV row.

    Returns
    -------
    dict[str, Any]
        Column values ready for insertion.
    """
    lat = row.get("stop_lat")
    lon = row.get("stop_lon")
    location_type = row.get("location_type")
    return {
        "stop_id": row["stop_id"],
        "stop_code": _blank_to_none(row.get("stop_code")),
        "stop_name": row["stop_name"],
        "name_normalized": normalize_name(row["stop_name"]),
        "stop_lat": float(lat) if lat else None,
        "stop_lon": float(lon) if lon else None,
        "location_type": int(location_type) if location_type else 0,
        "parent_station": _blank_to_none(row.get("parent_station")),
    }


def _map_trip(row: dict[str, str]) -> dict[str, Any]:
    """Map one ``trips.txt`` row to ``trips`` table columns.

    Parameters
    ----------
    row : dict[str, str]
        Raw CSV row.

    Returns
    -------
    dict[str, Any]
        Column values ready for insertion.
    """
    direction = row.get("direction_id")
    return {
        "trip_id": row["trip_id"],
        "route_id": row["route_id"],
        "service_id": row["service_id"],
        "trip_headsign": _blank_to_none(row.get("trip_headsign")),
        "direction_id": int(direction) if direction else None,
    }


def _map_stop_time(row: dict[str, str]) -> dict[str, Any]:
    """Map one ``stop_times.txt`` row to ``stop_times`` table columns.

    ``arrival_time`` and ``departure_time`` are kept as-is: they are already
    zero-padded ``HH:MM:SS`` text, possibly exceeding ``24:00:00`` for night
    service, and that representation sorts correctly as plain text (see the
    module docstring of :mod:`infotbm_mcp.db.schema`).

    Parameters
    ----------
    row : dict[str, str]
        Raw CSV row.

    Returns
    -------
    dict[str, Any]
        Column values ready for insertion.
    """
    for field_name in ("arrival_time", "departure_time"):
        value = row[field_name]
        parts = value.split(":")
        if (
            len(parts) != 3
            or any(len(part) != 2 or not part.isascii() or not part.isdigit() for part in parts)
            or int(parts[1]) > 59
            or int(parts[2]) > 59
        ):
            raise ValueError(f"Invalid GTFS {field_name}")
    if int(row["stop_sequence"]) < 0:
        raise ValueError("GTFS stop_sequence must be nonnegative")
    return {
        "trip_id": row["trip_id"],
        "stop_id": row["stop_id"],
        "arrival_time": row["arrival_time"],
        "departure_time": row["departure_time"],
        "stop_sequence": int(row["stop_sequence"]),
    }


def _read_feed_info(archive: zipfile.ZipFile) -> tuple[str | None, str | None, str | None]:
    """Read the feed version and validity dates from ``feed_info.txt``.

    ``feed_info.txt`` is optional in the GTFS specification, so its absence
    is tolerated.

    Parameters
    ----------
    archive : zipfile.ZipFile
        Open GTFS archive.

    Returns
    -------
    tuple[str or None, str or None, str or None]
        ``(feed_version, feed_start_date, feed_end_date)``, each ``None``
        when the file is missing or empty.
    """
    if "feed_info.txt" not in archive.namelist():
        return None, None, None
    rows = list(_iter_csv_rows(archive, "feed_info.txt"))
    if not rows:
        return None, None, None
    row = rows[0]
    return (
        _blank_to_none(row.get("feed_version")),
        _blank_to_none(row.get("feed_start_date")),
        _blank_to_none(row.get("feed_end_date")),
    )


def _ensure_feed_meta_row(engine: Engine) -> None:
    """Make sure the single ``feed_meta`` row (``id == 1``) exists.

    Uses an insert-and-ignore-the-conflict approach rather than an
    engine-specific "upsert" statement (``ON CONFLICT`` / ``ON DUPLICATE
    KEY``), keeping this portable across SQLite, PostgreSQL and MySQL with
    one code path.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database.
    """
    try:
        with engine.begin() as conn:
            conn.execute(sa.insert(schema.feed_meta).values(id=1))
    except sa.exc.IntegrityError:
        # Another process (or a previous run) already created the row; the
        # row itself, not who created it, is what callers need.
        pass


def _try_acquire_lock(engine: Engine, pid: int, now: datetime) -> bool:
    """Attempt to claim the cross-instance build lock.

    Implements the conditional-``UPDATE`` protocol documented on
    :mod:`infotbm_mcp.db.schema`: the lock is won if and only if this
    ``UPDATE`` matches (and therefore affects) exactly one row.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database.
    pid : int
        Current process id, recorded for observability.
    now : datetime.datetime
        Current UTC time, recorded as the lock's start time.

    Returns
    -------
    bool
        ``True`` if the lock was acquired, ``False`` if another process
        already holds a non-stale lock.
    """
    stale_before = now - LOCK_STALE_AFTER
    # MySQL's generic DATETIME schema stores seconds, so use the same precision
    # in acquisition and owner comparisons instead of assuming microseconds.
    if engine.dialect.name == "mysql":
        now = now.replace(microsecond=0)
    with engine.begin() as conn:
        result = conn.execute(
            sa.update(schema.feed_meta)
            .where(schema.feed_meta.c.id == 1)
            .where(
                sa.or_(
                    schema.feed_meta.c.build_started_at.is_(None),
                    schema.feed_meta.c.build_started_at < stale_before,
                )
            )
            .values(build_started_at=now, build_pid=pid)
        )
    return result.rowcount == 1


def _release_lock(
    engine: Engine, pid: int | None = None, started_at: datetime | None = None
) -> None:
    """Clear a build lock only when its recorded owner still matches.

    Called from the exception handler in :func:`ensure_ready` so a failed
    import does not wedge the lock for the full
    :data:`LOCK_STALE_AFTER` duration.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database.
    pid : int or None, optional
        Owner process, defaulting to the current process for legacy callers.
    started_at : datetime.datetime or None, optional
        Exact acquisition timestamp, protecting against a reclaimed lock
        with the same PID on another host.
    """
    with engine.begin() as conn:
        statement = (
            sa.update(schema.feed_meta)
            .where(schema.feed_meta.c.id == 1)
            .where(schema.feed_meta.c.build_pid == (os.getpid() if pid is None else pid))
            .values(build_started_at=None, build_pid=None)
        )
        if started_at is not None:
            if engine.dialect.name == "mysql":
                started_at = started_at.replace(microsecond=0)
            statement = statement.where(schema.feed_meta.c.build_started_at == started_at)
        conn.execute(statement)


def _wait_for_lock_release(engine: Engine) -> bool:
    """Poll until the build lock is released or a timeout is reached.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database.

    Returns
    -------
    bool
        ``True`` if the lock was released within
        :data:`_LOCK_WAIT_TIMEOUT`, ``False`` on timeout.
    """
    deadline = time.monotonic() + _LOCK_WAIT_TIMEOUT.total_seconds()
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            row = conn.execute(
                sa.select(schema.feed_meta.c.build_started_at).where(schema.feed_meta.c.id == 1)
            ).first()
        if row is None or row.build_started_at is None:
            return True
        time.sleep(_LOCK_POLL_INTERVAL)
    return False
