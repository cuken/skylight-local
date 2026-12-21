"""
Syncing one source calendar, whatever kind it is.

Two shapes exist and the difference matters more than it looks.

**A URL feed is a document.** An `.ics` file asserts the complete state of the
calendar, so anything missing from it has genuinely been deleted. That is
`ingest.sync_source_calendar`, unchanged.

**An API is a delta.** A page says "these changed", not "these are all of them".
Reading a three-event page as "the calendar now holds three events" deletes a
household's calendar in one poll, unattended, at whatever hour the scheduler
happened to run. So the account path never infers a deletion from absence — only
`status: "cancelled"` counts — and pruning happens exclusively in the explicit
full-enumeration mode, and then only once every page has actually been read.

That last clause is the one worth re-reading. A truncated enumeration that
prunes is indistinguishable from a successful one that found nothing.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from ..ingest import (ParsedEvent, SyncResult, fetch_ics, fetcher_for,
                      is_bundled, sync_source_calendar)
from ..models import CalendarAccount, SourceCalendar
from ..providers import base as providers
from ..providers.google_calendar import apply_page
from . import calendar_accounts, calendar_writeback

log = logging.getLogger("skylight_local")

#: A hard stop on a first enumeration, so a pathological calendar cannot spin
#: forever. Hitting it aborts rather than pruning: see the module docstring.
MAX_PAGES = 40


class SyncNotPossible(RuntimeError):
    """This source cannot be synced as configured — a 422, not a retry."""


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def is_account_backed(source: SourceCalendar) -> bool:
    return bool(source.calendar_account_id and source.remote_id
                and providers.get(source.provider))


async def sync(session: AsyncSession, source: SourceCalendar, *,
               full: bool = False, default_tz: str = "UTC",
               fetcher=None) -> SyncResult:
    """
    Bring one source up to date, by whichever route it has.

    `full=True` forces a complete re-enumeration: the first import, a recovery
    after an expired cursor, and the "Resync from scratch" the UI needs — because
    a delta structurally cannot repair drift, and offering only the cheap button
    means people press it repeatedly and conclude the app is broken.
    """
    if is_account_backed(source):
        return await _sync_account(session, source, full=full, default_tz=default_tz)

    # A URL, or a provider that brings its own source of iCalendar. The
    # bundled holidays are the second kind (#63): no account, no credentials
    # and nothing to paste, which is the entire point of a built-in.
    if source.url or is_bundled(source):
        return await sync_source_calendar(
            source, session, fetcher or fetcher_for(source),
            default_tz=default_tz)

    raise SyncNotPossible(
        f"Source calendar {source.id} has no url and no linked account; "
        f"`{source.provider}` cannot be synced as configured.")


async def _sync_account(session: AsyncSession, source: SourceCalendar, *,
                        full: bool, default_tz: str) -> SyncResult:
    provider = providers.get(source.provider)
    account = await session.get(CalendarAccount, source.calendar_account_id)
    if account is None:
        raise SyncNotPossible(
            f"Source calendar {source.id} points at an account that is gone.")

    # No stored cursor means there is nothing to be incremental about.
    full = full or not source.sync_token

    try:
        page = await _collect(session, source, account, provider,
                              sync_token=None if full else source.sync_token,
                              default_tz=default_tz)
    except providers.SyncTokenExpired:
        # Control flow, not failure. Google expires these routinely; the cursor
        # is dropped and we re-enumerate. It must not touch `last_error` or
        # `consecutive_failures`, and must never look like `needs_reauth` — that
        # is how people end up disconnecting healthy accounts and losing their
        # calendar-to-profile mappings.
        log.info("sync: source %s cursor expired, re-enumerating", source.id)
        source.sync_token = None
        full = True
        page = await _collect(session, source, account, provider,
                              sync_token=None, default_tz=default_tz)

    # Anything with an unsent local change is dropped from the incoming page, so
    # a poll cannot revert an edit that has not been pushed yet.
    blocked = await calendar_writeback.pending_keys(session, source.id)
    if blocked:
        from ..ingest import _epoch
        kept: list[ParsedEvent] = []
        for event in page.events:
            if (event.uid, _epoch(event.recurrence_id)) in blocked:
                log.info("sync: holding %s, a local edit is still queued", event.uid)
                continue
            kept.append(event)
        page.events = kept
        page.deletions = [d for d in page.deletions
                          if (d[0], _epoch(d[1])) not in blocked]

    result = await apply_page(source, page, session, full_sync=full,
                              protect=blocked)
    if page.next_sync_token:
        source.sync_token = page.next_sync_token
    source.last_error = None
    source.consecutive_failures = 0
    return result


async def _collect(session: AsyncSession, source: SourceCalendar,
                   account: CalendarAccount, provider, *,
                   sync_token: Optional[str], default_tz: str):
    """
    Read every page, then hand back one merged page.

    Merging rather than applying page-by-page is what makes the full-enumeration
    prune safe: `apply_page` may only delete rows absent from a *complete*
    picture, and a per-page apply would hand it page one and let it delete
    everything on pages two onward.
    """
    merged = None
    page_token = None
    for index in range(MAX_PAGES):
        page = await calendar_accounts.with_token(
            session, account,
            lambda token, pt=page_token: provider.fetch_page(
                access_token=token, remote_id=source.remote_id,
                sync_token=sync_token, page_token=pt, default_tz=default_tz))
        if merged is None:
            merged = page
        else:
            merged.events.extend(page.events)
            merged.deletions.extend(page.deletions)
            merged.next_sync_token = page.next_sync_token or merged.next_sync_token
        page_token = page.next_page_token
        if not page_token:
            return merged

    # Refusing beats truncating. A partial enumeration that got treated as
    # complete would delete every event on the pages we never read.
    raise SyncNotPossible(
        f"Source calendar {source.id} did not finish enumerating after "
        f"{MAX_PAGES} pages; refusing to reconcile against a partial view.")


async def record_failure(session: AsyncSession, source: SourceCalendar,
                         exc: Exception) -> None:
    source.consecutive_failures = (source.consecutive_failures or 0) + 1
    source.last_error = str(exc)[:500]
    source.last_attempt_at = _now()
    await session.flush()
