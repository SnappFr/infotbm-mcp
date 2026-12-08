"""Ready-made prompts wrapping the tools into the questions people actually ask.

A tool answers one question; a passenger asks a task. "Can I still get home"
is three tool calls and a rule about what to do when the last tram has gone,
and expecting every client to rediscover that sequence wastes a round trip
each time. These prompts encode the sequence once.

They are deliberately static text: no database, no network, no lookup. A
prompt is fetched before the model has decided anything, so making it wait on
a cold GTFS import would charge the user half a minute for a paragraph. Every
one of them therefore reads as instructions to the model, and the tools do the
actual work afterwards.

MCP passes every prompt argument as a string, so optional arguments default to
None and the templates degrade to a broader question when they are omitted.
"""

from __future__ import annotations

from typing import Annotated

from fastmcp import FastMCP
from pydantic import Field

# Repeated verbatim in most templates: without it a model tends to answer with
# the identifiers the tools print, which nobody can use, and to drop the
# minutes-from-now reading that makes a departure board legible.
_STYLE = (
    "Answer in the user's language, in a few sentences. Name lines and stops "
    "the way a passenger would, never by GTFS identifier, and give times both "
    "as a clock time and as minutes from now."
)


def register_prompts(mcp: FastMCP) -> None:
    """Attach the prompt templates to a server instance.

    Kept as a function rather than module-level decorators so this module does
    not have to import the server, which imports this one.

    Parameters
    ----------
    mcp : FastMCP
        The server the prompts are registered on.
    """

    @mcp.prompt
    def departures_brief(
        stop: Annotated[str, Field(description="Stop name or code, e.g. 'Quinconces'")],
        line: Annotated[
            str | None, Field(description="Restrict to one line, e.g. 'B' or '11'")
        ] = None,
        direction: Annotated[
            str | None, Field(description="Restrict to one terminus, e.g. 'Pessac'")
        ] = None,
    ) -> str:
        """Summarise what is leaving a stop in the next few minutes."""
        target = f"line {line} " if line else ""
        towards = f" towards {direction}" if direction else ""
        return (
            f"What are the next {target}departures from {stop}{towards}?\n\n"
            "Resolve the stop with find_stop if the name is ambiguous, then call "
            "next_departures. If the answer is flagged as timetable-only, say so "
            "plainly: it means nothing is running live, usually because service "
            "has ended or has not started yet.\n\n"
            f"{_STYLE}"
        )

    @mcp.prompt
    def last_service(
        stop: Annotated[str, Field(description="Stop the journey starts from")],
        direction: Annotated[
            str | None, Field(description="Terminus you are heading towards, e.g. 'Pessac'")
        ] = None,
        line: Annotated[str | None, Field(description="Restrict to one line")] = None,
        service_date: Annotated[
            str | None, Field(description="Date as YYYY-MM-DD; defaults to today")
        ] = None,
    ) -> str:
        """Tell whether the last departure of the day has already gone."""
        towards = f" towards {direction}" if direction else ""
        on_line = f" on line {line}" if line else ""
        day = f" on {service_date}" if service_date else " tonight"
        return (
            f"Can I still get home from {stop}{towards}{on_line}{day}, and when "
            "does the last one leave?\n\n"
            "Call timetable for the service date, which reports the first and "
            "last departure of the day. Compare the last one with the current "
            "time before answering, and check next_departures too so a "
            "disruption does not turn a scheduled tram into a missed one. Say "
            "clearly whether the last service is still ahead or already gone, "
            "and how long is left to reach the stop.\n\n"
            f"{_STYLE}"
        )

    @mcp.prompt
    def line_status(
        line: Annotated[str, Field(description="Line short name, e.g. 'B' or '11'")],
    ) -> str:
        """Report whether a line is running normally right now."""
        return (
            f"Is line {line} running normally right now?\n\n"
            "Call service_alerts for that line first: TBM publishes disruptions "
            "per line and never per stop, so no alert means the line is fine. "
            "Then call vehicle_positions for the same line to see how many "
            "vehicles are actually out and where they are. An empty alert list "
            "with vehicles in service means normal operation; no vehicles at all "
            "outside service hours is expected, not a fault.\n\n"
            f"{_STYLE}"
        )

    @mcp.prompt
    def around_here(
        latitude: Annotated[str, Field(description="Latitude, e.g. '44.8420'")],
        longitude: Annotated[str, Field(description="Longitude, e.g. '-0.5750'")],
        radius_m: Annotated[
            str | None, Field(description="Search radius in metres, 50 to 5000")
        ] = None,
    ) -> str:
        """List the stops near a position and what is leaving from them."""
        radius = radius_m or "500"
        return (
            f"What can I catch near {latitude}, {longitude}?\n\n"
            f"Call find_stop with those coordinates and a radius of {radius} "
            "metres, then call next_departures on the two or three closest stops "
            "that are actually served. Group the answer by stop, closest first, "
            "and give the walking distance to each one.\n\n"
            f"{_STYLE}"
        )

    @mcp.prompt
    def plan_route(
        origin: Annotated[str, Field(description="Stop you leave from")],
        destination: Annotated[str, Field(description="Stop you are going to")],
    ) -> str:
        """Work out a route between two stops, direct or with one change."""
        return (
            f"How do I get from {origin} to {destination} on the TBM network?\n\n"
            "Call plan_trip with both stops: it searches the timetable for "
            "direct journeys and journeys with one change, and lists the "
            "earliest arrivals. If a stop does not resolve, look it up with "
            "find_stop first, or with find_place if it is an address or a "
            "landmark. plan_trip reads scheduled times only, so call "
            "next_departures at the origin for the first line of the journey "
            "you recommend, to catch a delay or a cancellation.\n\n"
            "Say which line to take and in which direction, naming the terminus "
            "rather than a direction number, where to change and how long the "
            "wait is. plan_trip does not search journeys with two changes or "
            "more: if it finds nothing, say so instead of inventing a route.\n\n"
            f"{_STYLE}"
        )
