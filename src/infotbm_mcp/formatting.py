"""Render models as compact text for a language model to read.

Every MCP tool returns text rather than JSON. The reasoning is token economy:
a departure board costs roughly a third of what the equivalent serialised
objects cost, and a model repeats a well-laid-out line almost verbatim instead
of paraphrasing a JSON blob. Identifiers stay visible but discreet, so a
follow-up tool call can still use them.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from .models import (
    BikeStation,
    Departure,
    FeedStatus,
    Itinerary,
    Line,
    ParkingLot,
    Place,
    ScheduledDeparture,
    ServiceAlert,
    Stop,
    TransportMode,
    VehiclePosition,
)

# The whole network lives in one timezone; every time we print is local time.
PARIS = ZoneInfo("Europe/Paris")

# Prefix shown before a line number, so "B" reads as "Tram B" and 11 as "Bus 11".
MODE_LABEL: dict[TransportMode, str] = {
    TransportMode.TRAM: "Tram",
    TransportMode.BUS: "Bus",
    TransportMode.BOAT: "Boat",
    TransportMode.UNKNOWN: "Line",
}


def _local(moment: datetime | None) -> datetime | None:
    """Convert a moment to Europe/Paris local time.

    Parameters
    ----------
    moment : datetime or None
        Any aware or naive datetime. A naive value is assumed to be UTC,
        which is what the GTFS-RT protobuf produces.

    Returns
    -------
    datetime or None
        The same instant expressed in Europe/Paris, or None if the input was.
    """
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(PARIS)


def _clock(moment: datetime | None) -> str:
    """Format a moment as HH:MM local time.

    Parameters
    ----------
    moment : datetime or None
        The instant to render.

    Returns
    -------
    str
        ``"14:32"``, or ``"--:--"`` when the moment is missing.
    """
    local = _local(moment)
    return local.strftime("%H:%M") if local else "--:--"


def _relative(moment: datetime | None, now: datetime) -> str:
    """Express how far away a moment is, in the way a passenger thinks.

    Parameters
    ----------
    moment : datetime or None
        The departure instant.
    now : datetime
        The reference instant.

    Returns
    -------
    str
        ``"now"``, ``"3 min"``, ``"1 h 20"``, or ``"-"`` when unknown. Past
        moments are reported as ``"gone"`` rather than as a negative delay,
        because a departure board never counts backwards.
    """
    if moment is None:
        return "-"
    # Subtract in UTC: two Europe/Paris datetimes share a tzinfo, so Python
    # would subtract wall clocks and be an hour off across the autumn change.
    seconds = (moment.astimezone(UTC) - now.astimezone(UTC)).total_seconds()
    if seconds < -60:
        return "gone"
    if seconds < 60:
        return "now"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d}"


def _delay_note(delay_seconds: int | None) -> str:
    """Summarise a delay in words.

    Parameters
    ----------
    delay_seconds : int or None
        Positive when late, negative when early.

    Returns
    -------
    str
        ``"on time"``, ``"+3 min"``, ``"2 min early"``, or an empty string
        when no real-time delay is known. A delay under a minute counts as on
        time: sub-minute precision is noise to a passenger.
    """
    if delay_seconds is None:
        return ""
    minutes = round(delay_seconds / 60)
    if minutes == 0:
        return "on time"
    if minutes > 0:
        return f"+{minutes} min"
    # Drop the minus sign: "2 min early" beats "-2 min early", which reads as
    # a double negative.
    return f"{abs(minutes)} min early"


def line_label(mode: TransportMode, name: str | None) -> str:
    """Build the passenger-facing name of a line.

    Parameters
    ----------
    mode : TransportMode
        Mode of transport, used to pick the prefix.
    name : str or None
        Short name of the line.

    Returns
    -------
    str
        For example ``"Tram B"`` or ``"Bus 11"``.
    """
    return f"{MODE_LABEL.get(mode, 'Line')} {name or '?'}".strip()


def format_departures(
    departures: list[Departure],
    stop_name: str,
    stop_id: str,
    now: datetime | None = None,
    platforms: int = 1,
) -> str:
    """Render a real-time departure board.

    Parameters
    ----------
    departures : list of Departure
        Departures already sorted by the caller, soonest first.
    stop_name : str
        Name of the stop, shown as the heading.
    stop_id : str
        Identifier, kept visible so a follow-up call can reuse it.
    now : datetime, optional
        Reference instant for the relative countdown. Defaults to the
        current time.
    platforms : int
        Number of platforms merged into this board. Above one, the heading
        says so instead of naming a single platform, which would suggest the
        board covers less than it does.

    Returns
    -------
    str
        A board, or an explicit "no departures" message. An empty board is
        information too: it usually means the service has finished for the day.
    """
    now = now or datetime.now(PARIS)
    where = f"{platforms} platforms" if platforms > 1 else f"stop {stop_id}"
    header = f"{stop_name} ({where}) - departures at {now.strftime('%H:%M')}"
    if not departures:
        return f"{header}\n\nNo departures reported. Service may have ended for the day."

    rows: list[str] = []
    for dep in departures:
        moment = _local(dep.expected or dep.scheduled)
        label = line_label(dep.mode, dep.line_name)
        destination = dep.destination or "?"
        countdown = "cancelled" if dep.cancelled else _relative(moment, now)
        note = "" if dep.cancelled else _delay_note(dep.delay_seconds)
        if dep.delay_is_estimate and not dep.cancelled:
            note = (note + " trip-level delay estimate").strip()
        if not dep.realtime:
            note = (note + " scheduled only").strip()
        rows.append((label, destination, countdown, _clock(moment), note))

    # Pad the first three columns so the board reads as a board, not as prose.
    w_label = max(len(r[0]) for r in rows)
    w_dest = max(len(r[1]) for r in rows)
    w_count = max(len(r[2]) for r in rows)
    body = "\n".join(
        f"  {label:<{w_label}}  -> {dest:<{w_dest}}  {count:>{w_count}}  {clock}"
        + (f"  ({note})" if note else "")
        for label, dest, count, clock, note in rows
    )
    return f"{header}\n\n{body}"


def format_alert_summary(alerts: list[ServiceAlert]) -> str:
    """Render a compact "Alerts" section, meant to trail a departure board.

    Parameters
    ----------
    alerts : list of ServiceAlert
        Alerts already filtered to the stop being displayed.

    Returns
    -------
    str
        Empty when there are none, so a caller can always append the result
        without an extra check. Otherwise a header and one terse line per
        alert (title plus effect), deliberately shorter than
        :func:`format_alerts`: a passenger reading a departure board wants to
        know something is disrupted, not the full French bulletin.
    """
    if not alerts:
        return ""
    lines = []
    for alert in alerts:
        effect = f" ({alert.effect.lower().replace('_', ' ')})" if alert.effect else ""
        lines.append(f"  - {alert.header}{effect}")
    return "\n\nAlerts:\n" + "\n".join(lines)


def format_stops(stops: list[Stop], query: str | None = None) -> str:
    """Render stop search results.

    Parameters
    ----------
    stops : list of Stop
        Matching stops, best match first.
    query : str, optional
        The search term, echoed in the heading when present.

    Returns
    -------
    str
        One line per stop, carrying the identifier the other tools need. When
        a stop's serving lines are known (:attr:`Stop.lines`, only filled in
        by ``find_stop``), they are appended so that eleven stops sharing one
        name can be told apart without a follow-up call.
    """
    if not stops:
        return f"No stop found for {query!r}." if query else "No stop found."

    header = f"{len(stops)} stop(s) found" + (f" for {query!r}" if query else "")
    return f"{header}\n\n" + "\n".join(_stop_row(stop) for stop in stops)


def _stop_row(stop: Stop) -> str:
    """Render one stop on one indented line.

    Parameters
    ----------
    stop : Stop
        Stop to display.

    Returns
    -------
    str
        Name and identifier, then whichever of the code, station marker,
        distance and lines are known.
    """
    bits = [f"  {stop.name} (id {stop.id}"]
    if stop.code:
        bits.append(f", code {stop.code}")
    bits.append(")")
    line = "".join(bits)
    if stop.is_station:
        line += " [station]"
    if stop.distance_m is not None:
        line += f" - {round(stop.distance_m)} m away"
    if stop.lines:
        line += f" - lines {', '.join(stop.lines)}"
    return line


def format_places(places: list[Place], query: str, radius_m: int) -> str:
    """Render address and landmark search results.

    Parameters
    ----------
    places : list of Place
        Candidates, best match first.
    query : str
        The search term, echoed in the heading.
    radius_m : int
        Radius the stops were searched in, named when there is none.

    Returns
    -------
    str
        One block per place: its position, then the stops around it. Several
        candidates come with a reminder not to pick one silently, since two
        places sharing a name can be streets apart. Homonymous stops come with
        another: the closest one may be a boat pier no tram journey reaches.
    """
    if not places:
        return f"No place found around Bordeaux for {query!r}. Try adding the city name."

    notes = "Distances are straight lines."
    names = [[stop.name.casefold() for stop in place.stops] for place in places]
    if any(len(set(group)) < len(group) for group in names):
        notes += (
            " Stops sharing a name are separate boarding points: "
            "give plan_trip the name rather than an id to try them all."
        )

    header = f"{len(places)} place(s) found for {query!r}"
    if len(places) > 1:
        header += ", best match first. Ask which one is meant if it is not obvious."
    blocks = []
    for place in places:
        kind = f" [{place.kind}]" if place.kind else ""
        title = (
            f"{place.name}{kind} - {place.lat:.6f}, {place.lon:.6f} - match {place.score:.0%}"
        )
        rows = [_stop_row(stop) for stop in place.stops]
        blocks.append("\n".join([title, *(rows or [f"  No served stop within {radius_m} m."])]))
    return f"{header}\n\n" + "\n\n".join(blocks) + f"\n\n{notes}"


def format_lines(lines: list[Line]) -> str:
    """Render the list of network lines, grouped by mode.

    Parameters
    ----------
    lines : list of Line
        Lines to display.

    Returns
    -------
    str
        One section per mode, lines comma-separated inside each section.
        Grouping keeps 200 bus lines from burying the 6 tram lines.
    """
    if not lines:
        return "No line found."

    groups: dict[TransportMode, list[Line]] = {}
    for line in lines:
        groups.setdefault(line.mode, []).append(line)

    sections = []
    for mode in (TransportMode.TRAM, TransportMode.BOAT, TransportMode.BUS, TransportMode.UNKNOWN):
        group = groups.get(mode)
        if not group:
            continue
        names = ", ".join(f"{line.name} (id {line.id})" for line in group)
        sections.append(f"{MODE_LABEL[mode]} ({len(group)}): {names}")
    return "\n\n".join(sections)


def format_line_stops(line: Line, directions: dict[str, list[Stop]]) -> str:
    """Render the ordered stops of a line, one block per direction.

    Parameters
    ----------
    line : Line
        The line being described.
    directions : dict
        Mapping of a direction label (usually the terminus) to its ordered
        stops.

    Returns
    -------
    str
        A block per direction, stops joined by arrows so the route reads as a
        path rather than as a list.
    """
    label = line_label(line.mode, line.name)
    if not directions:
        return f"{label}: no stop found."

    blocks = [f"{label} - {line.long_name}" if line.long_name else label]
    for direction, stops in directions.items():
        names = " -> ".join(stop.name for stop in stops)
        blocks.append(f"\nTowards {direction} ({len(stops)} stops):\n  {names}")
    return "\n".join(blocks)


def format_timetable(
    departures: list[ScheduledDeparture],
    stop_name: str,
    service_date: str,
    first: ScheduledDeparture | None = None,
    last: ScheduledDeparture | None = None,
) -> str:
    """Render a scheduled timetable, with the first and last departure called out.

    Parameters
    ----------
    departures : list of ScheduledDeparture
        Scheduled departures for the day.
    stop_name : str
        Name of the stop.
    service_date : str
        Service date, ISO formatted.
    first, last : ScheduledDeparture, optional
        First and last departure, highlighted above the list because they are
        what people actually ask for.

    Returns
    -------
    str
        The timetable as text. GTFS times beyond 24:00:00 are rewritten as
        real clock times followed by "(next day)", since "24:08" means nothing
        to a passenger.
    """
    header = f"{stop_name} - timetable for {service_date}"
    parts = [header]

    if first or last:
        summary = []
        if first:
            summary.append(f"first {_gtfs_clock(first.departure_time)} ({first.line_name})")
        if last:
            summary.append(f"last {_gtfs_clock(last.departure_time)} ({last.line_name})")
        parts.append("  " + ", ".join(summary))

    if not departures:
        parts.append("\nNo scheduled departure on that date.")
        return "\n".join(parts)

    rows = [
        f"  {_gtfs_clock(dep.departure_time):<16} {line_label(dep.mode, dep.line_name):<10}"
        f" -> {dep.destination or '?'}"
        for dep in departures
    ]
    parts.append("")
    parts.extend(rows)
    return "\n".join(parts)


def _gtfs_clock(gtfs_time: str) -> str:
    """Turn a GTFS time into something a passenger can read.

    Parameters
    ----------
    gtfs_time : str
        Time as written in the feed, possibly beyond 24:00:00.

    Returns
    -------
    str
        ``"14:32"`` for a normal time, ``"00:08 (next day)"`` for ``24:08:51``.
        The Bordeaux feed goes up to 30:09:00, so this is not a corner case.
    """
    try:
        hours, minutes, _ = gtfs_time.split(":")
        hour = int(hours)
    except (ValueError, AttributeError):
        return gtfs_time
    if hour < 24:
        return f"{hour:02d}:{minutes}"
    return f"{hour - 24:02d}:{minutes} (next day)"


def _duration(seconds: int) -> str:
    """Write a duration the way a passenger reads it.

    Parameters
    ----------
    seconds : int
        Length of time; sub-minute remainders are dropped.

    Returns
    -------
    str
        ``"25 min"`` or ``"1 h 05"``.
    """
    minutes = max(seconds, 0) // 60
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d}"


def format_itineraries(
    itineraries: list[Itinerary],
    origin_name: str,
    destination_name: str,
    service_date: str,
    after: str,
    next_day: str | None = None,
    *,
    arrive_by: bool = False,
    max_transfers: int = 1,
) -> str:
    """Render planned journeys between two stops.

    Parameters
    ----------
    itineraries : list of Itinerary
        Journeys, best first.
    origin_name, destination_name : str
        Names of the two stops, shown in the heading.
    service_date : str
        Service date, ISO formatted.
    after : str
        Earliest departure searched, as a GTFS time.
    next_day : str, optional
        ISO date of the following service day when `itineraries` come from
        it because nothing was left on `service_date` after `after`. Their
        times are then relative to that day.

    Returns
    -------
    str
        One numbered block per journey: departure and arrival, total
        duration and number of changes on the first line, then one line per
        ride and one per change. Times past 24:00 read as "(next day)".
    """
    header = (
        f"{origin_name} -> {destination_name} - {service_date}, "
        f"{'arriving by' if arrive_by else 'leaving from'} {_gtfs_clock(after)}"
    )
    if not itineraries:
        if arrive_by or max_transfers != 1:
            return (
                f"{header}\n\nNo journey with up to {max_transfers} change(s) found "
                "within the bounded timetable search."
            )
        return (
            f"{header}\n\nNo direct trip or single-change trip found in the timetable. "
            "Service may have ended for the day; try a later date or another stop."
        )

    blocks = [header]
    if next_day:
        blocks.append(
            f"No service left on {service_date} after that; "
            f"first journeys of the {next_day} service day instead."
        )
    blocks.append("Scheduled times only, from the printed timetable.")
    for number, trip in enumerate(itineraries, start=1):
        changes = trip.transfers
        shape = "direct" if changes == 0 else f"{changes} change" + ("s" if changes > 1 else "")
        rows = [
            f"\n{number}. {_gtfs_clock(trip.departure_time)} -> "
            f"{_gtfs_clock(trip.arrival_time)} ({_duration(trip.duration_seconds)}, {shape})"
        ]
        waits = trip.transfer_waits
        for index, leg in enumerate(trip.legs):
            rows.append(
                f"   {line_label(leg.mode, leg.line_name)} towards {leg.destination or '?'}: "
                f"{leg.board_stop_name} {_gtfs_clock(leg.departure_time)} -> "
                f"{leg.alight_stop_name} {_gtfs_clock(leg.arrival_time)}"
            )
            if index < len(waits):
                # A change between two platforms of one station names both,
                # since the passenger has to find the second one.
                following = trip.legs[index + 1].board_stop_name
                where = leg.alight_stop_name
                if following != where:
                    where += f", walk to {following}"
                rows.append(f"   change at {where}, {_duration(waits[index])} wait")
        blocks.append("\n".join(rows))
    return "\n".join(blocks)


def format_vehicles(vehicles: list[VehiclePosition], now: datetime | None = None) -> str:
    """Render live vehicle positions.

    Parameters
    ----------
    vehicles : list of VehiclePosition
        Vehicles currently in service.
    now : datetime, optional
        Reference instant used to report feed age.

    Returns
    -------
    str
        One line per vehicle with position, heading and status.
    """
    if not vehicles:
        return "No vehicle currently reported. The feed only covers vehicles in service."

    now = now or datetime.now(PARIS)
    rows = [f"{len(vehicles)} vehicle(s) in service"]
    for veh in vehicles:
        label = line_label(veh.mode, veh.line_name)
        bits = [f"  {label} -> {veh.destination or '?'}"]
        bits.append(f"at {veh.lat:.5f},{veh.lon:.5f}")
        if veh.speed_kmh is not None:
            bits.append(f"{veh.speed_kmh:.0f} km/h")
        if veh.current_stop:
            bits.append(f"near {veh.current_stop}")
        if veh.next_stop:
            bits.append(f"next {veh.next_stop}")
        if veh.delay_seconds is not None:
            bits.append(_delay_note(veh.delay_seconds))
        if veh.wheelchair_accessible:
            bits.append("wheelchair accessible")
        if veh.label:
            bits.append(f"[{veh.label}]")
        rows.append(" | ".join(bits))
    return "\n".join(rows)


def format_alerts(alerts: list[ServiceAlert]) -> str:
    """Render current disruptions.

    Parameters
    ----------
    alerts : list of ServiceAlert
        Active alerts.

    Returns
    -------
    str
        One block per alert. Alert texts are published in French by TBM and
        are passed through untouched.
    """
    if not alerts:
        return "No disruption currently reported on the network."

    blocks = [f"{len(alerts)} disruption(s) reported"]
    for alert in alerts:
        lines = ", ".join(alert.line_names or alert.line_ids) or "network-wide"
        block = [f"\n[{lines}] {alert.header}"]
        if alert.effect:
            block.append(f"  effect: {alert.effect.lower().replace('_', ' ')}")
        if alert.description and alert.description != alert.header:
            block.append(f"  {alert.description}")
        if alert.url:
            block.append(f"  {alert.url}")
        blocks.append("\n".join(block))
    return "\n".join(blocks)


def format_bike_stations(stations: list[BikeStation], near: str | None = None) -> str:
    """Render V³ (VCub) bike station availability.

    Parameters
    ----------
    stations : list of BikeStation
        Stations to display, already filtered and sorted by the caller.
    near : str, optional
        Place name the search was centred on, echoed in the heading.

    Returns
    -------
    str
        One line per station: bikes available (split classic/electric when
        known), free docks, and distance when the search was by position.
    """
    where = f" near {near!r}" if near else ""
    if not stations:
        return f"No bike station found{where}."

    header = f"{len(stations)} bike station(s){where}"
    rows = []
    for station in stations:
        bits = [f"  {station.name}: {station.bikes_available} bike(s)"]
        has_split = (
            station.classic_bikes_available is not None
            or station.electric_bikes_available is not None
        )
        if has_split:
            bits.append(
                f"({station.classic_bikes_available or 0} classic, "
                f"{station.electric_bikes_available or 0} electric)"
            )
        bits.append(f"- {station.docks_available} free dock(s)")
        if station.status and station.status != "CONNECTEE":
            bits.append(f"[{station.status.lower()}]")
        if station.distance_m is not None:
            bits.append(f"- {round(station.distance_m)} m away")
        rows.append(" ".join(bits))
    return f"{header}\n\n" + "\n".join(rows)


def format_park_and_ride(parkings: list[ParkingLot], near: str | None = None) -> str:
    """Render car park occupancy, parc-relais (P+R) or ordinary paid parking.

    Parameters
    ----------
    parkings : list of ParkingLot
        Parkings to display, already filtered and sorted by the caller.
    near : str, optional
        Place name the search was centred on, echoed in the heading.

    Returns
    -------
    str
        One line per parking: free spaces out of capacity, status, and
        distance when the search was by position.
    """
    where = f" near {near!r}" if near else ""
    if not parkings:
        return f"No parking found{where}."

    header = f"{len(parkings)} parking(s){where}"
    rows = []
    for parking in parkings:
        kind = "P+R" if parking.is_park_and_ride else "parking"
        bits = [f"  {parking.name} ({kind})"]
        if parking.free_spaces is not None and parking.capacity is not None:
            bits.append(f"- {parking.free_spaces}/{parking.capacity} free")
        elif parking.free_spaces is not None:
            bits.append(f"- {parking.free_spaces} free")
        if parking.status:
            bits.append(f"[{parking.status.lower()}]")
        if parking.distance_m is not None:
            bits.append(f"- {round(parking.distance_m)} m away")
        rows.append(" ".join(bits))
    return f"{header}\n\n" + "\n".join(rows)


def format_feed_status(status: FeedStatus) -> str:
    """Render the health of every upstream feed and of the local cache.

    Parameters
    ----------
    status : FeedStatus
        Collected health information.

    Returns
    -------
    str
        A readable report, so "is this data stale" becomes answerable instead
        of guessable.
    """
    rows = ["Upstream feeds:"]
    for feed in status.feeds:
        if not feed.available:
            rows.append(f"  {feed.name}: unavailable ({feed.detail or 'no detail'})")
            continue
        bits = [f"  {feed.name}: ok"]
        if feed.age_seconds is not None:
            bits.append(f"updated {int(feed.age_seconds)} s ago")
        if feed.entity_count is not None:
            bits.append(f"{feed.entity_count} entities")
        rows.append(", ".join(bits))

    rows.append("\nGTFS cache:")
    rows.append(f"  backend: {status.database_url}")
    if status.gtfs_feed_version:
        rows.append(f"  feed version: {status.gtfs_feed_version}")
    if status.gtfs_valid_from and status.gtfs_valid_until:
        rows.append(f"  valid: {status.gtfs_valid_from} to {status.gtfs_valid_until}")
    if status.gtfs_imported_at:
        rows.append(f"  imported: {_local(status.gtfs_imported_at):%Y-%m-%d %H:%M}")
    if status.stop_count is not None:
        rows.append(f"  contents: {status.stop_count} stops, {status.route_count} lines")
    else:
        rows.append("  contents: not imported yet, the first query will build it")
    return "\n".join(rows)
