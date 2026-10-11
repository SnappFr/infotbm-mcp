"""Stop-name search, with one strategy per database engine.

Bordeaux stop names carry accents ("Gare Saint-Jean", "Bègles") and riders
type queries without them ("gare saint jean"), so every strategy below
matches against :func:`normalize_name`'s output rather than the raw name.

Strategy per engine
--------------------
- **SQLite**: an FTS5 virtual table (``stops_fts``), queried with ``MATCH``
  and prefix terms (``token*``) so partial words still match. Requires
  SQLite compiled with the FTS5 extension, which most modern builds have,
  but not universally.
- **PostgreSQL**: the ``pg_trgm`` extension's ``similarity()`` function,
  which tolerates typos and partial words without needing extension-specific
  query operators. Requires ``CREATE EXTENSION pg_trgm``, which needs a
  superuser or a database owner with that specific privilege — managed
  hosting sometimes withholds it.
- **MySQL**: an InnoDB ``FULLTEXT`` index queried with
  ``MATCH ... AGAINST ... IN BOOLEAN MODE``, again with a prefix wildcard per
  token. Available on InnoDB since MySQL 5.6, so this should always succeed,
  but the code still checks rather than assumes.
- **Fallback, any engine**: ``LIKE '%needle%'`` against ``name_normalized``,
  ordered by name length as a cheap relevance proxy (a short exact-ish match
  outranks a long one that merely contains the needle). This path needs no
  extension and no compile-time feature, so it is what every engine falls
  back to when its preferred strategy is unavailable.

Each specialised strategy is *detected*, not assumed: :func:`setup_search`
tries to build the engine-specific structure right after import and swallows
any failure (missing extension, missing compile-time feature) into a logged
warning. :func:`search_stops_by_name` then checks, on every call, whether
that structure actually exists before using it, and falls back to ``LIKE``
otherwise. This means a PostgreSQL database without ``CREATE EXTENSION``
rights degrades to the fallback instead of raising.
"""

from __future__ import annotations

import logging
import unicodedata
from contextlib import nullcontext

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

logger = logging.getLogger("infotbm_mcp.db.search")

#: Name of the SQLite FTS5 virtual table mirroring stops.name_normalized.
_SQLITE_FTS_TABLE = "stops_fts"
#: Name of the MySQL FULLTEXT index on stops.name_normalized.
_MYSQL_FULLTEXT_INDEX = "ix_stops_name_fulltext"
#: Below this pg_trgm similarity score, a candidate is not considered a match.
_TRGM_MIN_SIMILARITY = 0.2


def normalize_name(text: str) -> str:
    """Normalise a name for accent- and case-insensitive comparison.

    Parameters
    ----------
    text : str
        Raw text, for example ``"Gare Saint-Jean"``.

    Returns
    -------
    str
        Lowercase ASCII-only text with accents stripped and any run of
        punctuation or whitespace collapsed to a single space, for example
        ``"gare saint jean"``.
    """
    # NFKD decomposition separates a base letter from its combining accent
    # (e.g. 'è' becomes 'e' + a combining grave accent); encoding to ASCII
    # with errors="ignore" then drops the now-isolated accent bytes.
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii")
    collapsed = "".join(ch.lower() if ch.isalnum() else " " for ch in ascii_only)
    return " ".join(collapsed.split())


def setup_search(engine: Engine | Connection) -> None:
    """Build the engine-specific search structure, best-effort.

    Meant to be called once, right after :func:`infotbm_mcp.db.loader.import_gtfs`
    has populated ``stops``. Any failure (missing extension privilege, SQLite
    built without FTS5, ...) is caught and logged rather than raised: the
    universal ``LIKE`` fallback in :func:`search_stops_by_name` keeps working
    regardless of whether this succeeded.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine or sqlalchemy.engine.Connection
        Target database or the shared atomic import connection. MySQL setup
        must receive an Engine before replacement because its DDL commits.
    """
    dialect = engine.dialect.name
    try:
        # PostgreSQL errors abort the current transaction; a savepoint lets
        # optional search setup fail without aborting dataset publication.
        with (engine.begin_nested() if isinstance(engine, Connection) else nullcontext()):
            if dialect == "sqlite":
                _setup_sqlite_fts(engine)
            elif dialect == "postgresql":
                _setup_postgres_trgm(engine)
            elif dialect == "mysql":
                if isinstance(engine, Connection):
                    raise ValueError("MySQL search DDL must precede the import transaction")
                _setup_mysql_fulltext(engine)
            else:
                logger.info("No specialised search strategy for dialect %r, using LIKE", dialect)
    except Exception as exc:  # noqa: BLE001 - any backend failure must degrade, not raise
        if dialect == "sqlite" and isinstance(engine, Connection):
            # A failed rebuild must never publish a new dataset alongside an
            # old search mirror. Removing it selects the coherent LIKE path.
            engine.execute(sa.text(f"DROP TABLE IF EXISTS {_SQLITE_FTS_TABLE}"))
        logger.warning(
            "Could not build the %s search index, falling back to LIKE: %s", dialect, exc
        )


def _setup_sqlite_fts(engine: Engine | Connection) -> None:
    """Create and populate the SQLite FTS5 virtual table.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        SQLite engine.

    Raises
    ------
    sqlalchemy.exc.OperationalError
        If the SQLite build lacks the FTS5 extension.
    """
    with (engine.begin() if isinstance(engine, Engine) else nullcontext(engine)) as conn:
        # Rebuilt from scratch on every call: stops.txt is fully replaced on
        # each GTFS re-import, so there is no incremental state worth keeping.
        conn.execute(sa.text(f"DROP TABLE IF EXISTS {_SQLITE_FTS_TABLE}"))
        conn.execute(
            sa.text(
                f"CREATE VIRTUAL TABLE {_SQLITE_FTS_TABLE} "
                "USING fts5(stop_id UNINDEXED, name_normalized)"
            )
        )
        conn.execute(
            sa.text(
                f"INSERT INTO {_SQLITE_FTS_TABLE}(stop_id, name_normalized) "
                "SELECT stop_id, name_normalized FROM stops"
            )
        )


def _setup_postgres_trgm(engine: Engine | Connection) -> None:
    """Enable ``pg_trgm`` and index ``stops.name_normalized`` with it.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        PostgreSQL engine.

    Raises
    ------
    sqlalchemy.exc.DBAPIError
        If the current role cannot ``CREATE EXTENSION`` (for example on some
        managed hosting without superuser access).
    """
    with (engine.begin() if isinstance(engine, Engine) else nullcontext(engine)) as conn:
        conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        conn.execute(
            sa.text(
                "CREATE INDEX IF NOT EXISTS ix_stops_name_trgm "
                "ON stops USING gin (name_normalized gin_trgm_ops)"
            )
        )


def _setup_mysql_fulltext(engine: Engine) -> None:
    """Add a ``FULLTEXT`` index on ``stops.name_normalized``.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        MySQL engine.

    Raises
    ------
    sqlalchemy.exc.DBAPIError
        If the storage engine does not support ``FULLTEXT`` (non-InnoDB
        tables on very old MySQL/MariaDB configurations).
    """
    with engine.begin() as conn:
        # MySQL has no portable "ADD INDEX IF NOT EXISTS" across the versions
        # this project targets, so check information_schema explicitly to
        # keep setup_search() idempotent across repeated imports.
        already_exists = conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = 'stops' "
                "AND index_name = :index_name"
            ),
            {"index_name": _MYSQL_FULLTEXT_INDEX},
        ).scalar()
        if not already_exists:
            conn.execute(
                sa.text(
                    f"ALTER TABLE stops ADD FULLTEXT INDEX {_MYSQL_FULLTEXT_INDEX} "
                    "(name_normalized)"
                )
            )


def search_stops_by_name(engine: Engine, query: str, limit: int = 10) -> list[str]:
    """Return stop_id values best matching a free-text stop name.

    Tries the engine-specific strategy first (if it was successfully built by
    :func:`setup_search` and still exists) and falls back to a ``LIKE`` scan
    of ``name_normalized`` otherwise, including when the specialised
    strategy exists but errors out at query time.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database.
    query : str
        Free-text query, for example ``"Quinconces"`` or ``"quinconce"``.
    limit : int, default 10
        Maximum number of stop_id values to return.

    Returns
    -------
    list[str]
        Matching ``stop_id`` values, best match first. Empty when `query` is
        blank or nothing matches.
    """
    query = query.strip()
    if not query:
        return []

    normalized = normalize_name(query)
    if not normalized:
        return []

    dialect = engine.dialect.name
    try:
        if dialect == "sqlite":
            result = _search_sqlite_fts(engine, normalized, limit)
        elif dialect == "postgresql":
            result = _search_postgres_trgm(engine, normalized, limit)
        elif dialect == "mysql":
            result = _search_mysql_fulltext(engine, normalized, limit)
        else:
            result = None
    except Exception as exc:  # noqa: BLE001 - degrade to LIKE, never fail a search
        logger.debug("Specialised search failed for dialect %r, using LIKE: %s", dialect, exc)
        result = None

    if result is not None:
        return result
    return _search_like(engine, normalized, limit)


def _search_sqlite_fts(engine: Engine, normalized_query: str, limit: int) -> list[str] | None:
    """Search via the SQLite FTS5 virtual table, if it exists.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        SQLite engine.
    normalized_query : str
        Output of :func:`normalize_name` applied to the user's query.
    limit : int
        Maximum number of results.

    Returns
    -------
    list[str] or None
        Matching stop_id values, or ``None`` when ``stops_fts`` does not
        exist (so the caller can fall back to ``LIKE``).
    """
    with engine.connect() as conn:
        exists = conn.execute(
            sa.text("SELECT name FROM sqlite_master WHERE type = 'table' AND name = :name"),
            {"name": _SQLITE_FTS_TABLE},
        ).first()
        if exists is None:
            return None

        # A trailing '*' per token turns each word into an FTS5 prefix match,
        # so "quinc" already matches "Quinconces" while the user is typing.
        match_expr = " ".join(f"{token}*" for token in normalized_query.split())
        rows = conn.execute(
            sa.text(
                f"SELECT stop_id FROM {_SQLITE_FTS_TABLE} "
                "WHERE name_normalized MATCH :expr ORDER BY rank LIMIT :limit"
            ),
            {"expr": match_expr, "limit": limit},
        ).all()
    return [row[0] for row in rows]


def _search_postgres_trgm(engine: Engine, normalized_query: str, limit: int) -> list[str] | None:
    """Search via ``pg_trgm`` similarity, if the extension is installed.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        PostgreSQL engine.
    normalized_query : str
        Output of :func:`normalize_name` applied to the user's query.
    limit : int
        Maximum number of results.

    Returns
    -------
    list[str] or None
        Matching stop_id values, or ``None`` when ``pg_trgm`` is not
        installed (so the caller can fall back to ``LIKE``).
    """
    with engine.connect() as conn:
        installed = conn.execute(
            sa.text("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
        ).first()
        if installed is None:
            return None

        rows = conn.execute(
            sa.text(
                "SELECT stop_id FROM stops "
                "WHERE similarity(name_normalized, :query) > :min_similarity "
                "ORDER BY similarity(name_normalized, :query) DESC LIMIT :limit"
            ),
            {"query": normalized_query, "min_similarity": _TRGM_MIN_SIMILARITY, "limit": limit},
        ).all()
    return [row[0] for row in rows]


def _search_mysql_fulltext(engine: Engine, normalized_query: str, limit: int) -> list[str] | None:
    """Search via the MySQL ``FULLTEXT`` index, if it exists.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        MySQL engine.
    normalized_query : str
        Output of :func:`normalize_name` applied to the user's query.
    limit : int
        Maximum number of results.

    Returns
    -------
    list[str] or None
        Matching stop_id values, or ``None`` when the FULLTEXT index does
        not exist (so the caller can fall back to ``LIKE``).
    """
    with engine.connect() as conn:
        exists = conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = 'stops' "
                "AND index_name = :index_name"
            ),
            {"index_name": _MYSQL_FULLTEXT_INDEX},
        ).scalar()
        if not exists:
            return None

        # '+' requires the token, trailing '*' makes it a prefix match; both
        # are BOOLEAN MODE operators, mirroring the SQLite FTS5 prefix query.
        boolean_query = " ".join(f"+{token}*" for token in normalized_query.split())
        rows = conn.execute(
            sa.text(
                "SELECT stop_id FROM stops "
                "WHERE MATCH(name_normalized) AGAINST (:query IN BOOLEAN MODE) LIMIT :limit"
            ),
            {"query": boolean_query, "limit": limit},
        ).all()
    return [row[0] for row in rows]


def _search_like(engine: Engine, normalized_query: str, limit: int) -> list[str]:
    """Search via a plain substring scan of ``name_normalized``.

    Works identically on every engine and needs no extension or compile-time
    feature, so this is the universal fallback strategy.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database.
    normalized_query : str
        Output of :func:`normalize_name` applied to the user's query.
    limit : int
        Maximum number of results.

    Returns
    -------
    list[str]
        Matching stop_id values, shortest ``name_normalized`` first as a
        cheap relevance proxy (an exact-ish short match outranks a long name
        that merely contains the query).
    """
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT stop_id FROM stops WHERE name_normalized LIKE :pattern "
                "ORDER BY LENGTH(name_normalized) LIMIT :limit"
            ),
            {"pattern": f"%{normalized_query}%", "limit": limit},
        ).all()
    return [row[0] for row in rows]
