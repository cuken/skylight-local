"""
Turning an event's location into coordinates (#197).

The frame asks for these before showing the weather at an event's location; it
calls OpenWeatherMap itself, so coordinates are all it needs from us. The wire
contract is the client's own — `lat`, `lng`, `geocoding_attempted`, with a pair
of exact zeroes discarded — so these tests assert the shape as well as the
behaviour.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import CalendarEvent, GeocodeCache
from skylight_local.services import geocoding


class FakeGeocoder:
    """Records every call, so "did it hit the network again?" is assertable."""

    name = "fake"

    def __init__(self, result=geocoding.Coordinates(39.78, -89.65)):
        self.result = result
        self.calls: list[str] = []

    async def lookup(self, query: str):
        self.calls.append(query)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def geocoder(monkeypatch):
    fake = FakeGeocoder()
    monkeypatch.setattr(settings, "geocoder_contact", "ops@example.invalid")
    monkeypatch.setattr(geocoding, "provider", lambda: fake)
    return fake


async def _event(client, hdr,
                 location="1600 Pennsylvania Ave NW, Washington, DC 20500"):
    # An event needs at least one profile (#31).
    cat = await client.post("/hq/categories", headers=hdr, json={"label": "Alex"})
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Game", "starts_at": "2026-09-01T14:00:00Z",
        "ends_at": "2026-09-01T15:00:00Z", "timezone": "America/New_York",
        "location": location,
        "category_ids": [int(cat.json()["data"]["id"])]})
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


# ---- the wire shape ---------------------------------------------------------

async def test_coordinates_come_back_on_the_event(client, bound, geocoder):
    _n, _t, hdr = bound
    eid = await _event(client, hdr)

    r = await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    assert r.status_code == 200, r.text
    a = r.json()["data"]["attributes"]
    assert a["lat"] == pytest.approx(39.78)
    assert a["lng"] == pytest.approx(-89.65)
    assert a["geocoding_attempted"] is True


async def test_unknown_coordinates_are_null_not_zero(client, bound):
    """
    The client discards a pair that is exactly 0.0 — null island is what an
    unset float looks like — so "not geocoded" must be null on the wire.
    """
    _n, _t, hdr = bound
    eid = await _event(client, hdr)
    async with dbmod.sessionmaker()() as s:
        ev = (await s.execute(select(CalendarEvent))).scalars().one()
    assert ev.latitude is None and ev.longitude is None
    assert ev.geocoding_attempted is False


# ---- the cache --------------------------------------------------------------

async def test_the_same_place_is_looked_up_once(client, bound, geocoder):
    """The whole design: a household's events land on a handful of real places."""
    _n, _t, hdr = bound
    first = await _event(client, hdr, "Maple Park Pool, Springfield, IL 62704")
    second = await _event(client, hdr, "maple park  POOL, Springfield, IL 62704")  # same place, typed differently

    await client.post(f"/hq/calendar_events/{first}/geocode", headers=hdr)
    await client.post(f"/hq/calendar_events/{second}/geocode", headers=hdr)

    assert geocoder.calls == ["maple park pool, springfield, il 62704"], geocoder.calls
    r = await client.post(f"/hq/calendar_events/{second}/geocode", headers=hdr)
    assert r.json()["data"]["attributes"]["lat"] == pytest.approx(39.78), \
        "the second event gets the cached answer, not a null"


async def test_asking_twice_does_not_look_up_twice(client, bound, geocoder):
    _n, _t, hdr = bound
    eid = await _event(client, hdr)
    await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    assert len(geocoder.calls) == 1, geocoder.calls


async def test_a_miss_is_remembered(client, bound, geocoder):
    """
    Otherwise an address the geocoder cannot resolve is retried on every poll,
    forever, which is how a cache turns into a rate-limit ban.
    """
    geocoder.result = None
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "Behind the big tree, Springfield, IL 62704")

    r = await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    a = r.json()["data"]["attributes"]
    assert a["lat"] is None
    assert a["geocoding_attempted"] is True, "a miss is still an attempt"

    await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    assert len(geocoder.calls) == 1, "a remembered miss must not be re-queried"

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(GeocodeCache))).scalars().one()
    assert row.found is False


async def test_a_failed_lookup_is_not_cached(client, bound, geocoder):
    """
    A timeout is a bad moment, not a bad address. Caching it would make one
    blip permanent.
    """
    geocoder.result = RuntimeError("timeout")
    _n, _t, hdr = bound
    eid = await _event(client, hdr)

    r = await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    assert r.status_code == 200, "a geocoder outage must not fail the request"
    assert r.json()["data"]["attributes"]["geocoding_attempted"] is False

    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(GeocodeCache))).scalars().all() == []


# ---- unconfigured -----------------------------------------------------------

async def test_no_geocoder_configured_is_not_an_attempt(client, bound):
    """
    Marking it attempted would poison every address against the day somebody
    sets a contact and turns this on.
    """
    _n, _t, hdr = bound
    eid = await _event(client, hdr)
    r = await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    assert r.status_code == 200
    assert r.json()["data"]["attributes"]["geocoding_attempted"] is False

    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(GeocodeCache))).scalars().all() == []


async def test_an_event_with_no_location_is_not_looked_up(client, bound, geocoder):
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "")
    await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    assert geocoder.calls == []


# ---- the contact requirement ------------------------------------------------

async def test_geocoding_is_off_without_a_contact(monkeypatch):
    """
    Nominatim blocks a request whose User-Agent does not identify the caller,
    so "enabled" is defined as "we can identify ourselves" rather than a switch
    somebody can flip into a wall of 403s.
    """
    monkeypatch.setattr(settings, "geocoder_contact", "")
    assert settings.geocoding_enabled is False
    assert geocoding.provider() is None


async def test_normalise_collapses_only_case_and_space():
    assert geocoding.normalise("  Main   St ") == "main st"
    # Deliberately not cleverer: merging "St" and "Street" would collide
    # addresses a geocoder distinguishes, and a wrong cache hit is worse than
    # a second lookup.
    assert geocoding.normalise("Main Street") != geocoding.normalise("Main St")


# ---- the Nominatim adapter --------------------------------------------------
#
# `NominatimGeocoder` imports httpx inside `lookup`, so the module attribute is
# patched on httpx itself rather than on the service.

def _install(monkeypatch, handler):
    import httpx
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)


async def test_the_request_identifies_itself(monkeypatch):
    """
    Nominatim's usage policy requires a User-Agent naming the caller, and
    blocks the library default. Getting this wrong is a wall of 403s that looks
    like the address being wrong.
    """
    import httpx
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["ua"] = request.headers.get("user-agent", "")
        seen["q"] = request.url.params.get("q")
        return httpx.Response(200, json=[{"lat": "39.8", "lon": "-89.6"}])

    _install(monkeypatch, handler)
    monkeypatch.setattr(settings, "geocoder_contact", "ops@example.invalid")
    monkeypatch.setattr(settings, "geocoder_min_interval_seconds", 0.0)

    got = await geocoding.NominatimGeocoder().lookup("maple park pool")
    assert got == geocoding.Coordinates(39.8, -89.6)
    assert "skylight-local" in seen["ua"]
    assert "ops@example.invalid" in seen["ua"], \
        "the contact has to reach a human, or the policy is not met"
    assert seen["q"] == "maple park pool"


async def test_no_results_is_a_miss_not_an_error(monkeypatch):
    import httpx
    _install(monkeypatch, lambda r: httpx.Response(200, json=[]))
    monkeypatch.setattr(settings, "geocoder_contact", "ops@example.invalid")
    monkeypatch.setattr(settings, "geocoder_min_interval_seconds", 0.0)
    assert await geocoding.NominatimGeocoder().lookup("nowhere") is None


async def test_an_unrecognised_shape_is_a_miss_not_a_crash(monkeypatch):
    """A 200 we cannot parse must not take down the write that triggered it."""
    import httpx
    _install(monkeypatch, lambda r: httpx.Response(200, json=[{"unexpected": 1}]))
    monkeypatch.setattr(settings, "geocoder_contact", "ops@example.invalid")
    monkeypatch.setattr(settings, "geocoder_min_interval_seconds", 0.0)
    assert await geocoding.NominatimGeocoder().lookup("odd") is None


async def test_calls_are_spaced_to_the_policy(monkeypatch):
    """
    One request per second is the policy. The cache makes steady state near
    zero, but a cold start on a full calendar would burst without this.
    """
    import time

    import httpx
    _install(monkeypatch, lambda r: httpx.Response(200, json=[{"lat": "1", "lon": "2"}]))
    monkeypatch.setattr(settings, "geocoder_contact", "ops@example.invalid")
    monkeypatch.setattr(settings, "geocoder_min_interval_seconds", 0.25)

    g = geocoding.NominatimGeocoder()
    started = time.monotonic()
    await g.lookup("one")
    await g.lookup("two")
    assert time.monotonic() - started >= 0.25, "the second call must wait"


# ---- what actually gets sent (#197, refined against the live service) --------

def test_coarse_keeps_the_tail_not_the_venue():
    """
    Weather is not more precise than a city, so the building buys nothing — and
    asking for less means sending less. It also resolves *better*: a leading
    venue name and the comma inside "Michigan Avenue, Northwest" both break the
    parse, and the tail alone is unambiguous.
    """
    got = geocoding.coarse("City Science Museum\n"
                           "500 Michigan Avenue, Northwest, Washington, "
                           "District of Columbia 20010")
    assert got == "northwest, washington, district of columbia 20010"
    assert "museum" not in got, "the venue name must not leave"
    assert "500" not in got, "nor the street number"


def test_coarse_repairs_the_state_zip_hyphen():
    """
    Google Calendar writes "IL-62704". Left alone it does not miss, it matches
    somewhere else — 13km away in the case measured — and confidently wrong
    weather is worse than none.
    """
    assert "il 62704" in geocoding.coarse("100 Oak Street,Springfield,IL-62704 US")


def test_coarse_leaves_a_short_location_whole():
    """"Pine Hollow Elementary School" is one component and resolves fine."""
    assert geocoding.coarse("Pine Hollow Elementary School") == \
        "pine hollow elementary school"


def test_a_bare_postcode_is_safe_with_a_country_restriction(monkeypatch):
    """
    "20010" alone matched San Sebastián, Spain. With `countrycodes=us` the same
    query is Washington DC — and closer to the real address than the coarse
    street tail managed — so the refusal would be discarding a good answer.
    """
    monkeypatch.setattr(settings, "geocoder_country", "us")
    assert geocoding.coarse("20010") == "20010"


def test_a_bare_postcode_is_refused_without_one(monkeypatch):
    """Unrestricted, a lone numeric token is a coin flip across the planet."""
    monkeypatch.setattr(settings, "geocoder_country", "")
    assert geocoding.coarse("20010") == ""
    assert geocoding.coarse("  20010  ") == ""


async def test_a_bare_postcode_is_never_asked_unrestricted(client, bound, geocoder,
                                                            monkeypatch):
    monkeypatch.setattr(settings, "geocoder_country", "")
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "20010")
    r = await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    assert r.status_code == 200
    assert geocoder.calls == [], "refusing beats asking a question with a wrong answer"
    assert r.json()["data"]["attributes"]["geocoding_attempted"] is False


async def test_the_coarse_query_is_what_reaches_the_geocoder(client, bound, geocoder):
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "Springfield Community Center, 200 Elm Rd, "
                                    "Springfield, IL 62704, USA")
    await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    assert geocoder.calls == ["springfield, il 62704, usa"], geocoder.calls


async def test_the_cache_key_stays_the_full_location(client, bound, geocoder):
    """
    Two venues in one town must not collide. The key is specific; only the
    question is vague.
    """
    _n, _t, hdr = bound
    a = await _event(client, hdr, "Pool, 1 First St, Springfield, IL 62704, USA")
    b = await _event(client, hdr, "Rink, 2 Second St, Springfield, IL 62704, USA")
    await client.post(f"/hq/calendar_events/{a}/geocode", headers=hdr)
    await client.post(f"/hq/calendar_events/{b}/geocode", headers=hdr)

    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(GeocodeCache))).scalars().all()
    assert len(rows) == 2, "distinct venues keep distinct cache rows"
    assert {r.asked for r in rows} == {"springfield, il 62704, usa"}, \
        "…while asking the same coarse question of both"


async def test_the_country_restriction_rides_as_a_parameter(monkeypatch):
    """
    A parameter, not "usa" glued onto the query — so the restriction cannot be
    re-parsed as part of the address.
    """
    import httpx
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["cc"] = request.url.params.get("countrycodes")
        seen["q"] = request.url.params.get("q")
        return httpx.Response(200, json=[{"lat": "39.8", "lon": "-89.6"}])

    _install(monkeypatch, handler)
    monkeypatch.setattr(settings, "geocoder_contact", "ops@example.invalid")
    monkeypatch.setattr(settings, "geocoder_country", "us")
    monkeypatch.setattr(settings, "geocoder_min_interval_seconds", 0.0)

    await geocoding.NominatimGeocoder().lookup("20010")
    assert seen["cc"] == "us"
    assert seen["q"] == "20010", "the country must not be appended to the query"


async def test_no_country_means_no_parameter(monkeypatch):
    import httpx
    seen = {}
    _install(monkeypatch, lambda r: (seen.update(cc=r.url.params.get("countrycodes")),
                                     httpx.Response(200, json=[]))[1])
    monkeypatch.setattr(settings, "geocoder_contact", "ops@example.invalid")
    monkeypatch.setattr(settings, "geocoder_country", "")
    monkeypatch.setattr(settings, "geocoder_min_interval_seconds", 0.0)
    await geocoding.NominatimGeocoder().lookup("anywhere")
    assert seen["cc"] is None


# ---- things that are not places (#197) --------------------------------------

def test_a_meeting_url_is_never_geocoded():
    """
    A real location in this calendar was a Zoom URL carrying its password.
    Geocoding it would hand a meeting link to a third party in exchange for
    nothing — it was never going to resolve.
    """
    url = "https://example.zoom.us/j/12345678901?pwd=abcdefghijklmnopqrstuvwxyz"
    assert geocoding.is_a_place(url) is False
    assert geocoding.coarse(url) == ""


def test_other_meeting_links_are_refused_too():
    for link in ("https://meet.google.com/abc-defg-hij",
                 "https://teams.microsoft.com/l/meetup-join/x",
                 "tel:+15551234567"):
        assert geocoding.is_a_place(link) is False, link


def test_a_venue_name_is_still_a_place():
    """`is_a_place` is about URLs, not about specificity — see #211 for that."""
    assert geocoding.is_a_place("Pine Hollow Elementary School") is True
    assert geocoding.is_a_place("Innovation 203") is True


# ---- a name is not a location (#211) ----------------------------------------

MEASURED = [
    # query,                where it actually resolved to, in the real world
    ("innovation 203",      "another state, thousands of km away"),
    ("innovation 105",      "another state, thousands of km away"),
    ("enterprise 176",      "another state, ~2000 km away"),
    ("exploration 101",     "another state, ~1600 km away"),
    ("starlight dance",     "a dance studio ~600 km away"),
    ("star trek wall, nrg", "a miss, but only by luck"),
]


@pytest.mark.parametrize("query,resolved_to", MEASURED)
def test_a_name_without_a_place_is_refused(query, resolved_to):
    """
    Each of these was sent to the live geocoder once and came back confident
    and wrong. Wrong weather is worse than none because it looks fine.
    """
    assert geocoding.has_a_geographic_anchor(query) is False, resolved_to


@pytest.mark.parametrize("query", [
    "springfield, il 62704, usa",
    "northwest, washington, district of columbia 20010",
    "42 willow ln., shelbyville, il 62565",
    "decatur, il 62521, usa",
    "washington, dc 20500, usa",
])
def test_a_real_address_still_goes_through(query):
    assert geocoding.has_a_geographic_anchor(query) is True


def test_a_two_letter_word_that_is_not_a_state_is_not_an_anchor():
    """"nrg" and "dr" are two letters and mean nothing about where."""
    assert geocoding.has_a_geographic_anchor("star trek wall, nrg") is False
    assert geocoding.has_a_geographic_anchor("my dr appointment") is False


async def test_a_room_name_never_reaches_the_geocoder(client, bound, geocoder):
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "Innovation 203")
    r = await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    assert r.status_code == 200
    assert geocoder.calls == [], "a room name resolves to another state"
    body = r.json()
    assert body.get("lat") is None and body.get("lng") is None


async def test_a_refused_query_is_not_cached_as_a_settled_miss(
        client, bound, geocoder):
    """
    A refusal must stay retryable: it is our judgement, not the geocoder's
    answer, and a later release may judge differently.
    """
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "Innovation 203")
    await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(GeocodeCache))).scalars().all()
    assert rows == []


async def test_a_url_location_never_reaches_the_geocoder(client, bound, geocoder):
    _n, _t, hdr = bound
    eid = await _event(client, hdr,
                       "https://example.zoom.us/j/12345678901?pwd=secret")
    r = await client.post(f"/hq/calendar_events/{eid}/geocode", headers=hdr)
    assert r.status_code == 200
    assert geocoder.calls == [], "a meeting URL must not be sent anywhere"
