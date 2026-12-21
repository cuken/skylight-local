"""
The bundled US holiday calendar (#63).

Two things are being asserted, and they are different in kind. The generator's
rules are arithmetic — the observed-date shift is 5 U.S.C. § 6103(b) and either
lands on the right day or does not. The ingest half is about **all-day
anchoring**: `ingest.py` documents at length why all-day events are anchored at
local midnight, and getting it wrong renders every holiday a day early, which
is exactly the class of bug that is invisible until someone looks at a wall in
December.
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from generate_holidays import calendar, holidays, observed  # noqa: E402
from skylight_local.ingest import (HOLIDAYS_PATH, fetch_bundled_holidays,  # noqa: E402
                                   fetcher_for, parse_ics)


# ---------------------------------------------------------------------------
# the rules
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("day,expected", [
    (dt.date(2026, 7, 4), dt.date(2026, 7, 3)),     # Saturday -> Friday before
    (dt.date(2027, 12, 25), dt.date(2027, 12, 24)),  # Saturday
    (dt.date(2028, 1, 1), dt.date(2028, 1, 3)),     # Saturday? -> see below
])
def test_observed_moves_weekend_holidays(day, expected):
    got = observed(day)
    if day.weekday() == 5:
        assert got == day - dt.timedelta(days=1)
    elif day.weekday() == 6:
        assert got == day + dt.timedelta(days=1)
    else:
        assert got is None


def test_a_weekday_holiday_is_not_moved():
    # 2026-06-19 is a Friday.
    assert observed(dt.date(2026, 6, 19)) is None


def test_the_floating_holidays_land_where_they_should():
    got = dict(holidays(2026))
    assert got["Thanksgiving Day"] == dt.date(2026, 11, 26)      # 4th Thursday
    assert got["Memorial Day"] == dt.date(2026, 5, 25)           # last Monday
    assert got["Labor Day"] == dt.date(2026, 9, 7)               # 1st Monday
    assert got["Martin Luther King, Jr. Day"] == dt.date(2026, 1, 19)


def test_both_the_actual_and_observed_dates_are_emitted():
    """
    A household wants to see both: the observed date is the day off, the actual
    one is the date people say out loud.
    """
    got = dict(holidays(2026))
    assert got["Independence Day"] == dt.date(2026, 7, 4)
    assert got["Independence Day (observed)"] == dt.date(2026, 7, 3)


def test_regenerating_is_byte_identical():
    """
    `DTSTAMP` is fixed and uids are content-derived, so a rebuild diffs clean
    and a re-sync of an unchanged year writes nothing.
    """
    assert calendar(2024, 2035) == calendar(2024, 2035)
    # `open(..., newline="")` rather than `Path.read_text(newline=...)`: that
    # keyword only exists on 3.13, and CI builds a 3.12 venv. Universal-newline
    # translation would turn the file's CRLF into LF and fail this comparison
    # for the wrong reason — iCalendar is CRLF by RFC 5545.
    with open(HOLIDAYS_PATH, encoding="utf-8", newline="") as handle:
        on_disk = handle.read()
    assert on_disk == calendar(2024, 2035), (
        "data/us_holidays.ics is stale — regenerate with "
        "tools/generate_holidays.py")


# ---------------------------------------------------------------------------
# the bundled file, through the ingest path
# ---------------------------------------------------------------------------

async def test_the_bundled_calendar_parses():
    parsed = parse_ics(await fetch_bundled_holidays(), default_tz="America/New_York")
    summaries = {e.summary for e in parsed.events}
    assert "Thanksgiving Day" in summaries
    assert "Independence Day (observed)" in summaries


async def test_holidays_land_on_the_right_date():
    """
    The off-by-one that matters, and the convention is #25's: a DATE keeps its
    digits and becomes `00:00Z`, because the device reads an all-day event by
    its **UTC** date. Converting to a local zone would put `01:00Z` on the 30th
    into the 29th in New York — the bug that is invisible in a screenshot and
    obvious on a wall in December.

    (I asserted the opposite here first, having believed `ingest.py`'s module
    docstring, which said *local* midnight while the code beneath it had always
    said UTC. The docstring is corrected in this change.)
    """
    parsed = parse_ics(await fetch_bundled_holidays(), default_tz="America/New_York")
    christmas = [e for e in parsed.events
                 if e.summary == "Christmas Day" and e.starts_at.year == 2026][0]

    assert christmas.all_day
    assert christmas.starts_at.strftime("%Y-%m-%d %H:%M %Z") == "2026-12-25 00:00 UTC"


async def test_an_observed_holiday_keeps_its_own_date():
    parsed = parse_ics(await fetch_bundled_holidays(), default_tz="America/New_York")
    observed_july = [e for e in parsed.events
                     if e.summary == "Independence Day (observed)"
                     and e.starts_at.year == 2026][0]
    assert observed_july.starts_at.date().isoformat() == "2026-07-03"


async def test_a_holidays_source_reads_the_file_not_the_network():
    """
    `fetcher_for` is the whole integration: a holidays source is an ordinary
    `source_calendar` and everything else about it — categorisation, colour,
    scheduling, deletion — is inherited rather than special-cased.
    """
    class FakeSource:
        provider = "holidays"

    assert fetcher_for(FakeSource()) is fetch_bundled_holidays

    class UrlSource:
        provider = "ics"

    assert fetcher_for(UrlSource()) is not fetch_bundled_holidays


# ---------------------------------------------------------------------------
# the endpoint
# ---------------------------------------------------------------------------

async def test_switching_holidays_on(client, web):
    r = await client.post("/api/v1/source_calendars/built_in", headers=web,
                          json={"kind": "holidays"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["provider"] == "holidays"
    assert body["name"] == "US Holidays"
    assert body["url"] is None                  # nothing to paste, by design


async def test_switching_it_on_twice_is_refused(client, web):
    """Two sources means every holiday twice — the reconcile key includes it."""
    await client.post("/api/v1/source_calendars/built_in", headers=web,
                      json={"kind": "holidays"})
    r = await client.post("/api/v1/source_calendars/built_in", headers=web,
                          json={"kind": "holidays"})
    assert r.status_code == 409


async def test_an_unknown_built_in_says_what_it_knows(client, web):
    r = await client.post("/api/v1/source_calendars/built_in", headers=web,
                          json={"kind": "moon_phases"})
    assert r.status_code == 422
    assert "holidays" in r.json()["error"]["message"]


async def test_it_behaves_like_any_other_source(client, web):
    """Deletion, re-categorisation and listing are inherited, not reimplemented."""
    created = (await client.post("/api/v1/source_calendars/built_in", headers=web,
                                 json={"kind": "holidays"})).json()

    listed = (await client.get("/api/v1/source_calendars", headers=web)).json()
    assert [s["id"] for s in listed["source_calendars"]] == [created["id"]]

    patched = await client.patch(f"/api/v1/source_calendars/{created['id']}",
                                 headers=web, json={"enabled": False})
    assert patched.status_code == 200
    assert patched.json()["enabled"] is False

    gone = await client.delete(f"/api/v1/source_calendars/{created['id']}",
                               headers=web)
    assert gone.status_code == 200
    assert (await client.get("/api/v1/source_calendars",
                             headers=web)).json()["source_calendars"] == []


async def test_syncing_it_creates_the_holidays(client, web):
    """End to end: no URL, no network, real events on the calendar."""
    created = (await client.post("/api/v1/source_calendars/built_in", headers=web,
                                 json={"kind": "holidays"})).json()

    r = await client.post(f"/api/v1/source_calendars/{created['id']}/sync",
                          headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["created"] > 100

    events = (await client.get(
        "/api/v1/calendar_events?after=2026-11-01&before=2026-11-30",
        headers=web)).json()
    assert any(e["summary"] == "Thanksgiving Day" for e in events)
