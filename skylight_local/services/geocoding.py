"""
Turning an event's location string into coordinates (#197).

**Why this exists.** The frame asks `hq/calendar_events/{id}/geocode` before it
shows the weather for an event somewhere other than home — it fetches the
forecast from OpenWeatherMap itself, so coordinates are the whole of what it
needs from us. Its own contract, read out of
`FetchWeatherForecastForCalendarEventUseCaseImpl` and the kotlinx serializer
rather than guessed:

    lat                  Float, discarded if exactly 0.0
    lng                  Float, discarded if exactly 0.0
    geocoding_attempted  Boolean

**Cache first, always.** A household's events land on a handful of real places,
so caching on the normalised location string turns hundreds of events into
dozens of lookups *ever*. That is the difference between an ordinary use of a
public geocoder and abusing one, and it is what keeps the number of addresses
leaving this network small enough to reason about.

**The provider is behind an interface** because self-hosting Nominatim later
should be a URL change, not a rewrite. Same software, same data, same response
shape — only the host differs.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Optional, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import GeocodeCache

log = logging.getLogger("skylight_local")

_WHITESPACE = re.compile(r"\s+")


#: `IL-62704` rather than `IL 62704`, which is how Google Calendar writes some
#: addresses. Left alone it does not merely miss — it *matches something else*:
#: a hyphenated "city, st-zip us" resolved 13km from the real town, and
#: confidently wrong weather is worse than none. Measured against the live
#: service 2026-08-15.
_STATE_ZIP = re.compile(r"\b([A-Za-z]{2})-(\d{5})\b")

#: Where to split an address into components. Newlines count: a venue name on
#: its own line is a component like any other.
_COMPONENTS = re.compile(r"[,\n]+")

#: How many trailing components to keep. Three lands on "city, state zip" for
#: a typical calendar address, and city-level is all weather needs.
COARSE_COMPONENTS = 3


def normalise(location: str) -> str:
    """
    The cache key.

    Lowercased and whitespace-collapsed so "Main St", "main  st" and
    " Main St " are one lookup rather than three. Deliberately not more
    clever than that: stripping punctuation or expanding "St" to "Street"
    would merge addresses that a geocoder distinguishes, and a wrong cache hit
    is worse than a second lookup.
    """
    return _WHITESPACE.sub(" ", (location or "").strip()).lower()


#: Locations that are not places and must never be sent anywhere.
#:
#: Calendar `location` is a free-text field and people put whatever the meeting
#: needs in it. A real one here was
#: `https://example.zoom.us/j/12345678901?pwd=<secret>` — geocoding that would hand
#: a meeting URL *and its password* to a third party in exchange for nothing,
#: since it was never going to resolve. Found while sizing a backfill, before
#: the request was made.
_NOT_A_PLACE = re.compile(
    r"""(
        ^\s*[a-z][a-z0-9+.\-]*://     # any URL scheme
        | \bzoom\.us\b
        | \bteams\.microsoft\.com\b
        | \bmeet\.google\.com\b
        | \bwebex\.com\b
        | ^\s*tel:                    # dial-in
    )""",
    re.IGNORECASE | re.VERBOSE)


def is_a_place(location: str) -> bool:
    """
    Whether this is worth asking a geocoder about at all.

    Conservative on purpose: it only rejects what is unmistakably not an
    address. A venue name with no street ("Pine Hollow Elementary School")
    resolves fine and must not be filtered out, and a room name
    ("Innovation 203") is merely a miss — cached once and never asked again,
    which costs nothing and leaks nothing.
    """
    return bool((location or "").strip()) and not _NOT_A_PLACE.search(location)


#: A query we are willing to believe the answer to (#211).
#:
#: **A name alone is not enough, and this was measured, not assumed.** The
#: first backfill sent conference-room names and got confident answers in other
#: states: room names like "innovation 203" and "enterprise 176", and a dance
#: studio's name, each resolved thousands of km away. They match
#: street names elsewhere in the country, and `countrycodes=us` makes that
#: *more* likely rather than less -- it guarantees some US match exists.
#:
#: So a query must carry something that pins it to a place: a 5-digit ZIP, a US
#: state, or an explicit country. This is the same principle as the bare-
#: postcode floor in `coarse()` -- confidently wrong weather is worse than
#: none, because nobody can tell it is wrong by looking at it.
_ZIP = re.compile(r"\b\d{5}(?:-\d{4})?\b")
_COUNTRY = re.compile(r"\b(usa|u\.s\.a\.|united states)\b", re.IGNORECASE)
_STATES = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id",
    "il", "in", "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms",
    "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny", "nc", "nd", "oh", "ok",
    "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv",
    "wi", "wy", "dc",
}
_STATE_NAMES = re.compile(
    r"\b(alabama|alaska|arizona|arkansas|california|colorado|connecticut"
    r"|delaware|florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas"
    r"|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota"
    r"|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey"
    r"|new mexico|new york|north carolina|north dakota|ohio|oklahoma|oregon"
    r"|pennsylvania|rhode island|south carolina|south dakota|tennessee|texas"
    r"|utah|vermont|virginia|washington|west virginia|wisconsin|wyoming"
    r"|district of columbia)\b", re.IGNORECASE)


def has_a_geographic_anchor(query: str) -> bool:
    """Whether `query` says *where* it is, not merely what it is called."""
    if not query:
        return False
    if _ZIP.search(query) or _COUNTRY.search(query) or _STATE_NAMES.search(query):
        return True
    return any(re.fullmatch(r"[a-z]{2}", t) and t in _STATES
               for t in re.split(r"[\s,]+", query.lower()))


def coarse(location: str, keep: int = COARSE_COMPONENTS) -> str:
    """
    The query actually sent: roughly "city, state zip".

    **Deliberately coarser than the address we hold.** Weather is not more
    precise than a city, so the building buys nothing — and asking for less
    means sending less. "City Science Museum, 500 Michigan
    Avenue, Northwest, Washington, DC 20010" becomes "northwest, washington,
    district of columbia 20010": the venue and street never leave.

    It also resolves *better*. Free-text geocoders parse a leading venue name
    and an embedded comma ("Michigan Avenue, Northwest") as address components
    and fail on the whole string; the tail alone is unambiguous. Measured
    against the live service on the eight most common locations here: three of
    eight resolved as stored, eight of eight coarse.

    Two floors, both learned the hard way:

    * Fewer components than `keep` means send the lot. "Pine Hollow Elementary
      School" is one component and resolves fine; truncating it would leave
      nothing.
    * Never a lone numeric token. A bare "20010" matched a postcode in San
      Sebastián, Spain — a confidently wrong answer on another continent.
    """
    if not is_a_place(location or ""):
        return ""
    cleaned = _STATE_ZIP.sub(r"\1 \2", location or "")
    parts = [p.strip() for p in _COMPONENTS.split(cleaned) if p.strip()]
    if not parts:
        return ""
    tail = parts[-keep:] if len(parts) > keep else parts
    if len(tail) == 1 and re.fullmatch(r"[\d\s\-]+", tail[0]):
        if len(parts) >= 2:
            tail = parts[-2:]
        elif not settings.geocoder_country:
            # Nothing but digits, nothing else to add, and no country to
            # narrow it: "20010" alone matched San Sebastián, and no weather
            # beats weather from the wrong continent. With `countrycodes` set
            # the same query is unambiguous, so the refusal would only be
            # throwing away a good answer.
            return ""
    return normalise(", ".join(tail))


@dataclass(frozen=True)
class Coordinates:
    latitude: float
    longitude: float


class Geocoder(Protocol):
    """One address in, coordinates or nothing out."""

    name: str

    async def lookup(self, query: str) -> Optional[Coordinates]:
        ...


class NominatimGeocoder:
    """
    OpenStreetMap's geocoder, hosted or self-hosted.

    **The User-Agent is not optional.** Nominatim's usage policy requires one
    identifying the caller, and requests carrying a library default are blocked
    outright — so `settings.geocoding_enabled` is defined as "a contact is
    configured" rather than as a separate switch somebody can flip into a wall
    of 403s.

    Rate limited to the policy's one request per second. Enforced here rather
    than left to the cache: the cache makes steady-state traffic near zero, but
    a cold start on a full calendar would burst without this.
    """

    name = "nominatim"

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last_call = 0.0

    async def lookup(self, query: str) -> Optional[Coordinates]:
        import time

        import httpx

        async with self._lock:                       # serialise, then space out
            wait = settings.geocoder_min_interval_seconds - (
                time.monotonic() - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()

            headers = {"User-Agent": f"skylight-local ({settings.geocoder_contact})"}
            params = {"q": query, "format": "jsonv2", "limit": 1}
            if settings.geocoder_country:
                # A parameter, not "usa" glued onto the query: the restriction
                # then cannot be re-parsed as part of the address. It is what
                # makes a bare postcode safe -- "20010" is Washington DC here
                # and San Sebastián without it.
                params["countrycodes"] = settings.geocoder_country
            async with httpx.AsyncClient(timeout=settings.geocoder_timeout) as client:
                response = await client.get(settings.geocoder_url,
                                            params=params, headers=headers)
            response.raise_for_status()
            results = response.json()

        if not results:
            return None
        first = results[0]
        try:
            return Coordinates(float(first["lat"]), float(first["lon"]))
        except (KeyError, TypeError, ValueError):
            # A 200 whose shape we do not recognise is a miss, not a crash: the
            # caller records the attempt either way and the frame stops asking.
            log.warning("geocode: unexpected response shape for %r", query)
            return None


_PROVIDERS: dict[str, type] = {"nominatim": NominatimGeocoder}
_instance: Optional[Geocoder] = None


def provider() -> Optional[Geocoder]:
    global _instance
    if not settings.geocoding_enabled:
        return None
    if _instance is None:
        factory = _PROVIDERS.get(settings.geocoder)
        if factory is None:
            log.warning("geocode: unknown provider %r", settings.geocoder)
            return None
        _instance = factory()
    return _instance


async def resolve(session: AsyncSession, household_id: int,
                  location: Optional[str]) -> tuple[Optional[Coordinates], bool]:
    """
    Coordinates for `location`, and whether a lookup was made.

    Returns `(coordinates, attempted)`. `attempted` is True whenever the answer
    is settled — including a cached miss — so the caller can record that asking
    again is pointless. It is False only when nothing was tried: no location,
    or no geocoder configured.
    """
    query = normalise(location or "")
    if not query:
        return None, False

    cached = (await session.execute(
        select(GeocodeCache).where(GeocodeCache.household_id == household_id,
                                   GeocodeCache.query == query)
    )).scalars().first()
    if cached is not None:
        if cached.found and cached.latitude is not None and cached.longitude is not None:
            return Coordinates(cached.latitude, cached.longitude), True
        return None, True                            # a remembered miss

    geocoder = provider()
    if geocoder is None:
        # Unconfigured is not a failure and must not be cached as a miss --
        # that would poison every address against the day somebody sets a
        # contact and turns this on.
        return None, False

    # Cached on the full location, asked as the coarse one: the key has to stay
    # specific enough that two different venues in one town do not collide,
    # while the question stays vague enough to answer -- and to be worth asking.
    asked = coarse(location or "")
    if not asked or not has_a_geographic_anchor(asked):
        # Either `coarse` refused it (a URL, a lone numeric token), or it names
        # a thing without saying where the thing is — and a geocoder answers
        # that confidently and wrongly, from another state (#211).
        # Nothing was asked, so nothing was settled: not cached as a miss,
        # because a later release with a better answer should get to try.
        return None, False
    try:
        found = await geocoder.lookup(asked)
    except Exception as exc:
        # A timeout or a 429 is a bad moment, not a bad address. Not cached, so
        # the next poll tries again; the write that triggered this is not
        # failed over a weather icon.
        log.warning("geocode: lookup failed for %r: %s: %s",
                    query, type(exc).__name__, exc)
        return None, False

    session.add(GeocodeCache(
        household_id=household_id, query=query, provider=geocoder.name,
        asked=asked,
        found=found is not None,
        latitude=found.latitude if found else None,
        longitude=found.longitude if found else None))
    await session.flush()
    return found, True
