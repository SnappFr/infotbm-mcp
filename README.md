# infotbm-mcp

![Python](https://img.shields.io/badge/Python-3.12+-blue?logo=python&logoColor=white)
![FastMCP](https://img.shields.io/badge/FastMCP-2.0-orange)
![License](https://img.shields.io/badge/License-MIT-green)
![uv](https://img.shields.io/badge/managed%20with-uv-purple)

An MCP (Model Context Protocol) server giving an LLM access to the TBM
network of Bordeaux Métropole: tram, bus and the BatCub river shuttles. Ask
for the next departure at a stop, browse a line's timetable, or check where
a vehicle currently is, in natural language, without knowing a single GTFS
identifier.

Personal project, built on [FastMCP](https://gofastmcp.com), Python 3.12+,
managed with [uv](https://docs.astral.sh/uv/).

## 🚀 Features

| Feature | Description |
| --- | --- |
| 🔎 Name-based stop lookup | Search by name, code, or GPS position, no GTFS id required |
| 🕐 Real-time departures | Live SIRI-Lite data, merged across every platform of a stop |
| 📅 Static timetables | Scheduled first/last departure for any date the feed covers |
| 🚋 Line browsing | List every line and every stop it serves, per direction |
| 📍 Live vehicle positions | Where a tram, bus, or boat is right now, optionally near a stop |
| ⚠️ Service alerts | Current disruptions, published per line |
| 🩺 Feed health | Freshness of every upstream source and the local cache, in one call |
| 💡 Task prompts | Five ready-made prompts for the usual questions, from "next departures" to "last tram home" |
| 🗄️ Multi-database cache | SQLite by default, PostgreSQL and MySQL supported |
| 🔓 Zero-configuration | Ships with a public API key; runs out of the box |

## 🔧 Tools

Eight MCP tools, all returning plain text (roughly a third of the tokens of
JSON, and it reads back verbatim).

| Tool | Parameters | Description |
| --- | --- | --- |
| `find_stop` | `query`, `latitude`, `longitude`, `radius_m`, `limit` | Find a stop by name/code or list stops near a position |
| `next_departures` | `stop`, `line`, `direction`, `limit` | Next real-time departures at a stop, falling back to the timetable when nothing is live |
| `list_lines` | `mode` | List every line, grouped by mode (`tram`, `bus`, `boat`) |
| `line_stops` | `line`, `direction` | List the stops served by a line, in order, per direction |
| `timetable` | `stop`, `service_date`, `line`, `direction`, `limit` | Scheduled timetable at a stop for a given date, with first/last departure |
| `vehicle_positions` | `line`, `near_stop` | Current vehicle positions, optionally filtered by line or proximity |
| `service_alerts` | `line` | Current disruptions on the network |
| `feed_status` | none | Freshness of every data source and the state of the local cache |

Start with `find_stop` when a user names a place: the identifiers it
returns are what every other tool expects. A stop name such as
"Quinconces" covers several platforms; the server resolves it to the group
of platforms a passenger actually means and queries all of them at once.

## 💡 Prompts

Five MCP prompts wrap the tools into the tasks people actually have. They are
plain text templates, so a client can fetch one instantly, before the GTFS
cache has even been built.

| Prompt | Arguments | Answers |
| --- | --- | --- |
| `departures_brief` | `stop`, `line`, `direction` | "What's leaving Quinconces in the next few minutes?" |
| `last_service` | `stop`, `direction`, `line`, `service_date` | "Can I still get home tonight, and when does the last one leave?" |
| `line_status` | `line` | "Is tram B running normally right now?" |
| `around_here` | `latitude`, `longitude`, `radius_m` | "What can I catch from where I'm standing?" |
| `plan_route` | `origin`, `destination` | "How do I get from A to B?" |

There is no routing engine behind `plan_route`: it tells the model to build a
route from the lines serving each end, and to admit when the data does not
yield one rather than invent a connection.

## 📡 Data sources

All data comes from Keolis/Mecatran (`bdx.mecatran.com`), official and
published under Licence Ouverte:

| Source | Format | Content |
| --- | --- | --- |
| GTFS static | ZIP, ~19.5 MB | 202 lines, 7,403 stops, 50,822 trips, 2,027,349 stop times, regenerated daily |
| GTFS-RT | Protobuf | Vehicle positions, delays, service alerts |
| SIRI-Lite 2.0 | XML/JSON | Next departures per stop |

The Mecatran API key is public
(`opendata-bordeaux-metropole-flux-gtfs-rt`) and shipped as the default, so
the server works with zero configuration. One quirk to know: the same
credential is sent as `apiKey` on GTFS endpoints and as `AccountKey` on
SIRI endpoints, a genuine inconsistency between the two services rather
than a bug here.

An optional source adds detail to vehicle positions: Bordeaux Métropole's
SAEIV, via the XtraData API on `data.bordeaux-metropole.fr`. It supplies
the delay in seconds and wheelchair accessibility. It needs a personal key
in `BM_API_TOKEN`, requested at
[data.bordeaux-metropole.fr/opendata/key](https://data.bordeaux-metropole.fr/opendata/key).
Without it, everything else works identically.

The GTFS cache builds lazily, on the first tool call that needs it
(roughly half a minute), never at startup. Refreshes are cheap: the server
compares the upstream ETag with a `HEAD` request rather than downloading
the feed again. Mecatran's endpoint always answers `200 OK` and ignores
`If-None-Match`, so a conditional `GET` is not an option.

### Known limits

- No route/itinerary calculation: out of scope, and `transfers.txt` is
  absent from the feed anyway.
- Service alerts are published per line, never per stop.
- Vehicle occupancy (crowding) is never reported by the feed.
- Bike-share (GBFS) and park-and-ride are not exposed yet.

## 📦 Installation

```bash
git clone <this-repository>
cd infotbm-mcp
uv sync
```

Runs with zero configuration: the public Mecatran key ships as the
default. Optional environment variables are documented below.

### Declare it in Claude Code

```bash
claude mcp add infotbm -- uv --directory /path/to/infotbm-mcp run infotbm-mcp
```

Replace `/path/to/infotbm-mcp` with the checkout path. Claude Code then
starts the server over stdio on demand.

## ⚙️ Configuration

All configuration is environment variables, read in
`src/infotbm_mcp/config.py`.

| Variable | Default | Description |
| --- | --- | --- |
| `TBM_API_KEY` | public Mecatran key | Override only if Keolis rotates the shared key |
| `BM_API_TOKEN` | unset | Personal XtraData key enabling SAEIV enrichment (delay, PMR) |
| `DATABASE_URL` | SQLite in `INFOTBM_CACHE_DIR` | SQLAlchemy URL: SQLite, PostgreSQL, or MySQL |
| `INFOTBM_CACHE_DIR` | `$XDG_CACHE_HOME/infotbm-mcp` (or `~/.cache/infotbm-mcp`) | Directory for the downloaded GTFS archive and default SQLite file |
| `INFOTBM_VEHICLES_TTL` | `15` | Seconds a GTFS-RT vehicle-position response stays cached |
| `INFOTBM_ALERTS_TTL` | `30` | Seconds a GTFS-RT service-alert response stays cached |
| `INFOTBM_HTTP_TIMEOUT` | `30` | Per-request timeout, in seconds, for every upstream call |
| `INFOTBM_LOG_LEVEL` | `INFO` | Log level, printed to stderr in colour |

Measured import times for the full feed, one process per backend:

| Backend | Import time | Database size |
| --- | --- | --- |
| SQLite | 15.8 s | 330 MB |
| PostgreSQL | 42.6 s | 345 MB |
| MySQL | 37.1 s | 452 MB |

Timetable queries answer in 25 to 54 ms depending on the engine, once the
cache is built.

## 💬 Example questions

Once wired into an assistant, these work in plain French or English:

- "Quand passe le prochain tram à Quinconces ?"
- "What time does the last bus 11 towards Pessac run on Sunday?"
- "Où est le tram B en ce moment ?"
- "Y a-t-il des perturbations sur la ligne C ?"
- "Liste les arrêts de la ligne A dans les deux sens."
- "Is the TBM feed up to date right now?"

## 🧪 Tests

```bash
uv run pytest                        # unit tests, SQLite only
uv run pytest -m network              # tests that hit the live Mecatran API
```

Tests marked `db` need PostgreSQL and MySQL, started on tmpfs via
`compose.test.yaml`:

```bash
docker compose -f compose.test.yaml up -d --wait
DATABASE_URL=postgresql+psycopg://tbm:tbm@localhost:5432/tbm uv run pytest -m db
DATABASE_URL=mysql+pymysql://tbm:tbm@localhost:3306/tbm uv run pytest -m db
docker compose -f compose.test.yaml down -v
```

## 🏗️ Architecture

```mermaid
flowchart TB
    User[LLM / MCP client] --> Server[FastMCP server<br/>8 tools, 5 prompts]

    subgraph Resolution
        Server --> Resolve[resolve.py<br/>name to platform group]
    end

    subgraph "Data sources (bdx.mecatran.com)"
        GTFSStatic[GTFS static ZIP<br/>daily]
        GTFSRT[GTFS-RT<br/>protobuf]
        SIRI[SIRI-Lite 2.0<br/>next departures]
    end

    subgraph Optional
        SAEIV[SAEIV XtraData<br/>data.bordeaux-metropole.fr]
    end

    Resolve --> Cache[(SQLite / PostgreSQL / MySQL<br/>lazy-built GTFS cache)]
    GTFSStatic -->|import| Cache
    Server --> GTFSRT
    Server --> SIRI
    Server --> SAEIV
    SAEIV -.->|delay, PMR| Server
```

## 📝 License

MIT, see [LICENSE](LICENSE).

Made by Grégoire Compagnon (obeone)
