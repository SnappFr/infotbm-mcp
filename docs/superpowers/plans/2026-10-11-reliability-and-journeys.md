# Reliability and Journey Planning Implementation Plan

**Goal:** Implement the approved improvement review while preserving existing MCP tools and offline test behavior.

**Architecture:** Publish GTFS data in one transaction, serve a valid cache during refresh, and expose explicit source quality. Keep source adapters and the bounded planner independent from HTTP deployment. Split runtime and HTTP concerns out of tool registration after behavior tests pass.

**Stack:** Python 3.12+, FastMCP, SQLAlchemy, httpx, Pydantic, pytest/respx, SQLite/PostgreSQL/MySQL.

## Component scope and acceptance

- [x] GTFS publication: `db/loader.py`, `db/search.py` where transaction integration requires it, importer tests. Validate required ZIP members before destructive work; insert and publish metadata/search coherently; preserve the old generation after malformed or interrupted import; test concurrent readers and lock handling.
- [x] Source adapters: `sources/siri.py`, `sources/gtfs_rt.py`, `sources/saeiv.py`, `sources/_xtradata.py`, `sources/bm_opendata.py`, `cache.py`, source tests, additive source-quality models. Sanitize all upstream errors and logs; distinguish empty results from failures; cache status/SAEIV requests; bound cache storage and retries; expose observation/retrieval times and stop-level delay updates without breaking old callers.
- [x] Journey planning: `sources/planner.py`, planner-specific additive models, `resolve.py`, `tests/test_planner.py`, `tests/test_resolve.py`. Add configurable transfer/walking margins, arrival-by queries, bounded multiple transfers, meaningful ambiguity candidates, and regression tests for midnight, service dates, transfers, and search bounds.
- [x] Runtime and integration: `server.py`, `config.py`, `formatting.py`, new runtime/HTTP/observability modules, CI and deployment files, cross-backend tests and documentation. Implement failed-refresh backoff and warm-cache refresh, safe bearer comparison, bounded tool input, explicit data quality/structured results, readiness, metrics and upstream budgets. Wire planner options and disruption reporting. Provision required DBs in CI and verify rollback/read semantics on live test databases when available.

Each logical change is staged selectively and recorded in a separate Conventional Commit. Existing callers retain readable MCP text while structured data is added.

## Verification

- [x] Write and run failing regression tests for confirmed defects before fixes.
- [x] Run focused offline tests and Ruff for each component.
- [x] Run `uv run --frozen pytest -q` and `uv run --frozen ruff check .` after integration.
- [ ] Run PostgreSQL/MySQL importer, rollback, search, lock and reader tests with required-backend mode. Local skip behavior remains optional; CI must fail on unavailable required services.
- [x] Build wheel and exercise HTTP auth/readiness, MCP schemas and tool output with offline upstream mocks.
- [ ] Build and exercise the container. Local Docker socket access is unavailable; CI provides the build check.
- [x] Reconcile documentation and the original review checklist against the final implementation, explicitly recording any unavailable live validation.
- [ ] Create atomic Conventional Commits on `feat/reliability-and-journey-planning`, push the feature branch, open and attach a PR. Do not merge without explicit user approval.

## Delivery sequence

1. Implement independent importer, source, planner and runtime components.
2. Integrate source quality and planner contracts in MCP tools and formatters.
3. Refactor runtime and HTTP boundaries with existing behavior tests retained.
4. Run combined and backend verification, fix integration failures, update documentation.
5. Commit independent tested changes, publish the feature branch and PR, report verified results.

## Local verification boundary

PostgreSQL and MySQL tests are configured as mandatory in CI. They are skipped
in the local offline suite because the database services are unavailable and
Docker socket access is denied. No live upstream feed, public deployment or
full-feed routing benchmark is claimed by these checks.
