"""Address and landmark lookup through IGN's Géoplateforme geocoder.

The TBM feeds only know stops. This source turns "12 rue Sainte-Catherine" or
"Cité du Vin" into coordinates, which the stop search can then work from. The
service is public, keyless and limited to 50 requests per second per IP.

Three behaviours were observed live on 2026-12-08 and shape this module:

- **The search is national.** ``lat``/``lon`` only bias the ranking: "CHU
  Pellegrin" still answers a hamlet in the Gers first. Results are therefore
  over-fetched, then filtered locally by distance to Bordeaux.
- **Queries are validated strictly.** Anything outside 3 to 200 characters, or
  not starting with a letter or a digit, is an HTTP 400.
- **The two indexes disagree on types.** The ``address`` index publishes
  ``city`` as a string, the ``poi`` index as a list that may be missing.

What the user typed is personal data (it can be a home address) and leaves the
process for IGN, so it is never logged and only cached for a short while.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from ..cache import TTLCache, get_shared_client, upstream_get
from ..config import GEOCODER_BASE, Settings
from ..errors import SourceError, http_failure
from ..geo import haversine_m
from ..models import Place
from ..source_quality import QualityList, record_source

# Fixed, unlike SIRI's per-stop names: a query must never end up in the source
# registry or in the metrics.
_SOURCE = "geocoder"

# Place de la Comédie, close enough to the middle of the network.
_CENTRE_LAT, _CENTRE_LON = 44.8425, -0.5745
# The farthest TBM stops are a bit over 20 km out; the margin keeps their
# surroundings searchable without letting the rest of Gironde in.
_MAX_DISTANCE_M = 30_000.0

# Over-fetched because the distance filter runs on our side.
_UPSTREAM_LIMIT = 20
_TTL_SECONDS = 600.0

# Bounds enforced by the upstream, see the module docstring.
MIN_QUERY_LENGTH = 3
MAX_QUERY_LENGTH = 200

_cache = TTLCache()


class GeocoderError(SourceError):
    """Raised when the geocoder fails or returns an unusable payload."""


def normalize_query(query: str) -> str:
    """Rewrite a query into something the upstream accepts.

    Parameters
    ----------
    query : str
        What the user typed.

    Returns
    -------
    str
        The query with whitespace collapsed and any leading punctuation
        removed. It can be shorter than :data:`MIN_QUERY_LENGTH`, in which
        case it must not be sent.
    """
    return re.sub(r"^[\W_]+", "", " ".join(query.split()))


def _first(value: Any) -> str | None:
    """Return a field published either as a string or as a list of strings.

    Parameters
    ----------
    value : Any
        Raw property value.

    Returns
    -------
    str or None
        The string, the first item of the list, or None when there is neither.
    """
    if isinstance(value, list):
        value = value[0] if value else None
    return value if isinstance(value, str) and value else None


def _feature_to_place(feature: Any) -> Place | None:
    """Convert one GeoJSON feature into a place near Bordeaux.

    Parameters
    ----------
    feature : Any
        Raw feature of either index.

    Returns
    -------
    Place or None
        None when the feature is malformed, unnamed, or too far away.
    """
    try:
        properties = feature["properties"]
        lon, lat = (float(value) for value in feature["geometry"]["coordinates"][:2])
        score = float(properties["score"])
        # Only addresses carry a label, which already includes the city.
        name = _first(properties.get("label"))
        if name is None:
            name = _first(properties.get("toponym")) or _first(properties.get("name"))
            city = _first(properties.get("city"))
            if name and city and city != name:
                name = f"{name}, {city}"
        kind = _first(properties.get("category")) or _first(properties.get("type"))
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if name is None or haversine_m(_CENTRE_LAT, _CENTRE_LON, lat, lon) > _MAX_DISTANCE_M:
        return None
    return Place(name=name, kind=kind, lat=lat, lon=lon, score=score)


def _fail(category: str, status_code: int | None = None) -> GeocoderError:
    """Record an outage and build the matching error.

    Parameters
    ----------
    category : str
        Short machine-readable reason.
    status_code : int, optional
        HTTP status, when there was a response.

    Returns
    -------
    GeocoderError
        The error to raise. It never carries the query.
    """
    error = GeocoderError(_SOURCE, category, status_code)
    record_source(_SOURCE, unavailable=True, detail=str(error))
    return error


async def search(settings: Settings, query: str) -> QualityList[Place]:
    """Look up an address or a landmark around Bordeaux.

    Parameters
    ----------
    settings : Settings
        Runtime configuration; :attr:`Settings.http_timeout` bounds the request.
    query : str
        Query already passed through :func:`normalize_query`, within the
        length bounds of this module.

    Returns
    -------
    QualityList of Place
        Candidates, best match first. Empty when nothing matches nearby.

    Raises
    ------
    GeocoderError
        If the request fails or its body is not a GeoJSON collection.
    """

    async def fetch() -> QualityList[Place]:
        """Query the upstream and keep the places near Bordeaux."""
        try:
            client = await get_shared_client()
            response = await upstream_get(
                client,
                f"{GEOCODER_BASE}/search",
                source=_SOURCE,
                params={
                    "q": query,
                    "index": "address,poi",
                    "limit": _UPSTREAM_LIMIT,
                    "lat": _CENTRE_LAT,
                    "lon": _CENTRE_LON,
                },
                timeout=settings.http_timeout,
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPError as exc:
            # "from None": the httpx message quotes the URL, hence the query.
            raise _fail(*http_failure(exc)) from None
        except ValueError:
            raise _fail("invalid_json") from None
        if not isinstance(data, dict) or not isinstance(data.get("features"), list):
            raise _fail("invalid_payload")

        places = [p for feature in data["features"] if (p := _feature_to_place(feature))]
        places.sort(key=lambda place: place.score, reverse=True)
        return QualityList(places, quality=record_source(_SOURCE, empty=not places))

    return await _cache.get_or_set(query.casefold(), _TTL_SECONDS, fetch)
