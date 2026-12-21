"""
Google sync end to end: paging, cursors, and the two-way write path.

Still no network — the provider's `transport` seam answers from recorded shapes.
What is exercised here is everything between the HTTP client and the database:
which requests get made, what happens to the cursor, and the rules about when a
deletion is allowed to be believed.
"""
from __future__ import annotations

import datetime as dt
import json
import urllib.parse

import httpx
import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import (CalendarAccount, CalendarEvent,
                                   CalendarWriteback, Category, SourceCalendar)
from skylight_local.providers import base as providers
from skylight_local.providers.google_http import google
from skylight_local.services import calendar_sync, calendar_writeback

UTC = dt.timezone.utc


def timed(eid, uid, summary, start, end, **extra):
    item = {"id": eid, "iCalUID": uid, "status": "confirmed", "summary": summary,
            "start": {"dateTime": start, "timeZone": "America/New_York"},
            "end": {"dateTime": end, "timeZone": "America/New_York"}}
    item.update(extra)
    return item


ALPHA = timed("a", "a@g", "Alpha", "2026-10-06T09:00:00-04:00",
              "2026-10-06T09:30:00-04:00")
BETA = timed("b", "b@g", "Beta", "2026-10-07T09:00:00-04:00",
             "2026-10-07T09:30:00-04:00")


class Google:
    """A scripted Google, recording every request it answered."""

    def __init__(self, pages=None, writes=None):
        self.pages = list(pages or [])
        self.writes = writes or {}
        self.requests: list[httpx.Request] = []
        google.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "at-fresh",
                                             "expires_in": 3600})
        if "/events" in url and request.method == "GET":
            if not self.pages:
                return httpx.Response(200, json={"items": []})
            page = self.pages.pop(0)
            if isinstance(page, httpx.Response):
                return page
            return httpx.Response(200, json=page)
        if "/events" in url:
            handler = self.writes.get(request.method)
            if handler is None:
                return httpx.Response(200, json={"id": "remote-1",
                                                 "etag": '"v1"',
                                                 "iCalUID": "remote-1@google.com"})
            return handler(request) if callable(handler) else handler
        return httpx.Response(404, json={"error": {"message": url}})

    def params(self, index=0) -> dict:
        gets = [r for r in self.requests if "/events" in str(r.url)
                and r.method == "GET"]
        return dict(urllib.parse.parse_qsl(gets[index].url.query.decode()))


@pytest.fixture(autouse=True)
def configured():
    before = (settings.google_client_id, settings.google_client_secret)
    settings.google_client_id = "client-id"
    settings.google_client_secret = "client-secret"
    yield
    settings.google_client_id, settings.google_client_secret = before
    google.transport = None


@pytest.fixture
async def linked(app, household):
    """A household with a two-way Google source and a profile."""
    from skylight_local import crypto

    async with dbmod.sessionmaker()() as s:
        account = CalendarAccount(
            household_id=household.id, provider="google",
            external_id="me@example.com", email="me@example.com",
            access_token=crypto.encrypt("at-1"),
            refresh_token=crypto.encrypt("rt-1"),
            token_expires_at=dt.datetime.now(UTC) + dt.timedelta(hours=1),
            status="active")
        category = Category(household_id=household.id, label="Alex")
        s.add_all([account, category])
        await s.commit()
        await s.refresh(account)
        await s.refresh(category)
        source = SourceCalendar(
            household_id=household.id, provider="google",
            calendar_account_id=account.id, remote_id="me@example.com",
            direction="two_way", category_id=category.id, enabled=True)
        s.add(source)
        await s.commit()
        await s.refresh(source)
        return source.id, account.id, household.id


async def run_sync(source_id, *, full=False):
    async with dbmod.sessionmaker()() as s:
        source = await s.get(SourceCalendar, source_id)
        result = await calendar_sync.sync(s, source, full=full,
                                          default_tz="America/New_York")
        await s.commit()
        return result


async def stored(household_id):
    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(CalendarEvent).where(
            CalendarEvent.household_id == household_id))).scalars().all()
        return {row.uid: row for row in rows}


# ---- the read path ----------------------------------------------------------

async def test_a_first_sync_enumerates_and_stores_the_cursor(linked):
    source_id, _account, household_id = linked
    api = Google(pages=[{"items": [ALPHA, BETA], "nextSyncToken": "TOK1"}])

    result = await run_sync(source_id)
    assert result.created == 2
    assert set((await stored(household_id))) == {"a@g", "b@g"}

    params = api.params()
    # Unexpanded series: the master keeps its recurrence array and overrides
    # arrive separately. Pre-expansion would turn one row into hundreds.
    assert params["singleEvents"] == "false"
    # No time window on a first enumeration — Google will not issue a usable
    # syncToken for a bounded query, and the cursor is the whole point.
    assert "timeMin" not in params and "syncToken" not in params

    async with dbmod.sessionmaker()() as s:
        assert (await s.get(SourceCalendar, source_id)).sync_token == "TOK1"


async def test_the_second_sync_sends_the_cursor(linked):
    source_id, _account, household_id = linked
    api = Google(pages=[{"items": [ALPHA], "nextSyncToken": "TOK1"},
                        {"items": [], "nextSyncToken": "TOK2"}])
    await run_sync(source_id)
    await run_sync(source_id)
    assert api.params(1)["syncToken"] == "TOK1"
    # A delta must ask for deletions; a full enumeration simply omits them.
    assert api.params(1)["showDeleted"] == "true"
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(SourceCalendar, source_id)).sync_token == "TOK2"


async def test_every_page_is_read_before_anything_is_pruned(linked):
    """
    A full enumeration may only delete rows absent from a *complete* picture.
    Applying page by page would hand the reconcile page one and let it delete
    everything on the pages it had not read yet.
    """
    source_id, _account, household_id = linked
    Google(pages=[{"items": [ALPHA], "nextPageToken": "P2"},
                  {"items": [BETA], "nextSyncToken": "TOK1"}])
    result = await run_sync(source_id)
    assert (result.created, result.deleted) == (2, 0)
    assert set((await stored(household_id))) == {"a@g", "b@g"}


async def test_a_delta_does_not_delete_what_it_omits(linked):
    source_id, _account, household_id = linked
    Google(pages=[{"items": [ALPHA, BETA], "nextSyncToken": "TOK1"},
                  {"items": [], "nextSyncToken": "TOK2"}])
    await run_sync(source_id)
    result = await run_sync(source_id)
    assert result.deleted == 0
    assert set((await stored(household_id))) == {"a@g", "b@g"}


async def test_a_stated_cancellation_deletes(linked):
    source_id, _account, household_id = linked
    Google(pages=[{"items": [ALPHA, BETA], "nextSyncToken": "TOK1"},
                  {"items": [{"id": "b", "iCalUID": "b@g", "status": "cancelled"}],
                   "nextSyncToken": "TOK2"}])
    await run_sync(source_id)
    result = await run_sync(source_id)
    assert result.deleted == 1
    assert set((await stored(household_id))) == {"a@g"}


async def test_an_expired_cursor_self_heals_without_looking_like_an_error(linked):
    """
    `410` is control flow. It must not touch `last_error` or
    `consecutive_failures` and must never read as `needs_reauth` — otherwise
    people reconnect healthy accounts and lose their calendar-to-profile mapping.
    """
    source_id, account_id, household_id = linked
    Google(pages=[{"items": [ALPHA], "nextSyncToken": "TOK1"},
                  httpx.Response(410, json={"error": {"message": "Sync token is no longer valid"}}),
                  {"items": [ALPHA, BETA], "nextSyncToken": "TOK2"}])
    await run_sync(source_id)
    result = await run_sync(source_id)

    assert result.created == 1                     # Beta arrived on the resync
    async with dbmod.sessionmaker()() as s:
        source = await s.get(SourceCalendar, source_id)
        account = await s.get(CalendarAccount, account_id)
        assert source.sync_token == "TOK2"
        assert source.last_error is None
        assert source.consecutive_failures == 0
        assert account.status == "active"


async def test_a_resync_after_an_expired_cursor_does_prune(linked):
    """The other half: once re-enumerating, absence IS authoritative again, or
    deletions missed while the cursor was dead would linger forever."""
    source_id, _account, household_id = linked
    Google(pages=[{"items": [ALPHA, BETA], "nextSyncToken": "TOK1"},
                  httpx.Response(410, json={}),
                  {"items": [ALPHA], "nextSyncToken": "TOK2"}])
    await run_sync(source_id)
    result = await run_sync(source_id)
    assert result.deleted == 1
    assert set((await stored(household_id))) == {"a@g"}


async def test_a_401_refreshes_once_and_retries(linked):
    source_id, _account, household_id = linked

    class Flaky(Google):
        def __init__(self):
            self.first = True
            super().__init__(pages=[{"items": [ALPHA], "nextSyncToken": "TOK1"}])

        def _handle(self, request):
            if "/events" in str(request.url) and self.first:
                self.first = False
                self.requests.append(request)
                return httpx.Response(401, json={"error": {"message": "Invalid Credentials"}})
            return super()._handle(request)

    api = Flaky()
    result = await run_sync(source_id)
    assert result.created == 1
    assert any("oauth2.googleapis.com/token" in str(r.url) for r in api.requests)


async def test_a_truncated_enumeration_refuses_rather_than_pruning(linked):
    """
    The 3am hazard. A response that keeps promising another page must abort the
    round — reconciling against a partial view would delete every event on the
    pages that were never read, unattended, with nobody watching.
    """
    source_id, _account, household_id = linked
    Google(pages=[{"items": [ALPHA, BETA], "nextSyncToken": "TOK1"}])
    await run_sync(source_id)

    Google(pages=[{"items": [ALPHA], "nextPageToken": f"P{i}"} for i in range(60)])
    with pytest.raises(calendar_sync.SyncNotPossible):
        await run_sync(source_id, full=True)
    assert set((await stored(household_id))) == {"a@g", "b@g"}


# ---- the write path ---------------------------------------------------------

async def make_local_event(household_id, source_id, **kw):
    async with dbmod.sessionmaker()() as s:
        event = CalendarEvent(
            household_id=household_id, uid=kw.pop("uid", "local-1"),
            summary=kw.pop("summary", "Dentist"),
            starts_at=kw.pop("starts_at", dt.datetime(2026, 11, 3, 14, tzinfo=UTC)),
            ends_at=kw.pop("ends_at", dt.datetime(2026, 11, 3, 15, tzinfo=UTC)),
            timezone="America/New_York", source_calendar_id=source_id, **kw)
        s.add(event)
        await s.commit()
        await s.refresh(event)
        return event.id


async def test_a_local_create_is_queued_and_pushed(linked):
    source_id, _account, household_id = linked
    event_id = await make_local_event(household_id, source_id)

    async with dbmod.sessionmaker()() as s:
        event = await s.get(CalendarEvent, event_id)
        assert await calendar_writeback.enqueue(s, event, "create") is not None
        await s.commit()

    api = Google()
    async with dbmod.sessionmaker()() as s:
        result = await calendar_writeback.drain(s)
        await s.commit()
    assert result.pushed == 1

    post = next(r for r in api.requests if r.method == "POST")
    assert "/calendars/me%40example.com/events" in str(post.url)

    async with dbmod.sessionmaker()() as s:
        event = await s.get(CalendarEvent, event_id)
        assert event.remote_id == "remote-1"
        assert event.remote_etag == '"v1"'
        # Google assigns its own iCalUID. Keeping ours would make the event come
        # back on the next sync as a second, duplicate row.
        assert event.uid == "remote-1@google.com"


async def test_an_update_sends_if_match(linked):
    source_id, _account, household_id = linked
    event_id = await make_local_event(household_id, source_id,
                                      remote_id="remote-1", remote_etag='"v1"')
    async with dbmod.sessionmaker()() as s:
        await calendar_writeback.enqueue(s, await s.get(CalendarEvent, event_id),
                                         "update")
        await s.commit()

    api = Google(writes={"PATCH": httpx.Response(
        200, json={"id": "remote-1", "etag": '"v2"'})})
    async with dbmod.sessionmaker()() as s:
        assert (await calendar_writeback.drain(s)).pushed == 1
        await s.commit()

    patch = next(r for r in api.requests if r.method == "PATCH")
    assert patch.headers["If-Match"] == '"v1"'
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(CalendarEvent, event_id)).remote_etag == '"v2"'


async def test_a_conflict_leaves_upstream_alone_and_says_so(linked):
    """
    412 means somebody changed it in Google since we last read it. Upstream
    wins: overwriting a real calendar with our stale copy is the worse failure,
    so the local change is dropped and recorded rather than forced through.
    """
    source_id, _account, household_id = linked
    event_id = await make_local_event(household_id, source_id,
                                      remote_id="remote-1", remote_etag='"v1"')
    async with dbmod.sessionmaker()() as s:
        await calendar_writeback.enqueue(s, await s.get(CalendarEvent, event_id),
                                         "update")
        await s.commit()

    Google(writes={"PATCH": httpx.Response(412, json={"error": {"message": "conflict"}})})
    async with dbmod.sessionmaker()() as s:
        result = await calendar_writeback.drain(s)
        await s.commit()
    assert (result.conflicts, result.pushed) == (1, 0)

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(CalendarWriteback))).scalars().one()
        assert row.status == calendar_writeback.CONFLICT
        source = await s.get(SourceCalendar, source_id)
        assert "not saved" in (source.last_error or "")


async def test_a_delete_reaches_the_real_calendar(linked):
    """
    Deliberately explicit: this removes the event from the user's actual Google
    calendar. It is outward-facing and irreversible, so it gets its own test.
    """
    source_id, _account, household_id = linked
    event_id = await make_local_event(household_id, source_id, remote_id="remote-1")
    async with dbmod.sessionmaker()() as s:
        event = await s.get(CalendarEvent, event_id)
        await calendar_writeback.enqueue(s, event, "delete")
        await s.delete(event)
        await s.commit()

    api = Google(writes={"DELETE": httpx.Response(204)})
    async with dbmod.sessionmaker()() as s:
        assert (await calendar_writeback.drain(s)).pushed == 1
        await s.commit()
    assert any(r.method == "DELETE" and "remote-1" in str(r.url)
               for r in api.requests)


async def test_a_delete_that_already_happened_upstream_is_not_an_error(linked):
    source_id, _account, household_id = linked
    event_id = await make_local_event(household_id, source_id, remote_id="remote-1")
    async with dbmod.sessionmaker()() as s:
        event = await s.get(CalendarEvent, event_id)
        await calendar_writeback.enqueue(s, event, "delete")
        await s.delete(event)
        await s.commit()

    Google(writes={"DELETE": httpx.Response(410, json={})})
    async with dbmod.sessionmaker()() as s:
        assert (await calendar_writeback.drain(s)).pushed == 1
        await s.commit()


async def test_a_pending_edit_survives_an_inbound_sync(linked):
    """
    THE ordering hazard. A poll landing between the edit and the push would
    otherwise apply the provider's older copy over the local change — the exact
    revert `two_way` used to produce, arriving on a timer instead.
    """
    source_id, _account, household_id = linked
    Google(pages=[{"items": [ALPHA], "nextSyncToken": "TOK1"}])
    await run_sync(source_id)

    async with dbmod.sessionmaker()() as s:
        event = (await s.execute(select(CalendarEvent).where(
            CalendarEvent.uid == "a@g"))).scalars().one()
        event.summary = "Alpha, moved"
        event.remote_id = "a"
        await calendar_writeback.enqueue(s, event, "update")
        await s.commit()

    Google(pages=[{"items": [ALPHA], "nextSyncToken": "TOK2"}])
    await run_sync(source_id)
    assert (await stored(household_id))["a@g"].summary == "Alpha, moved"


async def test_an_unpushed_local_event_survives_a_full_resync(linked):
    """
    A locally created event that has not reached the provider is, correctly,
    absent from its enumeration. Without the protection it would be pruned by
    the very sync that ran while it sat in the queue.
    """
    source_id, _account, household_id = linked
    event_id = await make_local_event(household_id, source_id, uid="local-1")
    async with dbmod.sessionmaker()() as s:
        await calendar_writeback.enqueue(s, await s.get(CalendarEvent, event_id),
                                         "create")
        await s.commit()

    Google(pages=[{"items": [ALPHA], "nextSyncToken": "TOK1"}])
    await run_sync(source_id, full=True)
    assert set((await stored(household_id))) == {"a@g", "local-1"}


async def test_a_one_way_source_queues_nothing(linked):
    source_id, _account, household_id = linked
    async with dbmod.sessionmaker()() as s:
        source = await s.get(SourceCalendar, source_id)
        source.direction = "one_way"
        await s.commit()

    event_id = await make_local_event(household_id, source_id)
    async with dbmod.sessionmaker()() as s:
        event = await s.get(CalendarEvent, event_id)
        assert await calendar_writeback.enqueue(s, event, "update") is None
        assert (await s.execute(select(CalendarWriteback))).scalars().all() == []


async def test_repeated_edits_collapse_into_one_push(linked):
    source_id, _account, household_id = linked
    event_id = await make_local_event(household_id, source_id,
                                      remote_id="remote-1", remote_etag='"v1"')
    async with dbmod.sessionmaker()() as s:
        event = await s.get(CalendarEvent, event_id)
        for summary in ("one", "two", "three"):
            event.summary = summary
            await calendar_writeback.enqueue(s, event, "update")
        await s.commit()
        assert len((await s.execute(select(CalendarWriteback))).scalars().all()) == 1

    api = Google(writes={"PATCH": httpx.Response(200, json={"id": "remote-1",
                                                            "etag": '"v2"'})})
    async with dbmod.sessionmaker()() as s:
        assert (await calendar_writeback.drain(s)).pushed == 1
        await s.commit()
    # And the one push carries the final state, not the first.
    patch = next(r for r in api.requests if r.method == "PATCH")
    assert b'"three"' in patch.content


async def test_the_outbound_payload_restates_until_as_utc(linked):
    """
    We store `UNTIL` as naive wall clock because our expander runs `ignoretz`.
    RFC 5545 wants UTC for a zoned start, so sending our storage form unchanged
    would clip the series five hours early — on somebody's real calendar.
    """
    source_id, _account, household_id = linked
    event_id = await make_local_event(
        household_id, source_id,
        rrule="RRULE:FREQ=WEEKLY;BYDAY=TU;UNTIL=20261121T185959")
    async with dbmod.sessionmaker()() as s:
        await calendar_writeback.enqueue(s, await s.get(CalendarEvent, event_id),
                                         "create")
        await s.commit()

    api = Google()
    async with dbmod.sessionmaker()() as s:
        await calendar_writeback.drain(s)
        await s.commit()
    post = next(r for r in api.requests if r.method == "POST")
    assert b"UNTIL=20261121T235959Z" in post.content


async def test_a_timed_event_goes_out_with_an_explicit_offset(linked):
    """
    Regression, found against a real calendar (2026-08-10).

    SQLite has no timezone-aware type, so `starts_at` comes back **naive** from
    the database however it was written. A naive `dateTime` sent alongside a
    `timeZone` is read by Google as wall clock *in that zone*, so an event
    stored at 15:00 UTC was created at 15:00 New York — four hours late, with
    nothing reporting an error anywhere.

    The event is read back through a fresh session on purpose: constructing an
    aware datetime in Python and asserting on that is precisely the test that
    passed while the bug was live.
    """
    source_id, _account, household_id = linked
    event_id = await make_local_event(
        household_id, source_id,
        starts_at=dt.datetime(2026, 8, 17, 15, 0, tzinfo=UTC),
        ends_at=dt.datetime(2026, 8, 17, 16, 0, tzinfo=UTC))

    async with dbmod.sessionmaker()() as s:
        event = await s.get(CalendarEvent, event_id)
        assert event.starts_at.tzinfo is None, "fixture no longer reproduces the bug"
        await calendar_writeback.enqueue(s, event, "create")
        await s.commit()

    api = Google()
    async with dbmod.sessionmaker()() as s:
        await calendar_writeback.drain(s)
        await s.commit()

    post = next(r for r in api.requests if r.method == "POST")
    body = json.loads(post.content)
    assert body["start"]["dateTime"] == "2026-08-17T15:00:00+00:00"
    assert body["end"]["dateTime"] == "2026-08-17T16:00:00+00:00"
    # The zone still goes along: Google needs it to expand a recurring series.
    assert body["start"]["timeZone"] == "America/New_York"


async def test_an_all_day_event_goes_out_as_a_date(linked):
    source_id, _account, household_id = linked
    event_id = await make_local_event(
        household_id, source_id, all_day=True,
        starts_at=dt.datetime(2026, 9, 4, tzinfo=UTC))
    async with dbmod.sessionmaker()() as s:
        await calendar_writeback.enqueue(s, await s.get(CalendarEvent, event_id),
                                         "create")
        await s.commit()

    api = Google()
    async with dbmod.sessionmaker()() as s:
        await calendar_writeback.drain(s)
        await s.commit()
    post = next(r for r in api.requests if r.method == "POST")
    assert b'"date": "2026-09-04"' in post.content or b'"date":"2026-09-04"' in post.content


async def test_a_needs_reauth_account_stalls_the_queue_without_losing_it(linked):
    source_id, account_id, household_id = linked
    event_id = await make_local_event(household_id, source_id,
                                      remote_id="remote-1")
    async with dbmod.sessionmaker()() as s:
        await calendar_writeback.enqueue(s, await s.get(CalendarEvent, event_id),
                                         "update")
        account = await s.get(CalendarAccount, account_id)
        account.status = "needs_reauth"
        await s.commit()

    Google()
    async with dbmod.sessionmaker()() as s:
        result = await calendar_writeback.drain(s)
        await s.commit()
    assert (result.pushed, result.failed) == (0, 0)
    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(CalendarWriteback))).scalars().one()
        # Still pending: the change is not lost, it is waiting for a reconnect.
        assert row.status == calendar_writeback.PENDING


async def test_an_event_created_on_the_frame_joins_the_default_source(client,
                                                                      bound,
                                                                      linked):
    """
    `default_for_new_events` has been a column with a UI and no consumer, so an
    event added on the panel lived only here. It is what makes "add it on the
    wall, see it on your phone" work at all.
    """
    source_id, _account, household_id = linked
    async with dbmod.sessionmaker()() as s:
        source = await s.get(SourceCalendar, source_id)
        source.default_for_new_events = True
        await s.commit()

    _name, _token, hdr = bound
    r = await client.post("/hq/categories", headers=hdr, json={"label": "Alex"})
    category_id = int(r.json()["data"]["id"])
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Dentist", "starts_at": "2026-11-03T14:00:00Z",
        "category_ids": [category_id]})
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(CalendarWriteback))).scalars().one()
        assert row.operation == "create"
        event = await s.get(CalendarEvent, row.event_id)
        assert event.source_calendar_id == source_id

    api = Google()
    async with dbmod.sessionmaker()() as s:
        assert (await calendar_writeback.drain(s)).pushed == 1
        await s.commit()
    assert any(r.method == "POST" for r in api.requests)


async def test_an_event_created_with_no_default_source_stays_local(client, bound,
                                                                   linked):
    _name, _token, hdr = bound
    r = await client.post("/hq/categories", headers=hdr, json={"label": "Alex"})
    category_id = int(r.json()["data"]["id"])
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Private", "starts_at": "2026-11-03T14:00:00Z",
        "category_ids": [category_id]})
    assert r.status_code == 200
    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(CalendarWriteback))).scalars().all() == []


# ---- the web verbs ----------------------------------------------------------

async def test_sync_now_reports_counts_and_full_is_a_separate_mode(client, web,
                                                                   linked):
    source_id, _account, household_id = linked
    Google(pages=[{"items": [ALPHA, BETA], "nextSyncToken": "TOK1"}])
    r = await client.post(f"/api/v1/source_calendars/{source_id}/sync", headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["created"] == 2
    assert r.json()["result"]["full"] is False

    Google(pages=[{"items": [ALPHA], "nextSyncToken": "TOK2"}])
    r = await client.post(f"/api/v1/source_calendars/{source_id}/sync",
                          headers=web, params={"full": "true"})
    assert r.json()["result"]["full"] is True
    # Only the full mode repairs drift — the delta above would have deleted zero.
    assert r.json()["result"]["deleted"] == 1


async def test_sync_status_shows_a_failing_calendar(client, web, linked):
    source_id, _account, household_id = linked
    Google(pages=[httpx.Response(500, json={"error": {"message": "boom"}})])
    r = await client.post(f"/api/v1/source_calendars/{source_id}/sync", headers=web)
    assert r.status_code == 502

    r = await client.get("/api/v1/sync_status", headers=web)
    entry = r.json()["sources"][0]
    assert entry["consecutive_failures"] == 1
    assert "boom" in entry["last_error"]
    # A calendar failing for two days should say so, not just look empty.
    assert entry["events"] == 0


async def test_sync_status_reports_a_reauth_rather_than_a_next_run(client, web,
                                                                   linked):
    source_id, account_id, household_id = linked
    async with dbmod.sessionmaker()() as s:
        account = await s.get(CalendarAccount, account_id)
        account.status = "needs_reauth"
        await s.commit()
    r = await client.get("/api/v1/sync_status", headers=web)
    entry = r.json()["sources"][0]
    assert entry["account"]["needs_reauth"] is True
    assert entry["next_run_at"] is None
