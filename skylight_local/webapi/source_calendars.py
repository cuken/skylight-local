"""
External calendar sources on the web API: settings, status and syncing.

`/hq/source_calendars` stays exactly as it is — the frame's contract — and this
is what the browser talks to. The interesting part is the two sync verbs, which
are two verbs on purpose.

**A delta cannot repair drift.** An incremental sync honours only *stated*
deletions, because a page saying "these three changed" is not a claim that the
calendar contains three events. So when a calendar has gone wrong — a half
finished first import, deletions that happened while a cursor was expired —
pressing the everyday Sync button will not fix it, and someone will press it
five more times and conclude the app is broken. `full=true` drops the cursor and
re-enumerates, which is slower, briefly rewrites every event, and is the only
thing that actually repairs anything.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..ingest import FetchError, IcsError
from ..jsonapi import iso
from ..models import (CalendarAccount, CalendarEvent, CalendarWriteback,
                      Category, Household, SourceCalendar)
from ..providers import base as providers
from ..services import calendar_sync, calendar_writeback
from ..webauth import (CAP_MANAGE_HOUSEHOLD, CAP_READ, CAP_WRITE, WebError,
                       WebPrincipal, current_household, requires)

log = logging.getLogger("skylight_local")

router = APIRouter(prefix="/api/v1", tags=["calendar sources"])


# ---- response models (#87) -------------------------------------------------

class LinkedAccountOut(BaseModel):
    """The account a source came from, when it came from one."""
    id: int
    provider: str
    email: Optional[str]
    status: str
    needs_reauth: bool


class SourceCalendarOut(BaseModel):
    id: int
    provider: str
    name: Optional[str]
    account_email: Optional[str]
    remote_id: Optional[str]
    url: Optional[str]
    direction: str
    category_id: Optional[int]
    color: Optional[str]
    enabled: bool
    default_for_new_events: bool
    sync_interval_minutes: Optional[int]
    last_synced_at: Optional[str]
    last_attempt_at: Optional[str]
    last_error: Optional[str]
    consecutive_failures: int
    events: int
    pending_writes: int
    incremental: bool
    #: Null for a plain URL subscription, which has no account behind it.
    account: Optional[LinkedAccountOut]


class SourceCalendarsOut(BaseModel):
    source_calendars: list[SourceCalendarOut]


class ScheduledSourceOut(SourceCalendarOut):
    """A source as `/sync_status` reports it: the source plus its schedule."""
    #: Null when the account needs reauth — retries are halted, so a next run
    #: would be a lie. Declaring it here matters: `/sync_status` adds the field
    #: to `_source_json`'s output, and a model without it deletes it from the
    #: response rather than erroring.
    next_run_at: Optional[str]


class SyncStatusOut(BaseModel):
    scheduler_enabled: bool
    sources: list[ScheduledSourceOut]


class SyncRunOut(BaseModel):
    source_calendar_id: int
    #: `SyncResult.as_meta()` merged with the writeback's, plus `full`. Left as
    #: an open map on purpose: a response model drops keys it does not declare,
    #: and the counters here are assembled by the provider rather than fixed
    #: here, so naming them would quietly truncate a future one (#87).
    result: dict[str, Any]


class SourceDeletedOut(BaseModel):
    deleted: int
    events_removed: int
    unsent_changes_dropped: int



class SourceUpdate(BaseModel):
    category_id: Optional[int] = None
    direction: Optional[str] = None
    color: Optional[str] = Field(default=None, max_length=16)
    enabled: Optional[bool] = None
    sync_interval_minutes: Optional[int] = Field(default=None, ge=5, le=1440)
    default_for_new_events: Optional[bool] = None


async def _owned(source_id: int, principal: WebPrincipal,
                 session: AsyncSession, *,
                 manage: bool = False) -> SourceCalendar:
    """
    The source, scoped to the household.

    `manage=True` additionally requires authority over the *account* behind it.
    Reading a source and its events is open to the household — the calendar on
    the wall is shared, that is the entire point — but changing or deleting one
    reaches into somebody's linked account, so it follows the same ownership
    rule as the account itself.
    """
    from ..services import calendar_accounts as accounts_svc

    row = await session.get(SourceCalendar, source_id)
    if row is None or row.household_id != principal.household_id:
        raise WebError(404, f"No such calendar source: {source_id}.")
    if manage and row.calendar_account_id is not None:
        account = await session.get(CalendarAccount, row.calendar_account_id)
        if account is not None and not accounts_svc.may_manage(principal, account):
            raise WebError(
                403, f"That calendar comes from somebody else's "
                     f"{account.provider} account.",
                code="not_your_account")
    return row


async def _default_tz(principal: WebPrincipal, session: AsyncSession) -> str:
    household = await session.get(Household, principal.household_id)
    return (household.timezone if household else None) or "UTC"


def _label(row: SourceCalendar) -> Optional[str]:
    """
    Something a person can recognise.

    `display_name` is set at link time and refreshed by discovery, so it is
    normally there. The fallbacks matter because the alternative renders a
    64-character opaque id — a Google group calendar's address is a hash, and a
    list of those is unreadable. Anything is better than that, including a
    generic word.
    """
    if row.display_name:
        return row.display_name
    if row.url:
        return row.url
    remote = row.remote_id or ""
    if remote.endswith("@group.calendar.google.com"):
        return "Shared calendar"
    return remote or "Calendar"


def _source_json(row: SourceCalendar, account: Optional[CalendarAccount],
                 events: int, pending: int) -> dict:
    return {
        "id": row.id,
        "provider": row.provider,
        # The calendar's name, not the account's address -- one login
        # exposes many calendars and `email` is the same for all of them.
        "name": _label(row),
        "account_email": row.email,
        "remote_id": row.remote_id,
        "url": row.url,
        "direction": row.direction,
        "category_id": row.category_id,
        "color": row.color,
        "enabled": bool(row.enabled),
        "default_for_new_events": bool(row.default_for_new_events),
        "sync_interval_minutes": row.sync_interval_minutes,
        "last_synced_at": iso(row.last_synced_at),
        "last_attempt_at": iso(row.last_attempt_at),
        "last_error": row.last_error,
        "consecutive_failures": row.consecutive_failures or 0,
        "events": events,
        "pending_writes": pending,
        # Whether "Resync from scratch" is meaningful — it is only a distinct
        # action where there is a cursor to drop.
        "incremental": bool(row.sync_token),
        "account": None if account is None else {
            "id": account.id,
            "provider": account.provider,
            "email": account.email,
            "status": account.status,
            "needs_reauth": account.status == "needs_reauth",
        },
    }


async def _counts(household_id: int, session: AsyncSession) -> tuple[dict, dict]:
    from sqlalchemy import func

    events = dict((await session.execute(
        select(CalendarEvent.source_calendar_id, func.count(CalendarEvent.id))
        .where(CalendarEvent.household_id == household_id)
        .group_by(CalendarEvent.source_calendar_id)
    )).all())
    pending = dict((await session.execute(
        select(CalendarWriteback.source_calendar_id,
               func.count(CalendarWriteback.id))
        .where(CalendarWriteback.household_id == household_id,
               CalendarWriteback.status == calendar_writeback.PENDING)
        .group_by(CalendarWriteback.source_calendar_id)
    )).all())
    return events, pending


# ---- listing and settings ---------------------------------------------------

@router.get("/source_calendars", response_model=SourceCalendarsOut)
async def list_sources(
    principal: WebPrincipal = Depends(requires(CAP_READ)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    rows = (await session.execute(
        select(SourceCalendar)
        .where(SourceCalendar.household_id == principal.household_id)
        .order_by(SourceCalendar.id)
    )).scalars().all()
    accounts = {a.id: a for a in (await session.execute(
        select(CalendarAccount)
        .where(CalendarAccount.household_id == principal.household_id)
    )).scalars().all()}
    events, pending = await _counts(principal.household_id, session)
    return {"source_calendars": [
        _source_json(row, accounts.get(row.calendar_account_id),
                     events.get(row.id, 0), pending.get(row.id, 0))
        for row in rows]}


class SourceCreate(BaseModel):
    """A calendar subscribed by URL. Account-backed ones come from #56's flow."""
    url: str = Field(min_length=1)
    name: Optional[str] = Field(default=None, max_length=160)
    category_id: Optional[int] = None
    color: Optional[str] = Field(default=None, max_length=16)


class BuiltInCreate(BaseModel):
    """
    A calendar with no account, no credentials and nothing to paste (#63).

    Separate from `SourceCreate` because the whole distinguishing feature is the
    absence of a URL — folding it in would mean making `url` optional and then
    validating that exactly one of two shapes was sent, which is a worse way to
    say the same thing.
    """
    kind: str = Field(description="Currently only 'holidays'.")
    name: Optional[str] = Field(default=None, max_length=160)
    category_id: Optional[int] = None
    color: Optional[str] = Field(default=None, max_length=16)


#: What `POST /source_calendars/built_in` will make. A registry rather than an
#: `if kind == "holidays"`, so the second one is a row here and not a branch.
BUILT_INS = {
    "holidays": {"provider": "holidays", "name": "US Holidays"},
}


@router.post("/source_calendars/built_in", status_code=201,
             response_model=SourceCalendarOut)
async def create_built_in(
    body: BuiltInCreate,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Switch on a bundled calendar — today, US holidays (#63).

    It becomes an ordinary `source_calendar`, so it inherits categorisation, the
    profile colour, the scheduler and deletion for free. The only thing that
    differs is where the iCalendar comes from: `ingest.fetcher_for` hands a
    `holidays` source the committed file instead of the network, through the
    `Fetcher` seam that already existed for tests.
    """
    spec = BUILT_INS.get(body.kind)
    if spec is None:
        raise WebError(422, f"Unknown built-in calendar: {body.kind!r}. "
                            f"Known: {', '.join(sorted(BUILT_INS))}.", field="kind")

    existing = (await session.execute(
        select(SourceCalendar).where(
            SourceCalendar.household_id == principal.household_id,
            SourceCalendar.provider == spec["provider"])
    )).scalars().first()
    if existing is not None:
        # Adding it twice would double every holiday on the calendar — the uids
        # are stable but the reconcile key includes the source.
        raise WebError(409, f"{spec['name']} is already switched on.",
                       field="kind")

    row = SourceCalendar(
        household_id=principal.household_id,
        provider=spec["provider"],
        url=None,
        display_name=spec["name"],
        direction="one_way",
        enabled=True,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    events, pending = await _counts(principal.household_id, session)
    return _source_json(row, None, events.get(row.id, 0), pending.get(row.id, 0))


@router.post("/source_calendars", status_code=201, response_model=SourceCalendarOut)
async def create_source(
    body: SourceCreate,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Subscribe to a published iCal URL.

    The zero-integration path, and worth keeping obvious rather than filing
    under "advanced": Google, Apple and Outlook all publish a secret iCal
    address, it needs no app registration and no OAuth, and for a lot of
    households it is simply the right answer. It is read-only and refreshes on
    the provider's schedule — hours, for Google — which is the trade.

    Household-managed rather than owner-scoped, because there is no account
    here: a URL anyone can paste is not somebody's credential. It is still a
    secret worth respecting, which is why it is parent-only.
    """
    from ..ingest import FETCH_SCHEMES

    url = body.url.strip()
    if not url.lower().startswith(FETCH_SCHEMES):
        raise WebError(422, "The address must start with http://, https://, "
                            "webcal:// or webcals://.", field="url")
    if body.category_id is not None:
        category = await session.get(Category, body.category_id)
        if category is None or category.household_id != principal.household_id:
            raise WebError(404, f"No such profile: {body.category_id}.",
                           field="category_id")

    row = SourceCalendar(
        household_id=principal.household_id,
        # `webcal://` is an Apple invention that means "https, but subscribe";
        # `ingest.normalise_url` rewrites it at fetch time. Recording which one
        # was pasted keeps the UI honest about what the person actually added.
        provider="webcal" if url.lower().startswith("webcal") else "ics",
        url=url,
        display_name=(body.name or "").strip() or None,
        category_id=body.category_id,
        color=body.color,
        direction="one_way",       # nothing to write back through
        enabled=True,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    events, pending = await _counts(principal.household_id, session)
    return _source_json(row, None, events.get(row.id, 0), pending.get(row.id, 0))


@router.patch("/source_calendars/{source_id}", response_model=SourceCalendarOut)
async def update_source(
    source_id: int, body: SourceUpdate,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _owned(source_id, principal, session, manage=True)
    changes = body.model_dump(exclude_unset=True)

    if "category_id" in changes:
        if changes["category_id"] is not None:
            category = await session.get(Category, changes["category_id"])
            if category is None or category.household_id != principal.household_id:
                raise WebError(404, f"No such profile: {changes['category_id']}.",
                               field="category_id")
        row.category_id = changes["category_id"]
        # The profile lives on the source, so re-pointing it has to reach the
        # events already imported; otherwise they keep the old colour until a
        # resync that may never come.
        from ..ingest import set_event_category
        for event in (await session.execute(
            select(CalendarEvent).where(CalendarEvent.source_calendar_id == row.id)
        )).scalars().all():
            await set_event_category(event, row.category_id, session)

    if changes.get("direction") is not None:
        row.direction = _check_direction(changes["direction"], row)
    for name in ("color", "enabled", "sync_interval_minutes"):
        if name in changes and changes[name] is not None:
            setattr(row, name, changes[name])

    if changes.get("default_for_new_events") is not None:
        row.default_for_new_events = bool(changes["default_for_new_events"])
        if row.default_for_new_events:
            # At most one per household — this is a set-one/clear-the-rest.
            for other in (await session.execute(
                select(SourceCalendar).where(
                    SourceCalendar.household_id == principal.household_id,
                    SourceCalendar.id != row.id)
            )).scalars().all():
                other.default_for_new_events = False

    await session.commit()
    await session.refresh(row)
    account = (await session.get(CalendarAccount, row.calendar_account_id)
               if row.calendar_account_id else None)
    events, pending = await _counts(principal.household_id, session)
    return _source_json(row, account, events.get(row.id, 0), pending.get(row.id, 0))


def _check_direction(value: str, row: SourceCalendar) -> str:
    """`two_way` only where there is a write path. See calendar_accounts."""
    direction = (value or "one_way").strip().lower()
    if direction not in ("one_way", "two_way"):
        raise WebError(422, "`direction` must be `one_way` or `two_way`.",
                       field="direction")
    if direction == "two_way" and not (
            providers.supports_writeback(row.provider)
            and row.calendar_account_id and row.remote_id):
        raise WebError(
            422, f"`{row.provider}` sources cannot write changes back, so "
                 f"`two_way` would let an edit be made and then silently "
                 f"reverted on the next sync.",
            field="direction")
    return direction


@router.delete("/source_calendars/{source_id}", response_model=SourceDeletedOut)
async def delete_source(
    source_id: int,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Stop importing a calendar, and remove what it imported."""
    from ..ingest import drop_event

    row = await _owned(source_id, principal, session, manage=True)
    events = (await session.execute(
        select(CalendarEvent).where(CalendarEvent.source_calendar_id == row.id)
    )).scalars().all()
    for event in events:
        await drop_event(event, session)

    # Queued write-backs go too. The events they describe are being removed, so
    # there is nothing left to push -- and leaving them would have the drain
    # rediscover a source that no longer exists and record a failure for it,
    # which reads as "syncing is broken" rather than "you removed a calendar".
    dropped = 0
    for queued in (await session.execute(
        select(CalendarWriteback).where(
            CalendarWriteback.source_calendar_id == row.id)
    )).scalars().all():
        if queued.status == calendar_writeback.PENDING:
            dropped += 1
        await session.delete(queued)

    await session.flush()
    await session.delete(row)
    await session.commit()
    return {"deleted": source_id, "events_removed": len(events),
            # Surfaced rather than swallowed: these were local edits that never
            # reached the provider, and they are now gone.
            "unsent_changes_dropped": dropped}


# ---- status and syncing -----------------------------------------------------

@router.get("/sync_status", response_model=SyncStatusOut)
async def sync_status(
    principal: WebPrincipal = Depends(requires(CAP_READ)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Per source: when it last worked, what went wrong, and when it runs next.

    A calendar that has been failing for two days should say so. Without this it
    just looks empty, which is indistinguishable from a calendar with nothing on
    it — and that is the version people do not report.
    """
    from ..scheduler import next_run_at, scheduler_enabled

    rows = (await session.execute(
        select(SourceCalendar)
        .where(SourceCalendar.household_id == principal.household_id)
        .order_by(SourceCalendar.id)
    )).scalars().all()
    accounts = {a.id: a for a in (await session.execute(
        select(CalendarAccount)
        .where(CalendarAccount.household_id == principal.household_id)
    )).scalars().all()}
    events, pending = await _counts(principal.household_id, session)

    out = []
    for row in rows:
        account = accounts.get(row.calendar_account_id)
        entry = _source_json(row, account, events.get(row.id, 0),
                             pending.get(row.id, 0))
        entry["next_run_at"] = iso(next_run_at(row))
        # `needs_reauth` halts retries entirely, so "next run" would be a lie.
        if account is not None and account.status == "needs_reauth":
            entry["next_run_at"] = None
        out.append(entry)

    return {"scheduler_enabled": scheduler_enabled(), "sources": out}


@router.post("/source_calendars/{source_id}/sync", response_model=SyncRunOut)
async def sync_now(
    source_id: int,
    full: bool = Query(default=False,
                       description="Drop the cursor and re-enumerate. Slower, "
                                   "and the only mode that repairs drift."),
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Sync one source right now, bypassing the schedule."""
    from .. import refresh

    row = await _owned(source_id, principal, session, manage=True)
    pushed = await calendar_writeback.drain(session, source_id=row.id)

    try:
        result = await calendar_sync.sync(
            session, row, full=full,
            default_tz=await _default_tz(principal, session))
    except providers.NeedsReauth as exc:
        await session.commit()
        raise WebError(409, str(exc), code="needs_reauth")
    except calendar_sync.SyncNotPossible as exc:
        await session.rollback()
        raise WebError(422, str(exc), code="cannot_sync")
    except IcsError as exc:
        await session.rollback()
        raise WebError(422, f"Could not parse feed: {exc}", code="bad_feed")
    except (FetchError, providers.ProviderError) as exc:
        await session.rollback()
        row = await _owned(source_id, principal, session, manage=True)
        await calendar_sync.record_failure(session, row, exc)
        await session.commit()
        raise WebError(502, f"Could not sync: {exc}", code="provider_error")

    await session.commit()
    # Only wake the frame if something actually moved. Every push is an adb round
    # trip across a zone boundary, and a no-op sync firing one is how a wall
    # panel ends up being poked every few minutes forever.
    if result.created or result.updated or result.deleted:
        await refresh.calendar_changed()

    meta = result.as_meta()
    meta.update(pushed.as_meta())
    meta["full"] = full
    return {"source_calendar_id": row.id, "result": meta}
