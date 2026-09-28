# Public launch readiness

Assessment of whether the HTTP transport can be opened to the general public,
written on 2026-09-27 against `main` at `c3b4146`. File and line references
point at that commit; re-check them before acting, the code will move.

**Verdict: no-go for now.** Nothing blocks a public launch on legal grounds.
Four code defects and one credential issue do, plus two questions only the
upstream producers can answer.

## 1. Upstream terms and limits (needs action)

### Mecatran: GTFS, GTFS-RT, SIRI-Lite

- All three feeds belong to one transport.data.gouv.fr dataset,
  [Réseau urbain et scolaire TBM](https://transport.data.gouv.fr/datasets/offres-de-services-bus-tram-et-scolaire-au-format-gtfs-gtfs-rt-siri-lite-1),
  published by Bordeaux Métropole under **Licence Ouverte v1.0**.
- Resources: GTFS [83024](https://transport.data.gouv.fr/resources/83024),
  GTFS-RT trip updates [83025](https://transport.data.gouv.fr/resources/83025),
  vehicle positions [83026](https://transport.data.gouv.fr/resources/83026),
  alerts [83027](https://transport.data.gouv.fr/resources/83027), SIRI-Lite
  stop-monitoring [83031](https://transport.data.gouv.fr/resources/83031),
  producer SIRI-Lite documentation [83034](https://transport.data.gouv.fr/resources/83034).
- The shared key is `opendata-bordeaux-metropole-flux-gtfs-rt`, the one
  resource 83025 publishes. No rate limit or quota is published for it,
  neither on transport.data.gouv.fr nor by Mecatran.
- Mecatran defers the question to the network: "check with your agency
  regarding terms of service (rate limiting, key transferability)"
  ([Urbiplan dev guide](https://pub.mecatran.com/docs/urbiplan_dev_guide_en.html)).
- Redistribution through a third-party service is allowed by the licence.
  Nothing on the dataset page or in the
  [PAN user obligations](https://doc.transport.data.gouv.fr/le-point-d-acces-national/cadre-juridique/obligations-des-utilisateurs-de-donnees)
  forbids it.
- Producer contact: Keolis Bordeaux Métropole Mobilités (KB2M, SIREN
  908286636), operator of the network and publisher of infotbm.com
  ([ART decision 2024-073](https://www.legifrance.gouv.fr/jorf/id/JORFTEXT000050716324)).
  No direct address was found; go through the dataset's contact form on
  transport.data.gouv.fr.

**Action:** ask KB2M for a dedicated key and its ceiling before launch.

### Bordeaux Métropole XtraData (`BM_API_TOKEN`)

- Keys are granted by manual request
  ([demande de clé](https://opendata.bordeaux-metropole.fr/pages/demande-cle/)).
  No quota figures and no terms of use covering a personal key behind a
  public service were found.
- Layers used: `SV_LIGNE_A`, `SV_VEHIC_P` (SAEIV enrichment), `CI_VCUB_P`,
  `ST_PARK_P`.

**Action:** do not expose a personal token through a public instance.

### Keyless alternatives

- Bikes: GBFS on transport.data.gouv.fr,
  [station-le-velo-en-temps-reel-1](https://transport.data.gouv.fr/datasets/station-le-velo-en-temps-reel-1),
  and the GBFS export of
  [ci_vcub_p](https://opendata.bordeaux-metropole.fr/explore/dataset/ci_vcub_p/)
  (refreshed every 2 min 30 s).
- Car parks and P+R:
  [st_park_p](https://opendata.bordeaux-metropole.fr/explore/dataset/st_park_p/)
  through the anonymous Opendatasoft API. Opendatasoft enforces a daily,
  per-portal quota reported in `X-RateLimit-*` headers and answers 429 once
  it is spent ([Opendatasoft API docs](https://help.opendatasoft.com/apis/ods-search-v1/));
  the figure configured for this portal is not published.
- Vehicles: no open equivalent of `SV_VEHIC_P` was confirmed. GTFS-RT vehicle
  positions cover the essentials.

**Action:** in public mode, move `bike_stations` and `park_and_ride` to these
sources and disable SAEIV enrichment.

### Search keywords used

| Keywords | Result |
| --- | --- |
| `transport.data.gouv.fr TBM Bordeaux GTFS Keolis dataset` | dataset and resource pages |
| `transport.data.gouv.fr TBM Bordeaux SIRI Lite dataset` | Licence Ouverte v1.0, SIRI-Lite resources |
| `bdx.mecatran.com API key rate limit terms of use` | no Mecatran-side limit, deferred to the agency |
| `data.bordeaux-metropole.fr XtraData API clé quotas conditions utilisation` | key request form, no figures |
| `opendata.bordeaux-metropole.fr ci_vcub_p licence` | ODbL, GBFS export |
| `transport.data.gouv.fr GBFS VCub Bordeaux vélo libre-service` | keyless GBFS dataset |
| `opendatasoft API anonymous rate limit quota` | daily per-portal quota, no Bordeaux figure |
| `TBM marque INPI Bordeaux Métropole Keolis dépôt marque` | company register only, marks register not queried |

## 2. Data licences (needs action)

| Data | Licence | Obligation |
| --- | --- | --- |
| GTFS, GTFS-RT, SIRI-Lite (TBM network) | [Licence Ouverte v1.0](https://www.etalab.gouv.fr/licence-ouverte-open-licence/) | cite the source and the date of last update; no share-alike |
| Bikes, car parks, SAEIV (Bordeaux Métropole) | [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1_0/) | attribution and licence notice; share-alike only if a derived database is republished, not for live pass-through answers |

The README cites Licence Ouverte (`README.md:124-125`) without version or
date, and does not mention ODbL. Suggested attribution, for the README and
the `feed_status` output:

> Données TBM (horaires, temps réel) : Bordeaux Métropole / Keolis Bordeaux
> Métropole Mobilités, via transport.data.gouv.fr, Licence Ouverte v1.0.
> Mise à jour : <feed_meta.imported_at>.
>
> Données vélos et parkings : Bordeaux Métropole, licence ODbL 1.0,
> opendata.bordeaux-metropole.fr.

## 3. Upstream load (acceptable, two gaps)

Caches are keyed per request and coalesce concurrent misses on the same key
(`cache.py:103-113`), so load grows with the number of distinct platforms
queried, not with the number of users.

| Tool | Cold cache | Warm cache |
| --- | --- | --- |
| `next_departures` | up to 9: 1 to 6 SIRI stop-monitoring (one per platform, `DEFAULT_GROUP_SIZE`), lines-discovery, alerts, trip updates when SIRI returns nothing | 0 |
| `vehicle_positions` | 1 GTFS-RT; with a token, plus `SV_LIGNE_A` and `SV_VEHIC_P` | 1 per call with a token (`SV_VEHIC_P` uncached) |
| `service_alerts` | 1 | 0 |
| `bike_stations`, `park_and_ride` | 1 XtraData layer | 0 |
| `feed_status` | 3 GTFS-RT, 1 SIRI check-status | 1 per call (check-status uncached) |
| `find_stop`, `list_lines`, `line_stops`, `timetable`, `plan_trip` | 0 | 0 |

On top of that, `get_engine()` sends one HEAD per
`INFOTBM_GTFS_CHECK_INTERVAL` (every 60 s while unverified), and a full
download on an empty database.

| Cache | TTL | Failures cached |
| --- | --- | --- |
| SIRI stop-monitoring | 15 s (`siri.py:40`) | no |
| SIRI lines-discovery | 3600 s | no |
| GTFS-RT vehicles, trip updates | 15 s (`config.py:90`) | no |
| GTFS-RT alerts | 30 s (`config.py:91`) | no |
| XtraData bikes, car parks | 60 s | yes, `[]` for 60 s |
| SAEIV `SV_LIGNE_A` | 3600 s | no |

All caches are in-process, unbounded in size, and not shared between
instances.

Estimate for N users each calling `next_departures` once a minute on
distinct stops (2 platforms per stop on average, 6 at worst):

| N | Upstream requests |
| --- | --- |
| 10 | about 22/min |
| 100 | about 200/min (3.4/s) |
| 1000 | about 2000/min (33/s), 100/s worst case |

On one popular stop the load caps at about 26/min whatever N is.

**Action:** cache `feed_status`'s SIRI check-status (`siri.py:377`) and
`SV_VEHIC_P` (`saeiv.py:251`) for 15 to 30 s.

## 4. Server hardening

### Blockers

1. **No rate limiting.** Nothing in `src/` adds one. fastmcp 4.0.5 ships
   `RateLimitingMiddleware`, but without `get_client_id` it uses a single
   global bucket.
   Fix: per-IP limits at the reverse proxy (Traefik `RateLimit` or nginx
   `limit_req`), plus the middleware keyed on the client IP from
   `X-Forwarded-For`. The in-process limiter is what protects the upstream
   quota, which the proxy cannot see.
2. **Text parameters have no length bound** (`query`, `stop`, `origin`,
   `destination`, `near`, `near_stop`, `line`, `direction`). They feed a
   `LIKE '%…%'` scan (`resolve.py:248`) and one FTS5 prefix term per token
   (`search.py:277`); a 1 MB argument becomes thousands of terms.
   Fix: `Field(max_length=100)` on every string parameter.
3. **Upstream URLs, API key included, are returned to clients.**
   `str(httpx.HTTPStatusError)` contains the full URL with `apiKey` or
   `AccountKey`. It is wrapped at `siri.py:210` and `gtfs_rt.py:141`, then
   returned verbatim at `server.py:1192`, `server.py:1340` and in
   `feed_status`. `loader.py:146` also logs the HEAD URL. Harmless with
   today's public key, a leak once a dedicated key is configured through
   `TBM_API_KEY`.
   Fix: build error messages from status code and endpoint only, log without
   the query string, and set `FastMCP(..., mask_error_details=True)`.
4. **A failed import re-downloads the 19.5 MB feed on every call.** When
   `_check_feed` raises, `_next_check_at` is never set (`server.py:384`
   versus `server.py:397`).
   Fix: set a backoff (about 5 min) in a `try/finally`, with a regression
   test.

### Needs action

- **Auth.** One shared token, not revocable per user.
  `hmac.compare_digest` on `str` raises `TypeError` on a non-ASCII header,
  hence a 500 (`server.py:180`); compare bytes instead. For a public
  instance, prefer anonymous access behind rate limiting; move to fastmcp's
  `JWTVerifier` or an OAuth proxy provider only if callers ever need to be
  identified. `StaticTokenVerifier` is documented as not for production.
- **`_engine_lock` is held during the HEAD** (up to 30 s) and during a full
  import (`server.py:376`), which stalls every tool, real-time ones
  included. Check the deadline before taking the lock.
- **The import is not atomic.** The `DELETE` is committed before the
  inserts (`loader.py:332-335`), so other instances on a shared Postgres
  serve empty tables meanwhile. Load into shadow tables and swap, or use one
  transaction.
- **SQLite runs without WAL or `busy_timeout`.** Fine for one instance; use
  the supported Postgres backend for more.
- **Observability.** `/health` is liveness only, by design. Add a `/ready`
  that checks `feed_meta.imported_at`, per-tool timing, and counters for
  upstream calls and cache hits. The Dockerfile `HEALTHCHECK` hardcodes port
  8000 (`Dockerfile:75-76`) and breaks if `INFOTBM_PORT` changes.

### Already fine

- `plan_trip` is bounded: 2 h search window, one next-day retry at most.
- `limit`, `radius_m` and `direction` have numeric bounds.
- SQL is Core or bound `text()`, `normalize_name` strips `%`, `_` and FTS
  operators, and no URL is ever built from user input: no injection, no SSRF.
- No tool argument can trigger an import outside the `get_engine` schedule.
- The image runs as non-root uid 10001 with a `/data` volume.

## 5. Naming (needs action)

infotbm.com is TBM's official site, published by KB2M (ART decision above).
A public service called "infotbm" reads as official. Whether "TBM" is a
registered mark was not checked against the INPI marks register.

**Action:** give the public endpoint a neutral name (for example
`bordeaux-transit-mcp`) and state that it is not affiliated with TBM or
Keolis. Renaming the PyPI package itself would be a breaking change and is
not required for this.

## Go/no-go checklist

Blockers, in order:

1. Strip URLs and keys from error messages and logs; enable
   `mask_error_details`.
2. Back off after a failed import.
3. `max_length` on every text parameter.
4. Per-IP rate limiting at the proxy and in-process.
5. Drop the personal XtraData token in public mode; serve bikes and car
   parks from the keyless GBFS and Opendatasoft sources.

Before or shortly after launch:

6. Ask KB2M for a dedicated key and a documented ceiling.
7. Licence Ouverte v1.0 and ODbL attribution in the README and
   `feed_status`.
8. Neutral public name and a non-affiliation notice.
9. Non-blocking freshness check and atomic import (required before running
   more than one instance).
10. `/ready`, metrics, caches for `feed_status` and `SV_VEHIC_P`.

## Open questions

- Actual rate limit on the shared Mecatran key.
- Whether a personal XtraData key may back a public service.
- Anonymous Opendatasoft quota on opendata.bordeaux-metropole.fr.
- INPI status of the "TBM" mark and any brand-use clause in infotbm.com's
  legal notice.
