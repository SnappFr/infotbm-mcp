# Reliability and operations

This document describes the implementation in this checkout. Deployment of a
change, successful production traffic, full-feed performance, and permission to
share an upstream credential are separate checks. The historical
[public-launch assessment](public-launch-readiness.md) records the external
questions; its licensing and quota research has not been refreshed here.

## GTFS publication and refresh

The first DB-backed tool call creates the engine and checks the local cache.
Startup, liveness, and readiness probes do not download a feed. A cold caller
waits for the process's single refresh task. If no usable dataset can be made
available, the caller gets an unavailable response rather than partial tables.

An import validates required archive members and publishes table replacement,
metadata, and transactional search changes together. A malformed archive or
mid-import failure rolls back to the previous dataset. Backend-specific search
setup remains best effort; normalized name lookup retains its fallback.
SQLite uses WAL and a busy timeout. Shared PostgreSQL/MySQL instances retain
the database build lock; the importer does not expose committed empty tables.

When valid data exists, callers can read it while the process checks freshness
or imports a replacement in a worker thread. A process owns one refresh task.
The database lock prevents separate processes from publishing competing
imports. Generation metadata invalidates name and mode memos after another
instance publishes a dataset too.

Successful freshness checks use `INFOTBM_GTFS_CHECK_INTERVAL` (3600 seconds by
default). A check that cannot establish freshness uses the separate short
retry path, normally 60 seconds. A refresh exception uses
`INFOTBM_GTFS_RETRY_SECONDS` (60 seconds by default), doubles the delay after
successive failures, applies ±10% jitter and caps the final delay at 900
seconds. Success clears the
failure count. Serving an existing dataset does not prove its freshness.

## Readable and structured MCP results

Tool results retain a text content block and add `structured_content`:

```json
{
  "text": "Readable transport answer",
  "status": "empty",
  "data": [],
  "sources": [
    {
      "source": "gtfsrt:vehicles",
      "status": "empty",
      "observed_at": "2026-10-11T08:00:00+00:00",
      "retrieved_at": "2026-10-11T08:00:01+00:00",
      "age_seconds": 1,
      "stale_after_seconds": 120,
      "detail": null
    }
  ],
  "generated_at": "2026-10-11T08:00:01+00:00",
  "fallback_reason": null
}
```

The example illustrates the fields rather than a captured response. Source
states are `ok`, `empty`, `unavailable`, and `stale`. Overall results can also
be `partial` or `ambiguous`. A valid empty list is different from a failed
source; an optional source outage can coexist with useful data from another
source. Some textual validation responses have `data=null`.

`observed_at` comes from the upstream payload when available. `retrieved_at`
records an actual retrieval; a cache hit preserves it. `generated_at` is the
time this response was built. Missing observation timestamps stay null, so a
successful download is not presented as proof of current observations.
Observation age is recomputed when metadata is read. GTFS-RT alerts use a
300-second stale threshold, while ordinary source observations default to
120 seconds; the threshold is included with each source.

Departure fallback keeps scheduled entries distinguishable from predictions.
Stop-specific GTFS-RT delays take priority over trip-level estimates, which are
identified as estimates. Missing or failed predictions carry a fallback reason.
Bike and parking failures are reported as unavailable rather than as proof
that no station or parking exists. Error details use sanitized source categories
and HTTP status codes, never credential-bearing request URLs.

## HTTP probes and controls

| Endpoint | Meaning | Upstream requests | Authentication |
| --- | --- | --- | --- |
| `GET /health` | Process liveness; returns 200 | None | Public |
| `GET /ready` | Local GTFS availability and known coverage; returns 200 when usable, 503 otherwise | None | Public |
| `GET /metrics` | JSON counters and operational state | None | Bearer required when configured |
| MCP endpoint | Transport tools and protocol requests | Depends on tool and cache | Bearer required when configured |

Readiness does not certify that every realtime feed is healthy or current.
Before the first DB-backed tool initializes the engine, readiness returns 503,
including when a cache file exists on disk. Once initialized, readiness checks
import metadata, stop/route presence and known feed-end coverage. Expired
coverage returns 503; a retained valid dataset after refresh failure can return
200 with a degraded state. Probes never initialize or refresh the feed just
to answer a check.
The Docker health check follows `INFOTBM_PORT` and remains a liveness check.

Metrics are process-local snapshots. They include tool invocation counts,
raised failures and aggregate latency, upstream request/error counts and
duration, cache hits/misses and negative-cache hits, refresh attempts/duration,
and last import duration. Tool timing failures
count raised exceptions; a handled unavailable response is visible through its
quality state rather than necessarily incrementing that exception counter.
Counters reset with the process and do not constitute distributed telemetry.

`INFOTBM_HTTP_TOKEN` enables constant-time bearer comparison using bytes.
Missing, malformed, incorrect and non-ASCII invalid credentials are rejected
with 401. A shared token provides no per-user identity or revocation.
Without a configured token the HTTP endpoints remain open.

`INFOTBM_HTTP_RATE_LIMIT=0` disables rate limiting. A positive value sets a
per-client fixed-minute request budget and a global process budget ten times
larger. Rejection returns 429 and `Retry-After`. `/health` and `/ready` bypass
these limits. Client bookkeeping is bounded to 1024 entries. The public
Docker image and Compose example set 120 requests per minute per client, with a
1200-request global budget. These limits count HTTP requests, including protocol traffic,
not just successful tool calls, and are independent in each server process.

Forwarded addresses are honored only across network peers explicitly covered
by `INFOTBM_TRUSTED_PROXIES`, a comma-separated list of IP CIDRs. The default
empty list ignores `X-Forwarded-For`. Configure only the actual trusted proxy
networks and apply deployment-wide limits at the proxy when multiple instances
share upstream credentials.

Text arguments have length bounds, geographic inputs have coordinate bounds,
and time/date inputs are validated before source queries. The asynchronous
upstream concurrency budget is `INFOTBM_UPSTREAM_CONCURRENCY=8` per process.
It covers source HTTP GET requests, not the synchronous GTFS HEAD/download
worker. The process refresh task and database build lock bound that separate
maintenance path.

## Upstream caches

Identical concurrent requests are coalesced by cache key. Each source cache
defaults to 1024 retained success/failure entries. Active users pin their
per-key lock until the last waiter exits. In-flight work can temporarily exceed
the retained-entry budget. Failures use a short negative TTL, five seconds by
default, rather than a normal success TTL. Caches and source-quality registries
are process-local and are not shared between instances.

SIRI stop monitoring uses 15 seconds; line discovery uses one hour. SIRI
check-status and SAEIV vehicle retrieval are cached too. GTFS-RT vehicles and
trip updates use `INFOTBM_VEHICLES_TTL=15`, and alerts use
`INFOTBM_ALERTS_TTL=30`. Bike and parking success results use 60 seconds.
Address lookups use ten minutes, in memory only: their keys are what users
typed, so this cache trades hit rate for not retaining personal data.
Retrieval caches do not erase observation-age checks.

## Scheduled journey planning

`plan_trip` accepts an origin and destination, a service date, and either
`departure_time` or `arrival_time`. The two time arguments are mutually
exclusive. With neither supplied, the query starts now. Service dates use
Europe/Paris and roll over at 04:00; a supplied clock time before 04:00 denotes
the night after that service date. Internal comparisons use GTFS service-day
seconds, so `24:30:00` remains later than `23:50:00`.

| Option | Default | Meaning |
| --- | --- | --- |
| `min_transfer_seconds` | 120 | Buffer added to walking time, between 0 and 1800 seconds |
| `max_walk_meters` | 0 | Disable unrelated-stop walks; sibling platforms still allow up to 250 estimated metres. A positive value sets the cap for all walks, up to 2000 metres |
| `walking_speed_mps` | 1.4 | Metres per second used for walks, between 0.5 and 3 |
| `max_transfers` | 1 | Vehicle changes, between zero and three |

Walking distance is the great-circle platform distance multiplied by 1.3;
walking seconds are rounded up before adding the transfer buffer. Unknown
coordinates cannot support a walk between different platforms. This estimate
has no street network, pathway, obstacle or accessibility information.

Depart-after results prefer earliest arrival, then fewer changes, then latest
departure. Arrival-by results prefer latest departure before the deadline,
then fewer changes, then earliest arrival. Repeated trips and consecutive
changes to the same route are excluded. Published alerts for used lines are
shown alongside the scheduled itinerary; an alert is not itself proof that a
specific trip is cancelled.

Forward boarding spans two hours from the first real departure, with up to
another two hours for arrival. Arrival-by searches four hours before the last
destination arrival at or before the deadline. A depart-after request may
retry once on the next service date and labels that rollover; arrival-by
does not replace a missed deadline with a next-day departure.

Each search uses at most four vehicle rounds and the following implementation
budgets:

| Budget | Maximum |
| --- | --- |
| Trips per round | 256 |
| Stop-time rows per load | 16,384 complete rows, plus one overflow check; a truncated trip is discarded |
| Frontier platforms | 128 |
| Transfer-stop candidates | 1024 |
| Connections per frontier platform | 512 |
| Retained labels / completed candidates | 2048 |
| Expansion operations per round | 32,768 |

These limits bound computation and memory rather than guarantee exhaustive
routing on a full feed. A dense frontier or a journey outside the time window
can be omitted. Tests use synthetic offline feeds; a production full-feed
benchmark remains a separate task.

Exact stop identifiers, stop codes and normalized names retain their resolution
priority. A partial name matching several served physical groups returns up to
five alternatives with names and usable platform identifiers. The caller must
choose one instead of accepting an arbitrary geographical match.

## Verification and remaining public-launch work

The offline suite mocks upstream HTTP. Required CI backend jobs provision
PostgreSQL 17 and MySQL 8.4 and use `INFOTBM_REQUIRE_DB=1` so unavailable drivers
or services fail instead of skip. Backend tests cover import rollback,
concurrent readers and lock/search behavior. Local optional-backend runs can
still skip unreachable databases; that is not evidence of a successful backend
validation. CI also builds the container without publishing it.

Upstream quota, credential-sharing permission, licence attribution and public
branding questions remain separate from these code changes. No GBFS or
anonymous parking source migration is implemented here. A public deployment
still needs a reviewed credential policy and proxy configuration.
