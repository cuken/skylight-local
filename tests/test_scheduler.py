"""
The background sync loop: when a source runs, and what a round is allowed to do.

The loop itself is never left running here — `run_once` is driven a round at a
time, which is why the scheduler is switched off in `conftest`. Wall-clock tests
of a poller are slow and flaky, and neither tells you anything the direct call
does not.
"""
from __future__ import annotations

import datetime as dt

import httpx
import pytest
from sqlalchemy import select

from skylight_local import crypto
from skylight_local import db as dbmod
from skylight_local import refresh, scheduler
from skylight_local.config import settings
from skylight_local.models import (CalendarAccount, CalendarEvent,
                                   SourceCalendar)
from skylight_local.providers.google_http import google

UTC = dt.timezone.utc


def event_item(eid, uid, summary="Alpha"):
    return {"id": eid, "iCalUID": uid, "status": "confirmed", "summary": summary,
            "start": {"dateTime": "2026-10-06T09:00:00-04:00",
                      "timeZone": "America/New_York"},
            "end": {"dateTime": "2026-10-06T09:30:00-04:00",
                    "timeZone": "America/New_York"}}


@pytest.fixture(autouse=True)
def configured():
    before = (settings.google_client_id, settings.google_client_secret,
              settings.sync_enabled)
    settings.google_client_id = "client-id"
    settings.google_client_secret = "client-secret"
    settings.sync_enabled = True
    yield
    (settings.google_client_id, settings.google_client_secret,
     settings.sync_enabled) = before
    google.transport = None


async def make_source(household_id, *, remote_id="me@example.com", **kw):
    async with dbmod.sessionmaker()() as s:
        account = CalendarAccount(
            household_id=household_id, provider="google",
            email="me@example.com",
            access_token=crypto.encrypt("at-1"),
            refresh_token=crypto.encrypt("rt-1"),
            token_expires_at=dt.datetime.now(UTC) + dt.timedelta(hours=1),
            status=kw.pop("account_status", "active"))
        s.add(account)
        await s.commit()
        await s.refresh(account)
        source = SourceCalendar(household_id=household_id, provider="google",
                                calendar_account_id=account.id,
                                remote_id=remote_id, enabled=True, **kw)
        s.add(source)
        await s.commit()
        await s.refresh(source)
        return source.id, account.id


def record_refreshes(monkeypatch) -> list:
    """Capture device wake-ups instead of shelling out to adb."""
    fired: list = []

    async def fake_calendar_changed():
        fired.append(1)

    monkeypatch.setattr(refresh, "calendar_changed", fake_calendar_changed)
    return fired


def serve(by_calendar):
    """Answer `events.list` differently per calendar id."""
    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "at-2",
                                             "expires_in": 3600})
        for remote_id, response in by_calendar.items():
            if remote_id.replace("@", "%40") in url:
                return response() if callable(response) else response
        return httpx.Response(200, json={"items": []})
    google.transport = httpx.MockTransport(handle)


# ---- when a source is due ---------------------------------------------------

def test_a_never_synced_source_is_due_immediately():
    source = SourceCalendar(id=1, household_id=1, provider="google", enabled=True)
    assert scheduler.is_due(source) is True


def test_a_just_synced_source_is_not_due():
    source = SourceCalendar(id=1, household_id=1, provider="google", enabled=True,
                            last_attempt_at=dt.datetime.now(UTC))
    assert scheduler.is_due(source) is False


def test_jitter_spreads_sources_across_the_interval():
    """Ten calendars on one tick is a stampede; the offset is per source and
    stable, so a test can say exactly when each is due."""
    delays = {scheduler.delay_minutes(
        SourceCalendar(id=i, household_id=1, provider="google", enabled=True))
        for i in range(1, 11)}
    assert len(delays) > 1
    base = settings.sync_interval_minutes
    assert all(base <= d <= base * 1.2 for d in delays)


def test_failures_back_off_and_cap():
    def delay(failures):
        return scheduler.delay_minutes(SourceCalendar(
            id=1, household_id=1, provider="google", enabled=True,
            consecutive_failures=failures))

    assert delay(1) > delay(0)
    assert delay(3) > delay(1)
    # Capped, or a feed broken since Tuesday is retried on a schedule measured
    # in weeks.
    assert delay(50) <= settings.sync_backoff_cap_minutes * 1.2


def test_a_disabled_source_never_runs():
    source = SourceCalendar(id=1, household_id=1, provider="google", enabled=False)
    assert scheduler.next_run_at(source) is None


def test_the_scheduler_is_off_under_the_test_flag():
    settings.sync_enabled = False
    source = SourceCalendar(id=1, household_id=1, provider="google", enabled=True)
    assert scheduler.scheduler_enabled() is False
    assert scheduler.next_run_at(source) is None
    assert scheduler.start() is None


# ---- a round ----------------------------------------------------------------

async def test_a_round_syncs_a_due_source(app, household):
    source_id, _ = await make_source(household.id)
    serve({"me@example.com": httpx.Response(200, json={
        "items": [event_item("a", "a@g")], "nextSyncToken": "TOK1"})})

    outcome = await scheduler.run_once()
    assert (outcome.synced, outcome.failed) == (1, 0)
    async with dbmod.sessionmaker()() as s:
        assert len((await s.execute(select(CalendarEvent))).scalars().all()) == 1
        assert (await s.get(SourceCalendar, source_id)).sync_token == "TOK1"


async def test_one_failing_source_does_not_block_the_others(app, household):
    """
    Each source runs in its own session, so a rollback is local to it. Sharing
    one would let a single bad feed abort the round and leave the rest unsynced.
    """
    broken, _ = await make_source(household.id, remote_id="broken@example.com")
    working, _ = await make_source(household.id, remote_id="works@example.com")
    serve({
        "broken@example.com": httpx.Response(500, json={"error": {"message": "boom"}}),
        "works@example.com": httpx.Response(200, json={
            "items": [event_item("a", "a@g")], "nextSyncToken": "TOK1"}),
    })

    outcome = await scheduler.run_once()
    assert (outcome.synced, outcome.failed) == (1, 1)
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(SourceCalendar, working)).sync_token == "TOK1"
        bad = await s.get(SourceCalendar, broken)
        assert bad.consecutive_failures == 1
        assert "boom" in bad.last_error


async def test_a_needs_reauth_account_is_skipped_entirely(app, household):
    """No requests at all. Presenting a dead credential on a loop is how an
    account gets locked, and no number of retries will restore withdrawn consent."""
    await make_source(household.id, account_status="needs_reauth")
    asked = []

    def handle(request):
        asked.append(request)
        return httpx.Response(200, json={"items": []})

    google.transport = httpx.MockTransport(handle)
    outcome = await scheduler.run_once()
    assert outcome.synced == 1 and asked == []


async def test_a_round_that_changed_nothing_wakes_no_device(app, household,
                                                            monkeypatch):
    """
    Every refresh is an adb round trip to a Pi across a zone boundary. Firing
    one on every poll would poke the panel every few minutes forever.
    """
    await make_source(household.id)
    serve({"me@example.com": httpx.Response(200, json={"items": [],
                                                       "nextSyncToken": "TOK1"})})
    fired = record_refreshes(monkeypatch)
    outcome = await scheduler.run_once()
    assert outcome.changes == 0
    assert fired == []


async def test_a_round_that_changed_something_wakes_the_device_once(app, household,
                                                                    monkeypatch):
    await make_source(household.id, remote_id="one@example.com")
    await make_source(household.id, remote_id="two@example.com")
    serve({
        "one@example.com": httpx.Response(200, json={
            "items": [event_item("a", "a@g")], "nextSyncToken": "T1"}),
        "two@example.com": httpx.Response(200, json={
            "items": [event_item("b", "b@g", "Beta")], "nextSyncToken": "T2"}),
    })
    fired = record_refreshes(monkeypatch)
    outcome = await scheduler.run_once()
    assert outcome.changes == 2
    # One delivery for the whole round, not one per source.
    assert len(fired) == 1


async def test_a_source_that_is_not_due_is_skipped(app, household):
    source_id, _ = await make_source(household.id)
    async with dbmod.sessionmaker()() as s:
        source = await s.get(SourceCalendar, source_id)
        source.last_attempt_at = dt.datetime.now(UTC)
        await s.commit()

    asked = []
    google.transport = httpx.MockTransport(
        lambda request: asked.append(request) or httpx.Response(200, json={"items": []}))
    outcome = await scheduler.run_once()
    assert (outcome.synced, outcome.skipped) == (0, 1)
    assert asked == []

    # …and `force` overrides the schedule, which is what the manual button does.
    serve({"me@example.com": httpx.Response(200, json={"items": [],
                                                       "nextSyncToken": "TOK1"})})
    outcome = await scheduler.run_once(force=True)
    assert outcome.synced == 1


async def test_a_url_feed_still_syncs_through_the_same_round(app, household):
    """The scheduler does not know one kind of source from another — that is
    the point of dispatching in the sync service."""
    async with dbmod.sessionmaker()() as s:
        source = SourceCalendar(household_id=household.id, provider="ics",
                                url="https://example.invalid/f.ics", enabled=True)
        s.add(source)
        await s.commit()
        await s.refresh(source)
        source_id = source.id

    outcome = await scheduler.run_once()
    # No fetcher is injectable from here, so it fails — the assertion that
    # matters is that it was attempted and recorded rather than skipped.
    assert outcome.synced + outcome.failed == 1
    async with dbmod.sessionmaker()() as s:
        row = await s.get(SourceCalendar, source_id)
        assert row.last_attempt_at is not None or row.consecutive_failures >= 1
