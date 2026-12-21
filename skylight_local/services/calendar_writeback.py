"""
Pushing local calendar edits back to the provider — the `two_way` resolution.

Until now `direction: "two_way"` set `editable=True` on imported rows and did
nothing else, so someone could edit an imported event and watch the next sync
quietly revert it. This is the other half.

**Why an outbox and not an inline call.** Both alternatives are worse. Pushing
inside the request makes editing an event on a wall panel block on Google being
reachable, and *fail the edit* when it isn't — on a device with no way to say
what went wrong. Pushing on a fire-and-forget task loses the change whenever the
internet is down, which is exactly when nobody is watching. A row in a table
survives a restart, retries on its own schedule, and can be looked at.

**A pending row also blocks the inbound path** (`pending_keys`). Without that, a
poll landing between the edit and the push overwrites the edit with the server's
older copy — the same bug, arriving faster.

**Payloads are rebuilt at drain time, not captured at enqueue.** Three quick
edits then collapse into one push carrying the final state, instead of three
pushes replaying a history nobody wants. A delete is the exception: its row is
gone by then, so the provider's id and etag are captured when it is queued.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import (CalendarAccount, CalendarEvent, CalendarWriteback,
                      SourceCalendar)
from ..providers import base as providers
from . import calendar_accounts

log = logging.getLogger("skylight_local")

PENDING = "pending"
DONE = "done"
CONFLICT = "conflict"
FAILED = "failed"

#: Give up after this many provider errors on one change. High enough to ride
#: out an outage, low enough that a genuinely malformed event stops rather than
#: being retried until the heat death of the household.
MAX_ATTEMPTS = 8


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


@dataclass
class DrainResult:
    pushed: int = 0
    conflicts: int = 0
    failed: int = 0

    def as_meta(self) -> dict:
        return {"pushed": self.pushed, "conflicts": self.conflicts,
                "failed": self.failed}


# ---- enqueue ----------------------------------------------------------------

async def writes_back(session: AsyncSession,
                      event: CalendarEvent) -> Optional[SourceCalendar]:
    """
    The source this event should be pushed to, or None.

    Three things must all hold: the event belongs to a source, that source is
    `two_way`, and its provider actually implements write-back. The third is
    what keeps `two_way` honest — it is only settable on such a source, and
    checking again here means a row that predates that rule cannot cause a push
    into a provider that has no write path.
    """
    if event.source_calendar_id is None:
        return None
    source = await session.get(SourceCalendar, event.source_calendar_id)
    if source is None or (source.direction or "one_way") != "two_way":
        return None
    if not providers.supports_writeback(source.provider):
        return None
    if source.calendar_account_id is None or not source.remote_id:
        return None
    return source


async def enqueue(session: AsyncSession, event: CalendarEvent,
                  operation: str) -> Optional[CalendarWriteback]:
    """
    Queue a local change for the provider. A no-op unless the source wants it.

    Call *before* deleting the row for a delete: the provider's id lives on the
    event, and once the row is gone there is nothing left to read it from.
    """
    source = await writes_back(session, event)
    if source is None:
        return None

    if operation == "delete" and not event.remote_id:
        # Never reached the provider, so there is nothing there to remove.
        return None

    if operation in ("create", "update"):
        # Collapse: an unsent change for this event is simply superseded, since
        # the payload is rebuilt from the live row at drain time anyway. A queued
        # `create` stays a create — turning it into an update would try to patch
        # an event that does not exist yet.
        existing = (await session.execute(
            select(CalendarWriteback).where(
                CalendarWriteback.event_id == event.id,
                CalendarWriteback.status == PENDING)
        )).scalars().first()
        if existing is not None:
            existing.remote_id = event.remote_id or existing.remote_id
            existing.remote_etag = event.remote_etag or existing.remote_etag
            await session.flush()
            return existing

    row = CalendarWriteback(
        household_id=event.household_id,
        source_calendar_id=source.id,
        event_id=event.id,
        operation=operation,
        remote_id=event.remote_id,
        remote_etag=event.remote_etag,
        payload=json.dumps({"summary": event.summary}) if operation == "delete" else None,
        status=PENDING,
    )
    session.add(row)
    await session.flush()
    return row


async def default_source(session: AsyncSession,
                         household_id: int) -> Optional[SourceCalendar]:
    """
    The source a locally created event should belong to, if one is nominated.

    `default_for_new_events` has been a column with a UI and no consumer: an
    event created on the frame lived only here. It is what makes "add it on the
    wall panel, see it on your phone" work at all, so a create now lands on that
    source when it is one we can write to.
    """
    row = (await session.execute(
        select(SourceCalendar).where(
            SourceCalendar.household_id == household_id,
            SourceCalendar.default_for_new_events.is_(True))
    )).scalars().first()
    if row is None or (row.direction or "one_way") != "two_way":
        return None
    if not providers.supports_writeback(row.provider):
        return None
    if row.calendar_account_id is None or not row.remote_id:
        return None
    return row


async def adopt_new_event(session: AsyncSession,
                          event: CalendarEvent) -> Optional[CalendarWriteback]:
    """Attach a newly created local event to the default source and queue it."""
    if event.source_calendar_id is not None:
        return await enqueue(session, event, "create")
    source = await default_source(session, event.household_id)
    if source is None:
        return None
    event.source_calendar_id = source.id
    await session.flush()
    return await enqueue(session, event, "create")


async def pending_event_ids(session: AsyncSession, source_id: int) -> set[int]:
    rows = (await session.execute(
        select(CalendarWriteback.event_id).where(
            CalendarWriteback.source_calendar_id == source_id,
            CalendarWriteback.status == PENDING)
    )).scalars().all()
    return {r for r in rows if r is not None}


async def pending_keys(session: AsyncSession, source_id: int
                       ) -> set[tuple[str, Optional[int]]]:
    """
    `(uid, recurrence_id_epoch)` for every event with an unsent local change.

    The sync path drops these from an incoming page so that a poll cannot
    overwrite an edit that has not been pushed yet.
    """
    from ..ingest import _epoch

    ids = await pending_event_ids(session, source_id)
    if not ids:
        return set()
    rows = (await session.execute(
        select(CalendarEvent).where(CalendarEvent.id.in_(ids))
    )).scalars().all()
    return {(row.uid, _epoch(row.recurrence_id)) for row in rows}


# ---- drain ------------------------------------------------------------------

async def drain(session: AsyncSession, *, source_id: Optional[int] = None,
                limit: int = 100) -> DrainResult:
    """
    Push queued changes, oldest first. Never raises for a single bad row.

    A `NeedsReauth` stops the whole drain for that account rather than marching
    through the queue producing one dead-credential request per row.
    """
    result = DrainResult()
    query = (select(CalendarWriteback)
             .where(CalendarWriteback.status == PENDING)
             .order_by(CalendarWriteback.id)
             .limit(limit))
    if source_id is not None:
        query = query.where(CalendarWriteback.source_calendar_id == source_id)
    rows = (await session.execute(query)).scalars().all()

    stalled_accounts: set[int] = set()
    for row in rows:
        source = await session.get(SourceCalendar, row.source_calendar_id)
        if source is None or source.calendar_account_id is None:
            row.status = FAILED
            row.last_error = "The source calendar it belonged to is gone."
            result.failed += 1
            continue
        if source.calendar_account_id in stalled_accounts:
            continue

        provider = providers.get(source.provider)
        account = await session.get(CalendarAccount, source.calendar_account_id)
        if provider is None or account is None:
            row.status = FAILED
            row.last_error = "No provider or account for this source."
            result.failed += 1
            continue

        try:
            await _push(session, row, source, account, provider, result)
        except providers.NeedsReauth as exc:
            # Left pending on purpose: the change is not lost, it is waiting for
            # the account to be reconnected.
            stalled_accounts.add(source.calendar_account_id)
            row.last_error = str(exc)[:500]
            log.warning("writeback: %s stalled, account needs reauth", row.id)
        except providers.WriteConflict as exc:
            # Upstream wins. The local change is dropped and the next sync brings
            # back whatever is actually on the calendar. Overwriting somebody's
            # real calendar with our stale copy is the worse failure.
            row.status = CONFLICT
            row.last_error = str(exc)[:500]
            row.completed_at = _now()
            source.last_error = f"An edit was not saved to {source.provider}: {exc}"
            result.conflicts += 1
        except providers.ProviderError as exc:
            row.attempts += 1
            row.last_error = str(exc)[:500]
            if row.attempts >= MAX_ATTEMPTS:
                row.status = FAILED
                row.completed_at = _now()
                source.last_error = f"Gave up sending an edit to {source.provider}: {exc}"
                result.failed += 1
            log.warning("writeback: %s attempt %s failed: %s",
                        row.id, row.attempts, exc)
        await session.flush()

    return result


async def _push(session: AsyncSession, row: CalendarWriteback,
                source: SourceCalendar, account, provider,
                result: DrainResult) -> None:
    if row.operation == "delete":
        remote_id = row.remote_id
        if not remote_id:
            row.status = DONE
            row.completed_at = _now()
            return
        await calendar_accounts.with_token(
            session, account,
            lambda token: provider.delete_event(
                access_token=token, remote_id=source.remote_id,
                event_remote_id=remote_id, etag=row.remote_etag))
        row.status = DONE
        row.completed_at = _now()
        result.pushed += 1
        return

    event = await session.get(CalendarEvent, row.event_id) if row.event_id else None
    if event is None:
        # Created and deleted before the queue was drained. The delete row that
        # follows carries no remote id, so there is nothing left to do here.
        row.status = DONE
        row.completed_at = _now()
        return

    payload = provider.event_payload(event)
    if row.operation == "create" or not event.remote_id:
        ref = await calendar_accounts.with_token(
            session, account,
            lambda token: provider.create_event(
                access_token=token, remote_id=source.remote_id, payload=payload))
    else:
        remote_id, etag = event.remote_id, event.remote_etag
        ref = await calendar_accounts.with_token(
            session, account,
            lambda token: provider.update_event(
                access_token=token, remote_id=source.remote_id,
                event_remote_id=remote_id, payload=payload, etag=etag))

    event.remote_id = ref.remote_id
    event.remote_etag = ref.remote_etag
    if ref.ical_uid and ref.ical_uid != event.uid:
        # Adopt the provider's uid, or the event we just pushed comes back on the
        # next sync as a second one: our invented uid would match nothing, and
        # `upsert_events` keys on exactly that.
        event.uid = ref.ical_uid[:255]
    row.remote_id = ref.remote_id
    row.remote_etag = ref.remote_etag
    row.status = DONE
    row.completed_at = _now()
    result.pushed += 1
