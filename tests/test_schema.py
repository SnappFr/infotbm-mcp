"""Schema creation must stay safe to repeat across several engines.

This covers a real bug, found while building the test fixtures and fixed in
``db/schema.py``: ``create_indexes`` built a fresh ``sa.Index`` on every call,
and constructing one attaches it to the shared, process-wide ``Table``.
``Table.indexes`` is a set keyed by object identity rather than by name, so
repeated calls piled up several objects sharing one index name. A later
``create_all`` on a brand-new engine then emitted one ``CREATE INDEX`` per
object and failed on the duplicate, even though that engine had never seen the
schema before. Anything building a second engine in one process hits it: a
database failover, or a test run covering more than one backend.
"""

from __future__ import annotations

import sqlalchemy as sa

from infotbm_mcp.db import schema


def _fresh_engine() -> sa.Engine:
    """Return an engine on a private in-memory database.

    Returns
    -------
    sqlalchemy.Engine
        An engine that has never seen the schema before.
    """
    return sa.create_engine("sqlite+pysqlite:///:memory:", future=True)


def test_schema_creation_survives_repeated_engines() -> None:
    """A third engine can still build the schema after two earlier ones did."""
    for _ in range(2):
        engine = _fresh_engine()
        schema.create_core_tables(engine)
        schema.create_indexes(engine)

    third = _fresh_engine()
    schema.create_core_tables(third)
    schema.create_indexes(third)

    with third.connect() as conn:
        names = {
            row[0]
            for row in conn.execute(
                sa.text("SELECT name FROM sqlite_master WHERE type = 'index'")
            )
        }
    assert any(name.startswith("ix_stop_times") for name in names)


def test_create_indexes_leaves_no_residue_on_shared_tables() -> None:
    """Deferred indexes are detached after creation, so they never accumulate."""
    before = len(schema.stop_times.indexes)
    for _ in range(3):
        engine = _fresh_engine()
        schema.create_core_tables(engine)
        schema.create_indexes(engine)
    assert len(schema.stop_times.indexes) == before


def test_deferred_indexes_are_not_created_with_the_tables() -> None:
    """Tables come up without the deferred indexes, which is what makes the import fast."""
    engine = _fresh_engine()
    schema.create_core_tables(engine)
    with engine.connect() as conn:
        names = {
            row[0]
            for row in conn.execute(
                sa.text("SELECT name FROM sqlite_master WHERE type = 'index'")
            )
        }
    assert not any(name.startswith("ix_stop_times_stop_departure") for name in names)


def test_generation_migration_preserves_existing_metadata() -> None:
    """Opening a pre-generation database adds the column without resetting metadata."""
    engine = _fresh_engine()
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE feed_meta (id SMALLINT PRIMARY KEY, etag VARCHAR(256), "
                "feed_version VARCHAR(64), feed_start_date VARCHAR(8), "
                "feed_end_date VARCHAR(8), imported_at DATETIME, "
                "build_started_at DATETIME, build_pid INTEGER)"
            )
        )
        conn.execute(sa.text("INSERT INTO feed_meta (id, etag) VALUES (1, 'old-etag')"))

    schema.create_core_tables(engine)
    schema.create_core_tables(engine)

    with engine.connect() as conn:
        row = conn.execute(sa.select(schema.feed_meta)).one()
    assert row.etag == "old-etag"
    assert row.generation is None
