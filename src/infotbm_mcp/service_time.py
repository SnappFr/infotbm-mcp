"""Service-day clocks and DST-safe GTFS time conversion."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta

from .formatting import PARIS

_SERVICE_DAY_ROLLOVER_HOUR = 4


def _current_service_day(now: datetime) -> date:
    """Return the GTFS service date a passenger means by "today".

    Parameters
    ----------
    now : datetime
        Current Europe/Paris time.

    Returns
    -------
    datetime.date
        The calendar date, or the previous one before
        ``_SERVICE_DAY_ROLLOVER_HOUR``, when the night service still running
        is listed under yesterday's service date.
    """
    if now.hour < _SERVICE_DAY_ROLLOVER_HOUR:
        return now.date() - timedelta(days=1)
    return now.date()


def _gtfs_instant(service_day: date, gtfs_time: str) -> datetime:
    """Turn a GTFS time on a service date into an aware UTC instant.

    GTFS measures stop times from "noon minus 12 h" of the service date, not
    from midnight: the two only differ on the two DST days, where counting
    from midnight would land an hour off (or on a wall-clock time that does
    not exist). Going through UTC keeps the arithmetic in elapsed time, and
    handles hours beyond 24 (night runs, up to 30:09:00 here) for free.

    Parameters
    ----------
    service_day : datetime.date
        Service date the time belongs to.
    gtfs_time : str
        ``HH:MM:SS`` as written in the feed, hours possibly 24 or more.

    Returns
    -------
    datetime
        The departure instant, expressed in UTC. Two Europe/Paris datetimes
        share one tzinfo, so Python compares and adds them by wall clock and
        ignores ``fold``: around the autumn change 02:50 CEST would sort
        after 02:30 CET. Callers compare and add in UTC, and formatting
        converts to local time only for display.
    """
    hours, minutes, seconds = (int(part) for part in gtfs_time.split(":"))
    noon = datetime.combine(service_day, time(12), tzinfo=PARIS)
    origin = noon.astimezone(UTC) - timedelta(hours=12)
    elapsed = timedelta(hours=hours, minutes=minutes, seconds=seconds)
    return origin + elapsed


# "8:30", "08:30", "08:30:00", or the French "8h30". Hours up to 47 so that a
# caller already speaking GTFS ("24:30" for half past midnight) is understood.
_CLOCK_RE = re.compile(r"^\s*(\d{1,2})\s*[:hH]\s*(\d{2})(?::(\d{2}))?\s*$")


def _parse_clock(text: str) -> int | None:
    """Read a requested departure time as seconds into the service day.

    Parameters
    ----------
    text : str
        A clock time such as ``"08:30"``, ``"8h30"`` or ``"24:30:00"``.

    Returns
    -------
    int or None
        Seconds since the service day's origin, or None when unreadable. A
        time before ``_SERVICE_DAY_ROLLOVER_HOUR`` is moved past 24:00:
        "01:00" on a service day is the night after it, since the service
        day itself only starts at the rollover.
    """
    match = _CLOCK_RE.match(text)
    if match is None:
        return None
    hours, minutes, seconds = int(match[1]), int(match[2]), int(match[3] or 0)
    if hours > 47 or minutes > 59 or seconds > 59:
        return None
    if hours < _SERVICE_DAY_ROLLOVER_HOUR:
        hours += 24
    return hours * 3600 + minutes * 60 + seconds


def _seconds_into_service_day(service_day: date, now: datetime) -> int:
    """Measure how far into a service day an instant lies, as GTFS counts it.

    Parameters
    ----------
    service_day : datetime.date
        The service date.
    now : datetime
        Aware instant, any timezone.

    Returns
    -------
    int
        Seconds since the service day's origin (see :func:`_gtfs_instant`),
        so 00:30 the next morning comes out as 24:30, the way the feed writes
        night runs. Negative when `now` precedes the service day.
    """
    origin = _gtfs_instant(service_day, "00:00:00")
    return int((now.astimezone(UTC) - origin).total_seconds())
