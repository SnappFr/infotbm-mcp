"""Shared fixtures and constants for the infotbm-mcp test suite.

The centrepiece is :func:`mini_gtfs_engine`, a small synthetic GTFS dataset
built directly against :mod:`infotbm_mcp.db.schema` (no ZIP, no download, no
network) so the resolution and query logic can be exercised without touching
a 20 MB real feed. The dataset is deliberately small, but built to be
*interesting*:

- One tram line ("B", route 60) with two directions, and one bus line ("11").
- Two more routes ("70" tram, "99" bus) that share the same short name "C",
  used only to test that an ambiguous short name is not silently resolved to
  one mode.
- A parent station ("Quinconces") with two served platforms (unevenly, so
  ranking by service volume is meaningful) and one platform with no service
  at all (which must never be offered as a result).
- An unrelated, isolated stop that happens to share the station's display
  name, standing in for the real-world case of two unrelated places called
  "Quinconces". Its stop_code is deliberately set to collide with another
  stop's stop_id, to catch a resolver that checks stop_code before stop_id.
- Two near-homonym stops ("Gambetta" and "Gambetta - Madère") to test that an
  exact name match is preferred over a partial one.
- A weekday calendar and a Sunday calendar, plus one calendar_dates exception
  of each type (a holiday cancelling weekday service, a special Saturday
  running the Sunday timetable).
- Departures that cross midnight (23:50:00, 24:08:51, 25:22:31 at the same
  platform), which is the single most error-prone detail in any code that
  sorts GTFS times: a naive numeric or clock-based sort places 24:08 before
  23:50.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

from infotbm_mcp.db import schema
from infotbm_mcp.db.search import normalize_name

# --- Stops -----------------------------------------------------------------
STATION_ID = "STATION1"
PLAT_A_ID = "PLAT_A"
PLAT_B_ID = "PLAT_B"
PLAT_C_ID = "PLAT_C"  # A platform of the station with no service at all.
ISOLATED_ID = "ISOLATED1"  # Homonym of the station, unrelated stop.
GAMBETTA1_ID = "GAMBETTA1"
GAMBETTA2_ID = "GAMBETTA2"
BUS_STOP1_ID = "STOP_BUS1"
BUS_STOP2_ID = "STOP_BUS2"
PESSAC_ID = "STOP_PESSAC"

STATION_NAME = "Quinconces"
GAMBETTA1_NAME = "Gambetta"
GAMBETTA2_NAME = "Gambetta - Madère"

# --- Routes ------------------------------------------------------------------
TRAM_ROUTE_ID = "60"
TRAM_SHORT_NAME = "B"
BUS_ROUTE_ID = "11"
BUS_SHORT_NAME = "11"
# Two routes sharing one short name across two different modes, so
# resolve.mode_lookup has an ambiguous name to reject.
AMBIGUOUS_TRAM_ROUTE_ID = "70"
AMBIGUOUS_BUS_ROUTE_ID = "99"
AMBIGUOUS_SHORT_NAME = "C"

# --- Calendar ----------------------------------------------------------------
WEEKDAY_SERVICE = "WEEKDAY"
SUNDAY_SERVICE = "SUNDAY"

WEEKDAY_DATE = date(2026, 9, 15)  # Tuesday: plain weekday service, no exception.
SUNDAY_DATE = date(2026, 9, 20)  # Sunday: plain Sunday service, no exception.
HOLIDAY_DATE = date(2026, 12, 25)  # Friday: weekday service cancelled by exception.
SPECIAL_SATURDAY_DATE = date(2026, 12, 26)  # Saturday: Sunday service added by exception.


def populate_mini_gtfs(engine: sa.engine.Engine) -> None:
    """Fill a freshly created GTFS schema with the mini dataset.

    Reused directly by ``tests/test_db_backends.py`` so the exact same
    dataset (and therefore the exact same expected results) is loaded on
    SQLite, PostgreSQL and MySQL alike.

    Parameters
    ----------
    engine : sqlalchemy.engine.Engine
        Target database. Its core tables must already exist (see
        :func:`infotbm_mcp.db.schema.create_core_tables`) and be empty.
    """

    def st(trip_id: str, stop_id: str, hhmmss: str, seq: int) -> dict:
        """Build one stop_times row with equal arrival and departure time."""
        return {
            "trip_id": trip_id,
            "stop_id": stop_id,
            "arrival_time": hhmmss,
            "departure_time": hhmmss,
            "stop_sequence": seq,
        }

    with engine.begin() as conn:
        conn.execute(sa.insert(schema.feed_meta).values(id=1))

        conn.execute(
            sa.insert(schema.agency).values(
                agency_id="TBM",
                agency_name="TBM",
                agency_url=None,
                agency_timezone="Europe/Paris",
            )
        )

        conn.execute(
            sa.insert(schema.routes),
            [
                {
                    "route_id": TRAM_ROUTE_ID,
                    "agency_id": "TBM",
                    "route_short_name": TRAM_SHORT_NAME,
                    "route_long_name": "Quinconces - Pessac Centre",
                    "route_type": 0,
                    "route_color": "CE0058",
                },
                {
                    "route_id": BUS_ROUTE_ID,
                    "agency_id": "TBM",
                    "route_short_name": BUS_SHORT_NAME,
                    "route_long_name": "Cours de la Marne - Bègles",
                    "route_type": 3,
                    "route_color": "5A5A5A",
                },
                {
                    "route_id": AMBIGUOUS_TRAM_ROUTE_ID,
                    "agency_id": "TBM",
                    "route_short_name": AMBIGUOUS_SHORT_NAME,
                    "route_long_name": "Ambiguous tram sharing a bus's short name",
                    "route_type": 0,
                    "route_color": None,
                },
                {
                    "route_id": AMBIGUOUS_BUS_ROUTE_ID,
                    "agency_id": "TBM",
                    "route_short_name": AMBIGUOUS_SHORT_NAME,
                    "route_long_name": "Ambiguous bus sharing a tram's short name",
                    "route_type": 3,
                    "route_color": None,
                },
            ],
        )

        conn.execute(
            sa.insert(schema.calendar),
            [
                {
                    "service_id": WEEKDAY_SERVICE,
                    "monday": 1,
                    "tuesday": 1,
                    "wednesday": 1,
                    "thursday": 1,
                    "friday": 1,
                    "saturday": 0,
                    "sunday": 0,
                    "start_date": "20260101",
                    "end_date": "20261231",
                },
                {
                    "service_id": SUNDAY_SERVICE,
                    "monday": 0,
                    "tuesday": 0,
                    "wednesday": 0,
                    "thursday": 0,
                    "friday": 0,
                    "saturday": 0,
                    "sunday": 1,
                    "start_date": "20260101",
                    "end_date": "20261231",
                },
            ],
        )

        conn.execute(
            sa.insert(schema.calendar_dates),
            [
                # Christmas: no weekday service despite it being a Friday.
                {"service_id": WEEKDAY_SERVICE, "date": "20261225", "exception_type": 2},
                # Boxing Day Saturday: runs the Sunday timetable as a one-off.
                {"service_id": SUNDAY_SERVICE, "date": "20261226", "exception_type": 1},
            ],
        )

        conn.execute(
            sa.insert(schema.stops),
            [
                {
                    "stop_id": STATION_ID,
                    "stop_code": None,
                    "stop_name": STATION_NAME,
                    "name_normalized": normalize_name(STATION_NAME),
                    "stop_lat": 44.8412,
                    "stop_lon": -0.5732,
                    "location_type": 1,
                    "parent_station": None,
                },
                {
                    "stop_id": PLAT_A_ID,
                    "stop_code": "QUIA",
                    "stop_name": "Quinconces - Quai A",
                    "name_normalized": normalize_name("Quinconces - Quai A"),
                    "stop_lat": 44.8413,
                    "stop_lon": -0.5731,
                    "location_type": 0,
                    "parent_station": STATION_ID,
                },
                {
                    "stop_id": PLAT_B_ID,
                    "stop_code": "QUIB",
                    "stop_name": "Quinconces - Quai B",
                    "name_normalized": normalize_name("Quinconces - Quai B"),
                    "stop_lat": 44.8411,
                    "stop_lon": -0.5733,
                    "location_type": 0,
                    "parent_station": STATION_ID,
                },
                {
                    "stop_id": PLAT_C_ID,
                    "stop_code": "QUIC",
                    "stop_name": "Quinconces - Quai C",
                    "name_normalized": normalize_name("Quinconces - Quai C"),
                    "stop_lat": 44.8410,
                    "stop_lon": -0.5734,
                    "location_type": 0,
                    "parent_station": STATION_ID,
                },
                {
                    # Homonym: same display name as the station, but a
                    # separate, unrelated stop. stop_code deliberately
                    # collides with PLAT_A's stop_id, so that resolving
                    # "PLAT_A" only comes out right if an exact stop_id match
                    # is tried before a stop_code match.
                    "stop_id": ISOLATED_ID,
                    "stop_code": PLAT_A_ID,
                    "stop_name": STATION_NAME,
                    "name_normalized": normalize_name(STATION_NAME),
                    "stop_lat": 44.85,
                    "stop_lon": -0.60,
                    "location_type": 0,
                    "parent_station": None,
                },
                {
                    "stop_id": GAMBETTA1_ID,
                    "stop_code": None,
                    "stop_name": GAMBETTA1_NAME,
                    "name_normalized": normalize_name(GAMBETTA1_NAME),
                    "stop_lat": 44.84,
                    "stop_lon": -0.57,
                    "location_type": 0,
                    "parent_station": None,
                },
                {
                    "stop_id": GAMBETTA2_ID,
                    "stop_code": None,
                    "stop_name": GAMBETTA2_NAME,
                    "name_normalized": normalize_name(GAMBETTA2_NAME),
                    "stop_lat": 44.845,
                    "stop_lon": -0.575,
                    "location_type": 0,
                    "parent_station": None,
                },
                {
                    "stop_id": BUS_STOP1_ID,
                    "stop_code": None,
                    "stop_name": "Cours de la Marne",
                    "name_normalized": normalize_name("Cours de la Marne"),
                    "stop_lat": 44.83,
                    "stop_lon": -0.56,
                    "location_type": 0,
                    "parent_station": None,
                },
                {
                    "stop_id": BUS_STOP2_ID,
                    "stop_code": None,
                    "stop_name": "Bègles Terminus",
                    "name_normalized": normalize_name("Bègles Terminus"),
                    "stop_lat": 44.80,
                    "stop_lon": -0.55,
                    "location_type": 0,
                    "parent_station": None,
                },
                {
                    "stop_id": PESSAC_ID,
                    "stop_code": None,
                    "stop_name": "Pessac Centre",
                    "name_normalized": normalize_name("Pessac Centre"),
                    "stop_lat": 44.80,
                    "stop_lon": -0.63,
                    "location_type": 0,
                    "parent_station": None,
                },
            ],
        )

        conn.execute(
            sa.insert(schema.trips),
            [
                {
                    "trip_id": "B_WD_D0_1",
                    "route_id": TRAM_ROUTE_ID,
                    "service_id": WEEKDAY_SERVICE,
                    "trip_headsign": "Pessac Centre",
                    "direction_id": 0,
                },
                {
                    "trip_id": "B_WD_D0_2",
                    "route_id": TRAM_ROUTE_ID,
                    "service_id": WEEKDAY_SERVICE,
                    "trip_headsign": "Pessac Centre",
                    "direction_id": 0,
                },
                {
                    "trip_id": "B_WD_D0_3",
                    "route_id": TRAM_ROUTE_ID,
                    "service_id": WEEKDAY_SERVICE,
                    "trip_headsign": "Pessac Centre",
                    "direction_id": 0,
                },
                {
                    "trip_id": "B_WD_D0_4",
                    "route_id": TRAM_ROUTE_ID,
                    "service_id": WEEKDAY_SERVICE,
                    "trip_headsign": "Pessac Centre",
                    "direction_id": 0,
                },
                {
                    "trip_id": "B_SUN_D0_1",
                    "route_id": TRAM_ROUTE_ID,
                    "service_id": SUNDAY_SERVICE,
                    "trip_headsign": "Pessac Centre",
                    "direction_id": 0,
                },
                {
                    "trip_id": "B_WD_D1_1",
                    "route_id": TRAM_ROUTE_ID,
                    "service_id": WEEKDAY_SERVICE,
                    "trip_headsign": "Quinconces",
                    "direction_id": 1,
                },
                {
                    "trip_id": "BUS11_WD_1",
                    "route_id": BUS_ROUTE_ID,
                    "service_id": WEEKDAY_SERVICE,
                    "trip_headsign": "Bègles Terminus",
                    "direction_id": 0,
                },
                {
                    "trip_id": "BUS11_SUN_1",
                    "route_id": BUS_ROUTE_ID,
                    "service_id": SUNDAY_SERVICE,
                    "trip_headsign": "Bègles Terminus",
                    "direction_id": 0,
                },
                {
                    # A single-stop trip whose only purpose is to give
                    # GAMBETTA2 some service, so a name search that falls
                    # back to a partial match has something servable to find.
                    # Its one stop never outnumbers BUS11_WD_1's two, so it
                    # is never picked as the representative trip in line_stops.
                    "trip_id": "BUS11_WD_GAMBETTA",
                    "route_id": BUS_ROUTE_ID,
                    "service_id": WEEKDAY_SERVICE,
                    "trip_headsign": GAMBETTA2_NAME,
                    "direction_id": 0,
                },
            ],
        )

        conn.execute(
            sa.insert(schema.stop_times),
            [
                # Direction 0, weekday: an early run, then three departures
                # crossing midnight (23:50:00 -> 24:08:51 -> 25:22:31) at the
                # same platform. This is the exact regression a naive sort
                # would get wrong.
                st("B_WD_D0_1", PLAT_A_ID, "06:00:00", 1),
                st("B_WD_D0_1", GAMBETTA1_ID, "06:07:00", 2),
                st("B_WD_D0_1", PESSAC_ID, "06:15:00", 3),
                st("B_WD_D0_2", PLAT_A_ID, "23:50:00", 1),
                st("B_WD_D0_2", GAMBETTA1_ID, "23:57:00", 2),
                st("B_WD_D0_2", PESSAC_ID, "24:05:00", 3),
                st("B_WD_D0_3", PLAT_A_ID, "24:08:51", 1),
                st("B_WD_D0_3", GAMBETTA1_ID, "24:15:00", 2),
                st("B_WD_D0_3", PESSAC_ID, "24:22:00", 3),
                st("B_WD_D0_4", PLAT_A_ID, "25:22:31", 1),
                st("B_WD_D0_4", GAMBETTA1_ID, "25:30:00", 2),
                st("B_WD_D0_4", PESSAC_ID, "25:38:00", 3),
                st("B_SUN_D0_1", PLAT_A_ID, "10:00:00", 1),
                st("B_SUN_D0_1", GAMBETTA1_ID, "10:07:00", 2),
                st("B_SUN_D0_1", PESSAC_ID, "10:15:00", 3),
                # Direction 1, weekday only, terminates on the station's
                # *other* platform: PLAT_B sees far less service than PLAT_A.
                st("B_WD_D1_1", PESSAC_ID, "07:00:00", 1),
                st("B_WD_D1_1", GAMBETTA1_ID, "07:08:00", 2),
                st("B_WD_D1_1", PLAT_B_ID, "07:15:00", 3),
                st("BUS11_WD_1", BUS_STOP1_ID, "08:00:00", 1),
                st("BUS11_WD_1", BUS_STOP2_ID, "08:20:00", 2),
                st("BUS11_SUN_1", BUS_STOP1_ID, "09:00:00", 1),
                st("BUS11_SUN_1", BUS_STOP2_ID, "09:20:00", 2),
                st("BUS11_WD_GAMBETTA", GAMBETTA2_ID, "08:10:00", 1),
            ],
        )


@pytest.fixture
def mini_gtfs_engine():
    """Build a small, fully in-memory GTFS cache without a ZIP or a download.

    Yields
    ------
    sqlalchemy.engine.Engine
        SQLite engine backed by a single shared in-memory database (a
        :class:`~sqlalchemy.pool.StaticPool` is required so every
        ``engine.connect()`` call, which the query layer makes freely, sees
        the same in-memory data instead of a blank database of its own).
    """
    engine = sa.create_engine(
        "sqlite+pysqlite:///:memory:",
        future=True,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    schema.create_core_tables(engine)
    populate_mini_gtfs(engine)
    schema.create_indexes(engine)
    yield engine
    engine.dispose()


def frozen_datetime(fixed: datetime) -> type[datetime]:
    """Build a ``datetime`` subclass whose ``now()`` always returns ``fixed``.

    Monkeypatching a module's imported ``datetime`` name with the returned
    class makes code that calls ``datetime.now(...)`` deterministic, without
    a real sleep and without adding a dependency such as freezegun.

    Parameters
    ----------
    fixed : datetime.datetime
        The instant ``now()`` should always report.

    Returns
    -------
    type
        A ``datetime`` subclass overriding only ``now()``; every other
        attribute (``max``, ``replace``, arithmetic, ...) behaves as usual.
    """

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz is not None else fixed

    return _Frozen
