"""Portable SQLAlchemy Core schema for the GTFS static cache.

Only the columns actually consumed by the query layer
(:mod:`infotbm_mcp.sources.gtfs_static`) are imported from the feed: this is
not a full GTFS mirror. ``shapes.txt`` is never loaded (433k rows of polyline
points nobody queries), and neither are ``transfers.txt`` / ``pathways.txt``,
which the Bordeaux feed does not even publish.

Tables use SQLAlchemy Core (not the ORM) so the same definitions create
correct DDL on SQLite, PostgreSQL and MySQL without dialect-specific code.
Two portability rules matter:

- Every indexed text column uses ``String(n)`` with an explicit, generous
  length. MySQL refuses to index an unbounded ``TEXT`` column, so ``Text`` is
  never used here.
- No ``ForeignKey`` constraint is declared, anywhere. The bulk loader
  (:mod:`infotbm_mcp.db.loader`) inserts every table through one generic
  ``executemany``-based path and wipes tables with a plain ``DELETE`` before
  a re-import; enforcing FK integrity would force a specific insertion and
  deletion order across three engines, including for ``stops.parent_station``
  which self-references a table whose rows are not guaranteed to arrive in
  parent-before-child order in the CSV. The GTFS feed itself is the source of
  referential integrity; the cache trusts it and stays simple.

Build lock strategy (``feed_meta``)
------------------------------------
``feed_meta`` is a single logical row, always addressed by ``id == 1``. Two
extra columns, ``build_started_at`` and ``build_pid``, implement a
cooperative lock so that several server instances sharing one PostgreSQL (or
MySQL) database do not import the same feed concurrently:

1. To claim the lock, a process runs one conditional ``UPDATE``::

       UPDATE feed_meta SET build_started_at = :now, build_pid = :pid
       WHERE id = 1
         AND (build_started_at IS NULL OR build_started_at < :stale_before)

   The lock is won if and only if this statement affects exactly one row.
   This works identically on SQLite, PostgreSQL and MySQL because it relies
   on nothing but a single atomic row-matching ``UPDATE``, which every engine
   guarantees, rather than an engine-specific advisory lock.
2. A losing process treats the row as "someone else is importing" and either
   waits briefly for the winner to finish or gives up and keeps serving
   whatever is already cached.
3. ``build_started_at`` is treated as stale after
   :data:`infotbm_mcp.db.loader.LOCK_STALE_AFTER`, so a crashed importer
   cannot wedge the lock forever.
4. The winner clears ``build_started_at`` / ``build_pid`` back to ``NULL``
   once the import (and the ``etag`` bookkeeping) is committed, releasing the
   lock for the next refresh cycle.
"""

from __future__ import annotations

import sqlalchemy as sa

#: Shared metadata collection for every table in this module.
metadata = sa.MetaData()

agency = sa.Table(
    "agency",
    metadata,
    sa.Column("agency_id", sa.String(16), primary_key=True),
    sa.Column("agency_name", sa.String(128), nullable=False),
    sa.Column("agency_url", sa.String(256), nullable=True),
    sa.Column("agency_timezone", sa.String(64), nullable=True),
    mysql_charset="utf8mb4",
    comment="Operators publishing the feed; TBM has exactly one row here.",
)

routes = sa.Table(
    "routes",
    metadata,
    sa.Column("route_id", sa.String(16), primary_key=True),
    sa.Column("agency_id", sa.String(16), nullable=True),
    sa.Column("route_short_name", sa.String(16), nullable=True, index=True),
    sa.Column("route_long_name", sa.String(128), nullable=True),
    sa.Column("route_type", sa.SmallInteger, nullable=False),
    sa.Column("route_color", sa.String(8), nullable=True),
    mysql_charset="utf8mb4",
    comment="Commercial lines: 193 bus, 6 tram, 3 BatCub boat in the TBM feed.",
)

calendar = sa.Table(
    "calendar",
    metadata,
    sa.Column("service_id", sa.String(64), primary_key=True),
    sa.Column("monday", sa.SmallInteger, nullable=False),
    sa.Column("tuesday", sa.SmallInteger, nullable=False),
    sa.Column("wednesday", sa.SmallInteger, nullable=False),
    sa.Column("thursday", sa.SmallInteger, nullable=False),
    sa.Column("friday", sa.SmallInteger, nullable=False),
    sa.Column("saturday", sa.SmallInteger, nullable=False),
    sa.Column("sunday", sa.SmallInteger, nullable=False),
    sa.Column("start_date", sa.String(8), nullable=False),
    sa.Column("end_date", sa.String(8), nullable=False),
    comment="Weekly service patterns, GTFS start_date/end_date as YYYYMMDD text.",
)

calendar_dates = sa.Table(
    "calendar_dates",
    metadata,
    sa.Column("service_id", sa.String(64), primary_key=True),
    sa.Column("date", sa.String(8), primary_key=True),
    sa.Column("exception_type", sa.SmallInteger, nullable=False),
    comment="Per-date exceptions on top of calendar: 1 adds a service, 2 removes it.",
)

stops = sa.Table(
    "stops",
    metadata,
    sa.Column("stop_id", sa.String(16), primary_key=True),
    sa.Column("stop_code", sa.String(16), nullable=True),
    sa.Column("stop_name", sa.String(128), nullable=False),
    # Precomputed at import time by infotbm_mcp.db.search.normalize_name: a
    # lowercase, accent-stripped copy of stop_name, so the universal LIKE
    # fallback (and MySQL FULLTEXT, which needs a plain column) never has to
    # normalise at query time.
    sa.Column("name_normalized", sa.String(128), nullable=False, index=True),
    sa.Column("stop_lat", sa.Float, nullable=True),
    sa.Column("stop_lon", sa.Float, nullable=True),
    sa.Column("location_type", sa.SmallInteger, nullable=False, server_default="0"),
    sa.Column("parent_station", sa.String(16), nullable=True, index=True),
    mysql_charset="utf8mb4",
    comment="Stops and parent stations; location_type 1 marks a parent station.",
)

trips = sa.Table(
    "trips",
    metadata,
    sa.Column("trip_id", sa.String(64), primary_key=True),
    sa.Column("route_id", sa.String(16), nullable=False, index=True),
    sa.Column("service_id", sa.String(64), nullable=False, index=True),
    sa.Column("trip_headsign", sa.String(128), nullable=True),
    sa.Column("direction_id", sa.SmallInteger, nullable=True),
    mysql_charset="utf8mb4",
    comment="One row per scheduled run; direction_id splits a line's two ways.",
)

stop_times = sa.Table(
    "stop_times",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
    sa.Column("trip_id", sa.String(64), nullable=False, index=True),
    sa.Column("stop_id", sa.String(16), nullable=False, index=True),
    # Kept as zero-padded HH:MM:SS text on purpose: GTFS times legitimately
    # exceed 24:00:00 for night service (observed up to 30:09:00 in this
    # feed), and lexicographic TEXT ordering already matches chronological
    # ordering for same-length, zero-padded strings, on all three engines.
    sa.Column("arrival_time", sa.String(8), nullable=False),
    sa.Column("departure_time", sa.String(8), nullable=False, index=True),
    sa.Column("stop_sequence", sa.Integer, nullable=False),
    comment="2M+ rows: the biggest table by far, hence the lean column set.",
)

feed_meta = sa.Table(
    "feed_meta",
    metadata,
    # Always id=1: a single logical row holding the whole feed's metadata.
    sa.Column("id", sa.SmallInteger, primary_key=True),
    sa.Column("etag", sa.String(256), nullable=True),
    sa.Column("feed_version", sa.String(64), nullable=True),
    sa.Column("feed_start_date", sa.String(8), nullable=True),
    sa.Column("feed_end_date", sa.String(8), nullable=True),
    sa.Column("imported_at", sa.DateTime, nullable=True),
    # Independent of backend timestamp precision: two imports in one second
    # must invalidate every instance's derived GTFS caches.
    sa.Column("generation", sa.String(36), nullable=True),
    # Build lock, see the module docstring for the exact protocol.
    sa.Column("build_started_at", sa.DateTime, nullable=True),
    sa.Column("build_pid", sa.Integer, nullable=True),
    comment="Single-row table: feed freshness plus the cross-instance build lock.",
)

#: Every table this module owns, in a readable (not FK-mandated) load order.
CORE_TABLES: list[sa.Table] = [
    agency,
    routes,
    calendar,
    calendar_dates,
    stops,
    trips,
    stop_times,
    feed_meta,
]

# Indexes created lazily, after the bulk import, via create_indexes(). They
# are intentionally NOT attached as Column(index=True) for the composite one
# below, so that create_core_tables() (called before the import) never has to
# build them against an empty-then-filling table.
_EXTRA_INDEX_SPECS: list[tuple[str, sa.Table, list[str]]] = [
    ("ix_stop_times_stop_departure", stop_times, ["stop_id", "departure_time"]),
]


def create_core_tables(engine: sa.engine.Engine) -> None:
    """Create every table owned by this module if it does not exist yet.

    Safe to call on every startup: ``checkfirst=True`` makes it a no-op once
    the schema is in place. Column-level indexes declared with
    ``index=True`` above are created here too; the extra composite index in
    :data:`_EXTRA_INDEX_SPECS` is not, see :func:`create_indexes`.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database, any of SQLite, PostgreSQL or MySQL.
    """
    metadata.create_all(engine, tables=CORE_TABLES, checkfirst=True)
    columns = {column["name"] for column in sa.inspect(engine).get_columns("feed_meta")}
    if "generation" not in columns:
        try:
            with engine.begin() as conn:
                conn.execute(sa.text("ALTER TABLE feed_meta ADD COLUMN generation VARCHAR(36)"))
        except sa.exc.DBAPIError:
            # Another instance may have migrated between inspection and DDL.
            # Swallow only that verified race, never a failed migration.
            columns = {column["name"] for column in sa.inspect(engine).get_columns("feed_meta")}
            if "generation" not in columns:
                raise


def create_indexes(engine: sa.engine.Engine) -> None:
    """Create the indexes deferred until after the bulk import.

    Building an index on an already-populated table is far cheaper than
    maintaining it row by row during a multi-million-row ``executemany``
    insert, hence why :func:`infotbm_mcp.db.loader.import_gtfs` calls this
    only once the data is in place. Idempotent: ``checkfirst=True`` skips
    indexes that already exist, so calling this again after a re-import is
    harmless.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database.
    """
    for name, table, columns in _EXTRA_INDEX_SPECS:
        index = sa.Index(name, *(table.c[column] for column in columns))
        try:
            index.create(engine, checkfirst=True)
        finally:
            # Constructing an Index attaches it to its Table, and Table.indexes
            # is a set keyed by object identity rather than by name. Left in
            # place, a second call would attach a second object with the same
            # name, and a later create_all() on a fresh engine would then emit
            # one CREATE INDEX per object and fail on the duplicate. Detaching
            # also keeps these indexes out of create_core_tables(), which is
            # the whole point of deferring them until after the bulk import.
            table.indexes.discard(index)
