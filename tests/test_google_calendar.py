"""
Google Calendar normalisation and delta-safe reconcile.

No network anywhere: every test drives recorded-shape `events.list` payloads
through the parser, the same rule the ICS ingest follows.
"""
import datetime as dt

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.models import CalendarEvent, Household, SourceCalendar
from skylight_local.providers.google_calendar import (GooglePage, apply_page,
                                                      normalise_event,
                                                      parse_events_page)

UTC = dt.timezone.utc


def timed(eid, uid, summary, start, end, tz="America/New_York", **extra):
    item = {
        "id": eid, "iCalUID": uid, "status": "confirmed", "summary": summary,
        "start": {"dateTime": start, "timeZone": tz},
        "end": {"dateTime": end, "timeZone": tz},
    }
    item.update(extra)
    return item


# ---- normalisation ----------------------------------------------------------

def test_timed_event_becomes_utc_and_keeps_its_zone():
    e = normalise_event(timed("a", "a@g", "Standup",
                              "2026-10-06T09:00:00-04:00", "2026-10-06T09:30:00-04:00"))
    assert e.starts_at == dt.datetime(2026, 10, 6, 13, 0, tzinfo=UTC)
    assert e.ends_at == dt.datetime(2026, 10, 6, 13, 30, tzinfo=UTC)
    assert e.timezone == "America/New_York"
    assert e.all_day is False


def test_all_day_anchors_at_utc_midnight():
    """
    Not local midnight. The device reads an all-day event by its UTC date and
    ignores both timezones, so local midnight renders it on the wrong day for
    half the year (#25).
    """
    e = normalise_event({"id": "b", "iCalUID": "b@g", "status": "confirmed",
                         "summary": "Birthday",
                         "start": {"date": "2026-09-04"},
                         "end": {"date": "2026-09-05"}})
    assert e.all_day is True
    assert e.starts_at == dt.datetime(2026, 9, 4, 0, 0, tzinfo=UTC)
    assert e.ends_at == dt.datetime(2026, 9, 5, 0, 0, tzinfo=UTC)


def test_utc_until_is_restated_as_local_wall_clock():
    """
    The consumer expands with `ignoretz=True`, which DISCARDS a zone rather than
    converting it. A `UNTIL=...Z` left alone would clip the series in the wrong
    frame of reference and silently drop the last occurrences.
    """
    e = normalise_event(timed(
        "a", "a@g", "Standup", "2026-10-06T09:00:00-04:00", "2026-10-06T09:30:00-04:00",
        recurrence=["RRULE:FREQ=WEEKLY;BYDAY=TU;UNTIL=20261121T235959Z"]))
    # 23:59:59Z on 21 Nov is 18:59:59 in New York (EST, -5).
    assert e.rrule == "RRULE:FREQ=WEEKLY;BYDAY=TU;UNTIL=20261121T185959"


def test_exdate_is_restated_too():
    e = normalise_event(timed(
        "a", "a@g", "Piano", "2026-09-01T09:00:00-04:00", "2026-09-01T10:00:00-04:00",
        recurrence=["RRULE:FREQ=DAILY;COUNT=5", "EXDATE:20260903T130000Z"]))
    assert "EXDATE:20260903T090000" in e.rrule, e.rrule


def test_exclusions_without_a_rule_are_dropped():
    """An EXDATE with no RRULE makes rrulestr yield nothing and the event vanish."""
    e = normalise_event(timed(
        "a", "a@g", "One off", "2026-09-01T09:00:00-04:00", "2026-09-01T10:00:00-04:00",
        recurrence=["EXDATE:20260903T130000Z"]))
    assert e.rrule is None


def test_an_override_keeps_its_masters_uid():
    """
    Google gives an override the same iCalUID as its series; the pair
    (uid, recurrence_id) is what identifies the instance, which is exactly the
    key our tables already use.
    """
    e = normalise_event(timed(
        "a_2026", "a@g", "Standup (moved)",
        "2026-10-13T11:00:00-04:00", "2026-10-13T11:30:00-04:00",
        recurringEventId="a",
        originalStartTime={"dateTime": "2026-10-13T09:00:00-04:00",
                           "timeZone": "America/New_York"}))
    assert e.uid == "a@g"
    assert e.recurrence_id == dt.datetime(2026, 10, 13, 13, 0, tzinfo=UTC)


def test_an_event_without_a_start_is_skipped_not_crashed():
    assert normalise_event({"id": "x", "status": "confirmed"}) is None


# ---- page parsing -----------------------------------------------------------

def test_cancelled_entries_become_deletions_not_events():
    page = parse_events_page({"items": [
        timed("a", "a@g", "Live", "2026-10-06T09:00:00-04:00", "2026-10-06T09:30:00-04:00"),
        {"id": "b", "iCalUID": "b@g", "status": "cancelled"},
    ], "nextSyncToken": "TOK"})
    assert [e.summary for e in page.events] == ["Live"]
    assert page.deletions == [("b@g", None)]
    assert page.next_sync_token == "TOK"


def test_a_cancelled_instance_is_keyed_by_its_original_start():
    """A removed single occurrence carries no start of its own — only the one it replaced."""
    page = parse_events_page({"items": [{
        "id": "a_2026", "iCalUID": "a@g", "status": "cancelled",
        "recurringEventId": "a",
        "originalStartTime": {"dateTime": "2026-10-13T09:00:00-04:00",
                              "timeZone": "America/New_York"},
    }]})
    assert page.events == []
    assert page.deletions == [("a@g", dt.datetime(2026, 10, 13, 13, 0, tzinfo=UTC))]


def test_page_token_is_surfaced_for_paging():
    page = parse_events_page({"items": [], "nextPageToken": "PAGE2"})
    assert page.next_page_token == "PAGE2"
    assert page.next_sync_token is None


# ---- the delta-safe reconcile ----------------------------------------------

@pytest.fixture
async def source(app):
    async with dbmod.sessionmaker()() as s:
        hh = Household(name="G", timezone="America/New_York")
        s.add(hh); await s.commit(); await s.refresh(hh)
        sc = SourceCalendar(household_id=hh.id, provider="google",
                            email="x@example.com", direction="one_way")
        s.add(sc); await s.commit(); await s.refresh(sc)
        return sc.id, hh.id


async def _events(household_id):
    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(CalendarEvent).where(
            CalendarEvent.household_id == household_id))).scalars().all()
        return {r.uid: r for r in rows}


async def test_a_delta_never_deletes_what_it_omits(source):
    """
    THE hazard. `ingest.sync_source_calendar` prunes any row absent from the
    document, which is right for a whole ICS file and would wipe the calendar
    here: an incremental page says "these changed", not "these are all of them".
    """
    sid, hid = source
    first = parse_events_page({"items": [
        timed("a", "a@g", "Alpha", "2026-10-06T09:00:00-04:00", "2026-10-06T09:30:00-04:00"),
        timed("b", "b@g", "Beta", "2026-10-07T09:00:00-04:00", "2026-10-07T09:30:00-04:00"),
    ], "nextSyncToken": "T1"})
    async with dbmod.sessionmaker()() as s:
        sc = await s.get(SourceCalendar, sid)
        await apply_page(sc, first, s, full_sync=True)
        await s.commit()
    assert set((await _events(hid)).keys()) == {"a@g", "b@g"}

    # A later delta mentions only Alpha. Beta must survive untouched.
    delta = parse_events_page({"items": [
        timed("a", "a@g", "Alpha renamed",
              "2026-10-06T09:00:00-04:00", "2026-10-06T09:30:00-04:00"),
    ], "nextSyncToken": "T2"})
    async with dbmod.sessionmaker()() as s:
        sc = await s.get(SourceCalendar, sid)
        result = await apply_page(sc, delta, s)
        await s.commit()

    rows = await _events(hid)
    assert set(rows.keys()) == {"a@g", "b@g"}, "the delta deleted an untouched event"
    assert rows["a@g"].summary == "Alpha renamed"
    assert result.deleted == 0


async def test_a_stated_cancellation_does_delete(source):
    sid, hid = source
    async with dbmod.sessionmaker()() as s:
        sc = await s.get(SourceCalendar, sid)
        await apply_page(sc, parse_events_page({"items": [
            timed("a", "a@g", "Alpha", "2026-10-06T09:00:00-04:00", "2026-10-06T09:30:00-04:00"),
            timed("b", "b@g", "Beta", "2026-10-07T09:00:00-04:00", "2026-10-07T09:30:00-04:00"),
        ]}), s, full_sync=True)
        await s.commit()

    async with dbmod.sessionmaker()() as s:
        sc = await s.get(SourceCalendar, sid)
        result = await apply_page(sc, parse_events_page({"items": [
            {"id": "b", "iCalUID": "b@g", "status": "cancelled"},
        ]}), s)
        await s.commit()

    assert set((await _events(hid)).keys()) == {"a@g"}
    assert result.deleted == 1


async def test_a_full_sync_does_prune_absent_rows(source):
    """
    After a 410 the token is dropped and we re-enumerate. There, absence IS
    authoritative again — otherwise deletions missed while the token was expired
    would linger on the frame forever.
    """
    sid, hid = source
    async with dbmod.sessionmaker()() as s:
        sc = await s.get(SourceCalendar, sid)
        await apply_page(sc, parse_events_page({"items": [
            timed("a", "a@g", "Alpha", "2026-10-06T09:00:00-04:00", "2026-10-06T09:30:00-04:00"),
            timed("b", "b@g", "Beta", "2026-10-07T09:00:00-04:00", "2026-10-07T09:30:00-04:00"),
        ]}), s, full_sync=True)
        await s.commit()

    async with dbmod.sessionmaker()() as s:
        sc = await s.get(SourceCalendar, sid)
        result = await apply_page(sc, parse_events_page({"items": [
            timed("a", "a@g", "Alpha", "2026-10-06T09:00:00-04:00", "2026-10-06T09:30:00-04:00"),
        ]}), s, full_sync=True)
        await s.commit()

    assert set((await _events(hid)).keys()) == {"a@g"}
    assert result.deleted == 1


async def test_reapplying_the_same_page_changes_nothing(source):
    """Idempotence: a quiet poll must not churn rows or wake the device."""
    sid, hid = source
    page = parse_events_page({"items": [
        timed("a", "a@g", "Alpha", "2026-10-06T09:00:00-04:00", "2026-10-06T09:30:00-04:00"),
    ]})
    async with dbmod.sessionmaker()() as s:
        sc = await s.get(SourceCalendar, sid)
        await apply_page(sc, page, s, full_sync=True)
        await s.commit()
    async with dbmod.sessionmaker()() as s:
        sc = await s.get(SourceCalendar, sid)
        again = await apply_page(sc, page, s)
        await s.commit()

    assert (again.created, again.deleted) == (0, 0)
    assert len(await _events(hid)) == 1


async def test_an_override_is_linked_to_its_master(source):
    """The override must become a child row, not a second standalone event."""
    sid, hid = source
    page = parse_events_page({"items": [
        timed("a", "a@g", "Standup", "2026-10-06T09:00:00-04:00",
              "2026-10-06T09:30:00-04:00",
              recurrence=["RRULE:FREQ=WEEKLY;BYDAY=TU"]),
        timed("a_1", "a@g", "Standup (moved)", "2026-10-13T11:00:00-04:00",
              "2026-10-13T11:30:00-04:00", recurringEventId="a",
              originalStartTime={"dateTime": "2026-10-13T09:00:00-04:00",
                                 "timeZone": "America/New_York"}),
    ]})
    async with dbmod.sessionmaker()() as s:
        sc = await s.get(SourceCalendar, sid)
        await apply_page(sc, page, s, full_sync=True)
        await s.commit()

    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(CalendarEvent).where(
            CalendarEvent.household_id == hid))).scalars().all()
    master = [r for r in rows if r.recurrence_id is None][0]
    override = [r for r in rows if r.recurrence_id is not None][0]
    assert master.rrule == "RRULE:FREQ=WEEKLY;BYDAY=TU"
    assert override.master_id == master.id
    assert override.summary == "Standup (moved)"
