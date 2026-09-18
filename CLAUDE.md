# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
uv sync                                    # install (dev group included)
uv run pytest                              # full suite, SQLite only, no network
uv run pytest tests/test_loader.py -q      # one file
uv run pytest -k "lock" -q                 # one test by name
uv run pytest -m db -q                     # cross-backend tests (see below)
uv run ruff check .                        # lint (E,F,I,UP,B,D: docstrings enforced)
uv run infotbm-mcp                         # run the server over stdio
```

The whole suite is offline: `tests/conftest.py` builds a synthetic mini-GTFS
dataset straight against `db/schema.py`, and every HTTP source is stubbed with
`respx` or the protobuf/JSON fixtures in `tests/fixtures/`. Nothing downloads
the 19.5 MB real feed. Keep it that way. A test that needs the network is a
test that will rot.

`-m db` needs the two containers:

```bash
docker compose -f compose.test.yaml up -d --wait
uv run pytest -m db -q
docker compose -f compose.test.yaml down -v
```

Those tests skip themselves per backend when a container is unreachable, so
`uv run pytest` stays green with nothing running. Postgres/MySQL drivers are
optional extras (`uv sync --extra postgres --extra mysql`); a missing driver
also produces a skip, not a failure.

The `network` marker is declared in `pyproject.toml` but no test currently uses
it. `compose.test.yaml`'s `--local-infile=1` is likewise vestigial: the loader
uses one generic chunked `executemany` path, never `LOAD DATA`.

## Versioning and releases

**The git tag is the only place the version is written down.** `hatch-vcs`
derives the distribution version from the latest `vX.Y.Z` tag, and
`infotbm_mcp.__version__` reads it back out of the installed metadata. There is
nothing to bump in a file, and no commit should ever reintroduce a static
`version = "..."` in `pyproject.toml`.
[tests/test_version.py](tests/test_version.py) fails if one appears.

Between tags the version resolves to a dev string like
`0.2.1.dev4+g9762d8f`, which is expected rather than a bug.

Cutting a release is one command on `main`:

```bash
git tag -a v0.3.0 -m "v0.3.0" && git push origin v0.3.0
```

[.github/workflows/release.yml](.github/workflows/release.yml) takes it from
there: `git-cliff` regenerates `CHANGELOG.md` from the Conventional Commits
history, pushes it back to `main`, and publishes the GitHub Release with the
section for that one version as its body. Nothing is built or pushed to PyPI.

The workflow refuses a tag that is not an ancestor of `main`, and builds nothing,
so re-running it on an existing tag is harmless.

Pick the number with SemVer, matched to the Conventional Commits types
accumulated since the previous tag:

| Change | Bump | Example |
| --- | --- | --- |
| `feat:` (new tool, new parameter, new source) | minor | 0.1.0 → 0.2.0 |
| `fix:`, `perf:`, `refactor:` | patch | 0.1.0 → 0.1.1 |
| Breaking: a tool removed/renamed, a return format or env var changed | major | 0.1.0 → 1.0.0 |

Tool names, their parameters and their text output are the public API: an MCP
client depends on all three. Renaming a column in the formatted output is a
breaking change, not a refactor.

Commit messages are the changelog. A commit whose type is unknown to
[cliff.toml](cliff.toml) is silently dropped from it, and `chore:` / `style:`
are dropped on purpose, so anything a reader should see needs a real type.

## Architecture

Layering is strict and one-directional. Respect it:

```
server.py  →  resolve.py, sources/*  →  db/schema.py, db/search.py
                    ↓                          ↑
              models.py (leaf)          db/loader.py (writes only)
                    ↓
            formatting.py (leaf, server.py only)
```

- `db/__init__.py` deliberately re-exports nothing, so importing the package
  never pulls in `httpx` or opens a connection. Import submodules explicitly.
- `sources/gtfs_static.py` only reads schema tables and returns `models.py`
  types. It never triggers a download or import. That is `loader.ensure_ready`'s
  exclusive job.
- Every `@mcp.tool` returns `str`, never a model. Tools are resolve → fetch →
  format; the text rendering lives entirely in `formatting.py` (plain text costs
  roughly a third of the tokens of JSON and reads back near-verbatim). Do not
  build user-facing strings in `server.py`.
- `prompts.py` sits outside that chain. It exposes `register_prompts(mcp)`
  rather than module-level `@mcp.prompt` decorators, because `server.py` imports
  it and it would otherwise have to import `server.py` back. Its templates are
  **static text only** (no database, no network, no lookup). A prompt is fetched
  before the model has decided anything, so touching the GTFS cache there would
  bill the user a cold import for a paragraph. MCP passes every prompt argument
  as a string, so optional ones default to `None` and the template degrades to a
  broader question.

### Lazy GTFS cache and the two-level lock

`server.get_engine()` ([server.py:84](src/infotbm_mcp/server.py:84)) is the
single gate before any DB-backed source. It creates the one process-wide engine
and runs `loader.ensure_ready()` in a worker thread. Nothing touches the DB at
startup.

Two locks, both necessary:

1. `_engine_lock`, an `asyncio.Lock` in `server.py`: serializes concurrent tool
   calls *inside one process* so two coroutines don't both race into the ETag
   check.
2. A row lock in `feed_meta` (`build_started_at` + `build_pid`): protects
   *multiple server instances* sharing one Postgres/MySQL database.
   `_try_acquire_lock` ([loader.py:669](src/infotbm_mcp/db/loader.py:669)) is a
   single atomic conditional `UPDATE`, won iff `rowcount == 1`, which needs no
   backend-specific advisory-lock primitive. The loser polls for up to 60 s
   (`_LOCK_WAIT_TIMEOUT`) then serves whatever is cached. `LOCK_STALE_AFTER`
   (10 min) reclaims a lock from a crashed importer.

Freshness is a `HEAD` request comparing ETags, never a conditional `GET`:
Mecatran always answers `200 OK` and ignores `If-None-Match`. A failed HEAD
degrades to trusting the existing cache, not to an error.

After a rebuild, `get_engine()` invalidates `_name_cache` and `_mode_cache`. Any
new memo built from GTFS data must be invalidated in that same place.

### Three backends, one schema

`db/schema.py` is portable by construction, and each constraint has a reason:

- **No `ForeignKey` anywhere**: the loader wipes with `DELETE` and reinserts via
  a generic `executemany`, so row order can't honour FK ordering
  (`stops.parent_station` is self-referential).
- **`String(n)` with explicit lengths, never `Text`**: MySQL cannot index
  unbounded `TEXT`.
- **Deferred indexes**: the composite `(stop_id, departure_time)` index on
  `stop_times` is not `Column(index=True)`; `create_indexes()`
  ([schema.py:209](src/infotbm_mcp/db/schema.py:209)) builds it *after* the
  2M-row bulk insert. It then detaches each `sa.Index` from `table.indexes`,
  because that set is keyed by object identity, not name; without detaching, a
  second engine's `create_all()` tries to create the same named index twice.
- **`feed_meta` is a singleton row, always `id=1`**, seeded by
  insert-and-swallow-`IntegrityError` rather than a dialect-specific upsert.

`db/search.py` picks a strategy per dialect (SQLite FTS5 prefix, Postgres
`pg_trgm` similarity ≥ 0.2, MySQL `FULLTEXT` boolean mode) and **swallows setup
failures into a warning**: an SQLite without FTS5, a Postgres role that cannot
`CREATE EXTENSION`. `search_stops_by_name()` re-checks at query time whether the
structure actually exists, and falls back to a universal `LIKE` scan. Any new
strategy must keep both halves of that contract.

`stops.name_normalized` is computed once at import time via `normalize_name()`,
so no query path normalizes on the fly.

### Stop resolution: platform groups

SIRI-Lite answers per platform only, never for a parent station, so querying one
"obvious" platform silently shows a fraction of the real traffic. `StopGroup`
([resolve.py:30](src/infotbm_mcp/resolve.py:30)) is the fix: the set of platforms
a passenger means by one name.

`stop_group()` resolves most-specific-first: exact `stop_id` (expanded to
children if it is a station), then exact `stop_code`, then exact name (so
"Gambetta" doesn't lose to "Gambetta - Madère"), then partial name. Platforms are
ranked by scheduled call count, **platforms with zero service are dropped**, and
the group is capped at `DEFAULT_GROUP_SIZE = 6` to bound the parallel SIRI fan-out.

`gtfs_static._stop_ids_in_scope()` is a separate, simpler parent→children
expansion used by `timetable()`/`first_last_departure()` on a raw `stop_id`. Do
not conflate the two.

## Traps

- **GTFS times past 24:00.** `stop_times.departure_time` is stored as zero-padded
  `HH:MM:SS` **text**, not a time type, because the feed uses values up to
  `30:09:00` for night service. Lexicographic order on fixed-width zero-padded
  strings is already chronological order. That is why sorting is a plain
  `ORDER BY departure_time`. Never parse it into a `time` object to sort;
  `formatting._gtfs_clock()` converts back to a real clock plus "(next day)" at
  render time only. The conftest fixture deliberately contains 23:50 / 24:08 /
  25:22 at one platform to catch a naive sort.
- **`apiKey` vs `AccountKey`.** The same Mecatran credential is sent as query
  param `apiKey` on GTFS endpoints and `AccountKey` on SIRI endpoints. Upstream
  inconsistency, not a typo here.
- **SIRI ids are a different namespace.** `LineRef` is
  `bordeaux:Line:<route_id>:LOC` and stop refs are
  `bordeaux:StopPoint:BP:<stop_id>:LOC`, but the rider-facing line *code* ("B")
  is not derivable from the route_id ("60"), hence the separate hour-cached
  `lines-discovery` lookup in `siri.py`.
- **Real-time sources don't know the mode.** SIRI and GTFS-RT carry no
  tram/bus/boat, so `server._apply_mode()` patches `item.mode` in place from
  `resolve.mode_lookup()`. Any new real-time source needs the same backfill.
- **Never write to stdout.** stdio carries the MCP protocol. `setup_logging()`
  pins `coloredlogs` to stderr; a stray `print` corrupts the stream.
- **Error conventions differ by source.** `gtfs_rt` and `siri` raise typed
  errors (`GtfsRtError`, `SiriError`) that each tool catches and turns into a
  plain-text message. An upstream outage must never crash the server. `saeiv`
  never raises at all: every failure degrades to the input unchanged or an empty
  list, logged as a warning. `feed_status` wraps everything in a bare
  `except Exception` on purpose: it must report health even when the thing it
  reports on is broken.
- **SAEIV matching is heuristic and optional.** It joins to GTFS lines by fuzzy
  label matching plus a 500 m proximity match, and is documented to fail
  honestly (no match) rather than mismatch. Gated on `BM_API_TOKEN`; everything
  else works identically without it.
- `PUBLIC_MECATRAN_KEY` in `config.py` is a published public key, not a secret.
  `BM_API_TOKEN` is personal: keep it out of logs and commits.

## Conventions

- **`README.md` is written in French**, unlike every other document here. It is
  the user-facing page of a Bordeaux public transport server, and its readers are
  French. Keep it French: code, comments, docstrings, commits and this file stay
  English. Do not "fix" the README back to English.
- Python 3.12+ syntax, `from __future__ import annotations` everywhere.
- `ruff check` is the gate; **do not run `ruff format`**. The codebase has never
  been formatted with it and doing so now rewrites 11 files for nothing. Match
  the surrounding layout by hand.
- NumPy-style docstrings on every public function; ruff's `D` rules enforce it.
- SQLAlchemy **Core**, no ORM. Sources receive an `Engine`, never build one.
- Blocking DB work inside async tool functions goes through `asyncio.to_thread`.
- Comments here explain *why* (the Mecatran quirk, the MySQL index limit, the
  midnight-crossing sort). Match that density; a bare `what` comment is noise.
