"""Plain-geometry helpers with no upstream or database dependency.

A leaf module, like :mod:`infotbm_mcp.models`: every source that needs to turn
two WGS84 points into a distance (``saeiv``'s vehicle-to-vehicle matching,
``bm_opendata``'s "near a stop" filtering) imports this instead of keeping its
own copy of the haversine formula.
"""

from __future__ import annotations

from math import atan2, cos, radians, sin, sqrt

_EARTH_RADIUS_M = 6_371_000.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute the great-circle distance between two WGS84 points.

    Parameters
    ----------
    lat1, lon1 : float
        Latitude and longitude of the first point, in degrees.
    lat2, lon2 : float
        Latitude and longitude of the second point, in degrees.

    Returns
    -------
    float
        Distance between the two points, in metres.
    """
    phi1, phi2 = radians(lat1), radians(lat2)
    delta_phi = radians(lat2 - lat1)
    delta_lambda = radians(lon2 - lon1)
    a = sin(delta_phi / 2) ** 2 + cos(phi1) * cos(phi2) * sin(delta_lambda / 2) ** 2
    return 2 * _EARTH_RADIUS_M * atan2(sqrt(a), sqrt(1 - a))
