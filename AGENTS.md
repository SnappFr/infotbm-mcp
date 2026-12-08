# AGENTS.md

Canonical project instructions for coding agents. Maintain shared guidance here.

## Commands

```bash
uv sync                                    # install (dev group included)
uv run pytest                              # full suite, SQLite only, no network
uv run pytest tests/test_loader.py -q      # one file
uv run pytest -k "lock" -q                 # one test by name
uv run pytest -m db -q                     # cross-backend tests (see below)
uv run ruff check .                        # lint (E,F,I,UP,B,D: docstrings enforced)
uv run infotbm-mcp                         # run the server over stdio
uv run infotbm-mcp --transport http        # or over HTTP (also --host, --port,
                                            # INFOTBM_TRANSPORT/_HOST/_PORT,
                                            # INFOTBM_HTTP_TOKEN)
docker build -t infotbm-mcp .               # container image (see Dockerfile)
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
there: its one `release` job regenerates `CHANGELOG.md` from the Conventional
Commits history with `git-cliff`, publishes the GitHub Release with the section
for that one version as its body, then proposes the new `CHANGELOG.md` in a pull
request from `docs/changelog-vX.Y.Z`, to be merged by hand: the ruleset on `main`
refuses any direct push. If the repository does not let Actions create pull
requests, the run pushes the branch and leaves the link to open it as a warning.
There is no PyPI package and nothing to publish there. The same tag push also triggers
[.github/workflows/docker.yml](.github/workflows/docker.yml), which builds the
container image for that tag (see "Docker" below); the two workflows run
independently, so a release with a Docker build failure still gets its
changelog and GitHub Release.

`tag_regex` in `pyproject.toml` and the tag-shape check in `release.yml`
accept pre-release suffixes too: `vX.Y.Z-rc1` or `vX.Y.Zrc1` (also `a`/`b`),
with or without the hyphen; `git-cliff`'s `--latest` flag and
`softprops/action-gh-release`'s `prerelease` flag both key off that same
shape.

The workflow still refuses a tag that is not an ancestor of `main`; the
changelog step is itself a no-op when nothing changed, so re-running
the whole workflow on an existing tag is safe end to end.

Pick the number with SemVer, matched to the Conventional Commits types
accumulated since the previous tag:

| Change | Bump | Example |
| --- | --- | --- |
| `feat:` (new tool, new parameter, new source) | minor | 0.1.0 → 0.2.0 |
| `fix:`, `perf:`, `refactor:` | patch | 0.1.0 → 0.1.1 |
| Breaking: a tool removed/renamed, a return format or env var changed | major | 0.1.0 → 1.0.0 |

The `next_departures` fallback board (see Traps) is such a breaking change on
this branch: its rendering changed from the timetable layout to a departure
board, which is exactly the "return format changed" row above.

Tool names, their parameters and their text output are the public API: an MCP
client depends on all three. Renaming a column in the formatted output is a
breaking change, not a refactor.

Commit messages are the changelog. A commit whose type is unknown to
[cliff.toml](cliff.toml) is silently dropped from it, and `chore:` / `style:`
are dropped on purpose, so anything a reader should see needs a real type.

### Docker

The image is built from the repo root [Dockerfile](Dockerfile) by
[.github/workflows/docker.yml](.github/workflows/docker.yml), on every push to
`main` and every `vX.Y.Z` tag, and pushed to **both**
`docker.io/obeoneorg/infotbm-mcp` and `ghcr.io/snappfr/infotbm-mcp`: `latest`
follows `main`, and `X.Y.Z` / `X.Y` / `X` follow the tag, the same numbering
`release.yml` already uses. Two registries, not one, because Docker Hub is
where most `docker pull`s land by habit and GHCR is where the rest of this
project's CI already lives; keeping both means neither becomes a silent single
point of failure. Publishing needs one secret the maintainer creates by hand,
`DOCKERHUB_TOKEN` (a Docker Hub access token with read, write and delete
scope on the `obeoneorg` namespace, never the account password; delete is
what the description upload below requires), plus an optional
`DOCKERHUB_USERNAME` repository *variable* (plain text, not a secret) if the
account name ever needs to differ from the `obeone` fallback baked into the
workflow.

The version reported inside the image (`infotbm_mcp.__version__`) comes from
the `VERSION` build-arg, exported as `SETUPTOOLS_SCM_PRETEND_VERSION`: `.git`
is excluded from the build context (see `.dockerignore`), so hatch-vcs has
nothing to derive a tag from on its own, and the workflow computes `VERSION`
itself (the tag with its `v` stripped, or a PEP 440 dev string for `main`) and
passes it in. See the Dockerfile's own top-of-file comment for why this is the
generic `SETUPTOOLS_SCM_PRETEND_VERSION` and not the project-scoped
`_FOR_INFOTBM_MCP` variant.

The Dockerfile itself follows a fixed shape, so a change to it should keep
matching it rather than drifting away: multi-stage with `uv`, `uv sync
--frozen --no-dev` (never `--locked`, so uv.lock can never be rewritten
mid-build, mirroring the `uv run --frozen` rule above), a non-root runtime
user, `/data` declared a `VOLUME` for `INFOTBM_CACHE_DIR` (the GTFS download
and SQLite cache; without it every container start re-downloads and
re-imports the feed), HTTP as the default transport, and
`ENTRYPOINT ["infotbm-mcp"]` (not `CMD`) so `docker run image --transport
stdio` still reaches the binary instead of replacing it. Any new runtime env
var this project gains must be documented in the README's Docker section, not
just in `config.py`.

README.md doubles as the Docker Hub repository description: the same workflow
push, on `main` only, rewrites it there with one line linking back to this
GitHub repo prepended (Docker Hub does not know this repo exists otherwise).
Docker Hub does not render Mermaid, so the architecture diagram shows as a
plain code block there, and README's relative links (e.g. `LICENSE`) do not
resolve off-repo; both are accepted, not a bug to fix on the Docker Hub side.

## Architecture

Layering is strict and one-directional. Respect it:

```
server.py  →  resolve.py, sources/*  →  db/schema.py, db/search.py
                    ↓                          ↑
              models.py (leaf)          db/loader.py (writes only)
                    ↓
            formatting.py (leaf, server.py only)
```

- `geo.py` is a leaf module like `models.py`: plain WGS84 math (currently just
  `haversine_m`) with no upstream or database dependency, shared by any source
  that needs a distance (`saeiv.py`'s vehicle matching, `bm_opendata.py`'s
  "near a position" filtering).
- `db/__init__.py` deliberately re-exports nothing, so importing the package
  never pulls in `httpx` or opens a connection. Import submodules explicitly.
- `sources/gtfs_static.py` only reads schema tables and returns `models.py`
  types. It never triggers a download or import. That is `loader.ensure_ready`'s
  exclusive job.
- Tools retain text content and return a `ToolResult` with structured data via
  `responses.result()`. The envelope includes overall status, normalized data,
  source quality, generation time and fallback reason. Text rendering lives in
  `formatting.py`; do not duplicate model formatting in tool registration.
- `runtime.py` owns single-task GTFS refresh and backoff; `http.py` owns bearer
  authentication and rate limits; `observability.py` measures tools and handles
  ambiguous stop alternatives. `source_quality.py` separates upstream observation
  time from retrieval time, without introducing a database dependency.
- `prompts.py` sits outside that chain. It exposes `register_prompts(mcp)`
  rather than module-level `@mcp.prompt` decorators, because `server.py` imports
  it and it would otherwise have to import `server.py` back. Its templates are
  **static text only** (no database, no network, no lookup). A prompt is fetched
  before the model has decided anything, so touching the GTFS cache there would
  bill the user a cold import for a paragraph. MCP passes every prompt argument
  as a string, so optional ones default to `None` and the template degrades to a
  broader question.

### Lazy GTFS cache and the two-level lock

`server.get_engine()` is the gate before any DB-backed source. It creates the
process-wide engine and delegates refresh to `runtime.FeedRuntime`. A warm
cache returns immediately while one background task checks or imports in a
worker thread; a cold caller awaits that task. Startup and probes never
download a feed.

The freshness check itself (an HTTP HEAD to Mecatran) is throttled: it runs at
most once per `Settings.gtfs_check_interval` seconds (env
`INFOTBM_GTFS_CHECK_INTERVAL`, default 3600; 0 checks on every call). The first
DB-backed call in a process schedules a check. `loader.freshness_verified` says whether the
last check actually proved something: a HEAD that never reached Mecatran, or a
process that lost the build-lock race or timed out waiting for it, leaves it
`False`, and `get_engine()` then retries after `_UNVERIFIED_RETRY_S` (60 s)
instead of waiting out the full interval. A refresh exception records a retry
deadline using `INFOTBM_GTFS_RETRY_SECONDS` (default 60), exponential backoff
with ±10% jitter and an absolute 900-second ceiling. Success clears failure state.

Two locks, both necessary:

1. `_engine_lock` serializes runtime creation only. `FeedRuntime.lock` prevents
   competing refresh tasks without holding callers behind a warm-cache HEAD.
2. A row lock in `feed_meta` (`build_started_at` + `build_pid`): protects
   *multiple server instances* sharing one Postgres/MySQL database.
   `_try_acquire_lock` is a
   single atomic conditional `UPDATE`, won iff `rowcount == 1`, which needs no
   backend-specific advisory-lock primitive. The loser polls for up to 60 s
   (`_LOCK_WAIT_TIMEOUT`) then serves whatever is cached. `LOCK_STALE_AFTER`
   (10 min) reclaims a lock from a crashed importer.

Imports validate required archive members before destructive work, then
replace data and publish metadata in one transaction. Failures retain the
previous dataset. SQLite enables WAL and a busy timeout; backend tests check
readers during publication. Search setup keeps its best-effort fallback.

Freshness is a `HEAD` request comparing ETags, never a conditional `GET`:
Mecatran always answers `200 OK` and ignores `If-None-Match`. A failed HEAD
degrades to trusting the existing cache, not to an error.

With several instances sharing one database, only the instance that actually
imports gets `ImportStats` back from `ensure_ready()`; the others must still
notice the rebuild. `get_engine()` re-reads `feed_meta.imported_at` after every
check and compares it and the generation against cached state: whenever either moved,
whichever instance moved it, `_name_cache` and `_mode_cache` are invalidated.
Any new memo built from GTFS data must be invalidated at that same spot, not
only on `stats is not None`.

A FastMCP `lifespan` waits for the owned refresh and closes the shared `httpx.AsyncClient`
(`cache.aclose_shared_client()`) when the server stops, so pooled connections
are closed rather than left to the garbage collector.

### Three backends, one schema

`db/schema.py` is portable by construction, and each constraint has a reason:

- **No `ForeignKey` anywhere**: the loader wipes with `DELETE` and reinserts via
  a generic `executemany`, so row order can't honour FK ordering
  (`stops.parent_station` is self-referential).
- **`String(n)` with explicit lengths, never `Text`**: MySQL cannot index
  unbounded `TEXT`.
- **Deferred indexes**: the composite `(stop_id, departure_time)` index on
  `stop_times` is not `Column(index=True)`; `create_indexes()`
  ([schema.py](src/infotbm_mcp/db/schema.py)) builds it *after* the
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

### HTTP transport: auth, health, and the container image

`INFOTBM_HTTP_TOKEN` gates HTTP through `http.BearerAuthMiddleware`, not stdio.
Comparison uses bytes, so invalid non-ASCII credentials return 401. Middleware
is installed when auth or rate limiting is configured. `/health` and `/ready`
are public, never call `get_engine()`, and never fetch feeds. Readiness checks
local GTFS availability rather than every realtime source. `/metrics` returns
JSON counters protected by the token when configured. Binding publicly without
a token still logs a warning and starts.

`INFOTBM_HTTP_RATE_LIMIT` defaults to zero (disabled); a positive value sets
the per-client minute limit and a global limit ten times larger. Only CIDRs in
`INFOTBM_TRUSTED_PROXIES` may supply forwarded client addresses. The upstream
asynchronous GET concurrency budget defaults to eight per process; GTFS worker
HEAD/download maintenance uses its separate refresh ownership. See
[Reliability and operations](docs/reliability-and-operations.md) for exact scope.

The `Dockerfile` runs this http transport by default
(`INFOTBM_TRANSPORT=http`, `INFOTBM_HOST=0.0.0.0`) with `INFOTBM_CACHE_DIR`
pointed at `/data`, meant to be a volume. Its multi-stage build hits one
GTFS-unrelated trap: `uv sync --no-install-project` still needs `README.md`
present, because `pyproject.toml`'s `readme = "README.md"` is read while
hatchling builds project *metadata*, before any project files are installed;
the dependencies-only layer therefore bind-mounts `README.md` alongside
`uv.lock`/`pyproject.toml`, not just the latter two as a dependency-only
layer usually would. The image version comes from `hatch-vcs`
(`SETUPTOOLS_SCM_PRETEND_VERSION`, settable via `--build-arg VERSION=...`);
with neither a build arg nor a resolvable git tag in the build context,
`pyproject.toml`'s `fallback_version = "0.0.0"` is what keeps a plain
`docker build .` from failing outright.

### Stop resolution: platform groups

SIRI-Lite answers per platform only, never for a parent station, so querying one
"obvious" platform silently shows a fraction of the real traffic. `StopGroup`
is the fix: the set of platforms
a passenger means by one name.

`stop_group()` resolves most-specific-first: exact `stop_id` (expanded to
children if it is a station), then exact `stop_code`, then exact name (so
"Gambetta" doesn't lose to "Gambetta - Madère"), then partial name. The exact-
and partial-name steps compare `normalize_name(reference)` against
`stops.name_normalized` (the same column `find_stop` uses via `db/search.py`),
so accents and case never decide whether a stop resolves: "Begles" finds
"Bègles" the same way `find_stop("Begles")` already did. The partial step is
restricted to served physical groups, shortest normalized name first. Multiple
groups raise `AmbiguousStopError`, whose bounded candidates the tool wrapper
returns with usable identifiers. Exact references keep their priority and
compatibility. Platforms are ranked by scheduled call count,
**platforms with zero service are dropped**, and the group is capped at
`DEFAULT_GROUP_SIZE = 6` to bound the parallel SIRI fan-out.

`gtfs_static._stop_ids_in_scope()` / `_stop_ids_in_scope_many()` is a separate,
simpler parent→children expansion used by `timetable()`/`first_last_departure()`
on a raw `stop_id` or a sequence of them (`timetable()` itself now accepts one
`stop_id` or a `Sequence[str]`, so a whole `StopGroup` is queried in one call
instead of once per platform). Do not conflate this with `stop_group()`'s
name resolution above.

### Trip planning

`sources/planner.py` backs scheduled journeys with one change by default and
zero through three changes when requested. Depart-after searches board within
two hours of the first real departure and can arrive up to another two hours
later. Arrival-by searches backward over four hours before the latest
destination arrival at or before the deadline. The keyword-only options are
`min_transfer_seconds`, `max_walk_meters`, `walking_speed_mps`, `max_transfers`,
and `arrive_by`; old positional calls retain direct/one-change defaults.

Transfer time is the configurable buffer plus rounded-up estimated walking
seconds. Coordinates use `geo.haversine_m` times 1.3, without street/pathway or
accessibility data. Zero walking budget disables unrelated stops but permits
sibling platforms within 250 estimated metres; positive values cap all walks.
Repeated trips and consecutive changes on the same route are excluded.

Explicit trip, row, frontier, connection, label and operation caps bound every
round; a truncated trip is discarded, not treated as complete. Dense feeds can
produce a nonexhaustive subset. Exact budgets are in
[Reliability and operations](docs/reliability-and-operations.md). Forward
ranking prefers earliest arrival, fewer changes, then latest departure;
arrival-by prefers latest departure, fewer changes, then earliest arrival.
Comparisons use service-day seconds via `gtfs_seconds()`/`gtfs_text()`, including
times beyond 24:00. Published line alerts decorate the schedule without
confirming individual cancellations.

`server.plan_trip` converts "now" to seconds into the service day through
`_gtfs_instant()` (so 00:30 becomes 24:30 on yesterday's service date), and
reads a caller's time before `_SERVICE_DAY_ROLLOVER_HOUR` as the night after
the service date ("01:00" is `25:00:00`), consistent with the rollover rule.
`arrival_time` and `departure_time` are mutually exclusive. When a depart-after
search comes back empty, it retries exactly once on the following
service day from `00:00:00` (anchored on its first departure, as above) and
`format_itineraries(next_day=...)` says so in the output; one retry and never
a chain, so two unconnected stops cost two searches, not a scan of the whole
calendar. Arrival-by never rolls a missed deadline forward to tomorrow.

## Traps

- **GTFS times past 24:00.** `stop_times.departure_time` is stored as zero-padded
  `HH:MM:SS` **text**, not a time type, because the feed uses values up to
  `30:09:00` for night service. Lexicographic order on fixed-width zero-padded
  strings is already chronological order. That is why sorting is a plain
  `ORDER BY departure_time`. Never parse it into a `time` object to sort;
  `formatting._gtfs_clock()` converts back to a real clock plus "(next day)" at
  render time only. The conftest fixture deliberately contains 23:50 / 24:08 /
  25:22 at one platform to catch a naive sort.
- **The service day rolls over at 04:00, not midnight.** Night runs after
  midnight are still filed under yesterday's GTFS service date. Without an
  explicit `service_date`, `timetable()` calls
  `server._current_service_day(now)`, which returns yesterday's calendar date
  before 04:00 Europe/Paris (`_SERVICE_DAY_ROLLOVER_HOUR`). An explicit date is
  always taken as given.
- **The `next_departures` fallback board is computed in UTC, on purpose.**
  Two aware `datetime`s sharing one `Europe/Paris` tzinfo compare and add by
  wall clock and ignore `fold`, so on the autumn DST change a departure that
  actually left 40 minutes ago can still sort as upcoming, and on the spring
  change a delay can produce a wall-clock time that does not exist (a
  nonexistent 02:05). `server._gtfs_instant()` therefore returns a UTC instant,
  and the cutoff, the delay arithmetic and the sort in
  `_upcoming_from_schedule()` all stay in UTC; only `formatting` converts back
  to local time for display. A trip's GTFS-RT delay is claimed by its earliest
  run (even one that falls below the cutoff) so a later run of the same
  `trip_id` does not inherit a stale delay.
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
- **Source failure must remain distinguishable from empty data.** `gtfs_rt`
  and `siri` raise sanitized typed errors. XtraData errors preserve unavailable
  quality through list-compatible results, while optional SAEIV enrichment can
  retain the original vehicles. `responses.result()` reports stale/unavailable
  source metadata in both readable text and structured content. Never interpolate
  credential-bearing HTTP exception URLs into messages or logs.
- **Alerts are line-scoped in practice, stop-scoped filtering is layered on
  top.** `informed_entity` on the live TBM feed always carries a `route_id`,
  never a `stop_id` (see `sources/gtfs_rt.py`'s module docstring), but the
  GTFS-RT spec allows a `stop_id` too, so `ServiceAlert.stop_ids` still
  records one when present. `service_alerts(stop=...)` and the "Alerts"
  section `next_departures` appends both resolve the stop through
  `_resolve_group` and widen the match to `gtfs_static.routes_serving_stops`,
  since that route check is what actually filters real alerts.
  `server._stop_alerts` is the one place this is swallowed into an empty
  list on any failure (feed outage or GTFS cache unreachable): an alerts
  outage must never break the departure board it decorates, unlike
  `service_alerts` called directly, which still reports a feed outage
  explicitly.
- **SAEIV matching is heuristic and optional.** It joins to GTFS lines by fuzzy
  label matching plus a 500 m proximity match, and is documented to fail
  honestly (no match) rather than mismatch. Gated on `BM_API_TOKEN`; everything
  else works identically without it. `_lines_layer()` caches `SV_LIGNE_A` for
  an hour and vehicle retrieval is cached too. Valid empty layers and failures
  retain different quality states; failures use short negative caching instead
  of silently disabling enrichment for a normal success TTL.
- **`bm_opendata.py` (bike stations, park-and-ride) shares its XtraData
  plumbing with `saeiv.py` via `sources/_xtradata.py`** (`fetch_layer`,
  `is_enabled`), gated on the same `BM_API_TOKEN`. Its two layers,
  `CI_VCUB_P` (VCub bikes) and `ST_PARK_P` (parkings/P+R), were first checked
  against Bordeaux Métropole's public opendatasoft mirror
  (`opendata.bordeaux-metropole.fr`, no key needed), then confirmed on
  2026-11-05 against the key-gated XtraData endpoint with a real token; field
  names (`nbclassiq`, `nbelec`, `nbplaces`, `np_total`, `libres`, `ta_type`,
  ...) come from those live checks, not from documentation alone.
  `ST_PARK_P` mixes ordinary paid car parks with parc-relais in one layer;
  `park_and_ride()` filters to P+R via `ta_type`/`np_pr` since there is no
  dedicated boolean. A 60 s `TTLCache` entry, separate from SAEIV's, bounds
  the request rate. Public tools retain unavailable quality on failure instead
  of formatting a failed request as a genuine absence of bikes or parking.
- **A `find_place` query is personal data.** It can be a home address and it
  leaves for IGN's geocoder (`sources/geocoder.py`), so it must never reach a
  log line, an error message, a source name or a metric. That service searches
  all of France whatever the position bias, hence the local 30 km filter.
- **Never `OR` a `stop_times` filter with one on a joined table.** SQLite then
  drops the `stop_id` index and reads all two million rows: listing lines for
  stations took 28 s that way. Expand stations into platforms first, as
  `gtfs_static._lines_by_stop()` does.
- **The shared HTTP client is one per event loop, and the timeout is per
  request.** `cache.get_shared_client()` hands every source module one
  `httpx.AsyncClient`, keyed on the running loop (so pytest-asyncio's
  per-test loop and FastMCP's single production loop both stay correct); it
  keeps httpx's default 5 s timeout and relies on every caller passing
  `timeout=settings.http_timeout` (`INFOTBM_HTTP_TIMEOUT`) explicitly per
  request, since `Settings` is built per call rather than once at import
  time. Do not bake a timeout into the client itself.
- `PUBLIC_MECATRAN_KEY` in `config.py` is a published public key, not a secret.
  `BM_API_TOKEN` is personal: keep it out of logs and commits.

## Conventions

- Existing French user documentation keeps its surrounding language for small
  updates. New documents and substantial new implementation notes use English,
  as do identifiers, comments, docstrings, tool descriptions/output and commits.
- Python 3.12+ syntax, `from __future__ import annotations` everywhere.
- `ruff check` is the gate; **do not run `ruff format`**. The codebase has never
  been formatted with it and doing so now rewrites 11 files for nothing. Match
  the surrounding layout by hand.
- NumPy-style docstrings on every public function; ruff's `D` rules enforce it.
- SQLAlchemy **Core**, no ORM. Sources receive an `Engine`, never build one.
- Blocking DB work inside async tool functions goes through `asyncio.to_thread`.
- Comments here explain *why* (the Mecatran quirk, the MySQL index limit, the
  midnight-crossing sort). Match that density; a bare `what` comment is noise.

## Additional agent and contributor instructions

Codex-specific adaptations in this section take precedence over conflicting
shared workflow instructions for Codex. Read `@` imports recursively,
resolving them relative to the containing file and expanding `~`.

### Codex adaptations

- Use Codex's available tools and skills for Claude tool names or slash
  commands. Claude hooks, RTK rewriting and OMC execution modes are not
  assumed to be active in Codex.
- Use the direct local terminal and SSH for shell work, network diagnostics
  and remote operations, rather than Desktop Commander.
- Delegate only substantial, independent work that benefits from parallel
  execution, subject to the active Codex runtime rules. Do not delegate only
  to verify your own work. Report the model and reasoning effort when
  delegating.
- In the Codex app, use managed worktree tools and their returned paths.
  Preserve applicable shared approval and checkout-lock requirements.
- Follow Codex sandbox and approval rules. Claude filesystem grants and hook
  permissions do not grant Codex access. If dependency installation or a
  database check is blocked, report the limitation and any skipped checks;
  keep the project's tests offline.
- Use Codex's memory mechanism instead of Claude's `<remember>` tags. Update
  persistent memory only when the user explicitly requests it.
