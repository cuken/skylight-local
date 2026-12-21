"""
Calendar events on the web API.

Recurrence expansion is **not** reimplemented here. `services/calendar.py` owns
it — occurrence generation, single-instance overrides, EXDATE handling, the
wall-clock/DST rules and the expansion caps — and both surfaces call the same
code, so they cannot drift into disagreeing about what a series contains.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..jsonapi import iso
from ..models import CalendarEvent, EventCategory, Household
from ..services.calendar import aware, category_ids_for, epoch, occurrences
from ..services import calendar as calendar_svc
from ..services import calendar_writeback
from ..webauth import (CAP_WRITE, WebError, WebPrincipal, current_household,
                       requires)

router = APIRouter(prefix="/api/v1", tags=["calendar"])


# ---------------------------------------------------------------------------
# response models (#87)
#
# Four routes, four shapes — modelled as they are rather than unified, because
# unifying changes what the API returns and this change is about typing what it
# already does. The inheritance records the relationship; #109 tracks the fix.
# ---------------------------------------------------------------------------

class CalendarEventOut(BaseModel):
    """
    One occurrence of an event, in the only shape any route returns.

    There used to be four: the listing carried `countdown_enabled` and
    `source_calendar_id`, the single read alone carried `duration_seconds`,
    `PATCH` had neither, and `POST` answered with seven fields. So creating an
    event gave you something you could not render the way the listing does, and
    patching one silently dropped two fields from a client's local copy (#109).

    Unified additively — every route gained fields, none lost any — and built by
    one `event_json`, which is the only thing that stops it happening again.
    """
    #: `<event id>-<epoch seconds>` — the occurrence. `event_id` is the row.
    id: str
    event_id: int
    summary: str
    description: Optional[str]
    location: Optional[str]
    #: Always present: an event without a start does not exist.
    starts_at: str
    ends_at: Optional[str]
    #: Seconds, so a page can render an occurrence's end from its start without
    #: refetching or re-deriving the series. Derived arithmetic, so there is no
    #: cost to sending it everywhere.
    duration_seconds: int
    all_day: bool
    recurring: bool
    #: Raw RFC 5545 text: the UI turns it into "Weekly on Monday until Sat, Nov
    #: 21". Describing it server-side would mean localising in Python for a
    #: browser that already has Intl.
    rrule: Optional[str]
    editable: bool
    countdown_enabled: bool
    source_calendar_id: Optional[int]
    category_ids: list[int]


def event_json(master: CalendarEvent, row: CalendarEvent,
               occ: dt.datetime, start: dt.datetime,
               end: Optional[dt.datetime], category_ids: list[int]) -> dict:
    """
    The one builder. `master` carries the series (id, rrule); `row` carries the
    fields an override may have replaced. For a non-recurring event they are the
    same object.
    """
    return {
        "id": f"{master.id}-{epoch(occ)}",
        "event_id": master.id,
        "summary": row.summary,
        "description": row.description,
        "location": row.location,
        "starts_at": iso(start),
        "ends_at": iso(end),
        "duration_seconds": (int((end - start).total_seconds())
                             if end and end > start else 0),
        "all_day": bool(row.all_day),
        "recurring": bool(master.rrule),
        "rrule": master.rrule,
        "editable": bool(row.editable),
        "countdown_enabled": bool(row.countdown_enabled),
        "source_calendar_id": row.source_calendar_id,
        "category_ids": category_ids,
    }


class DeletedOut(BaseModel):
    deleted: int



DEFAULT_WINDOW_DAYS = 45


def _day(value: Optional[str], field: str) -> Optional[dt.datetime]:
    if value is None:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise WebError(422, f"Could not parse {field}: {value!r}", field=field)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


class EventCreate(BaseModel):
    summary: str = Field(min_length=1, max_length=512)
    starts_at: str
    ends_at: Optional[str] = None
    all_day: bool = False
    location: Optional[str] = None
    description: Optional[str] = None
    rrule: Optional[str] = None
    category_ids: list[int] = Field(default_factory=list)


@router.get("/calendar_events", response_model=list[CalendarEventOut])
async def list_calendar_events(
    after: Optional[str] = Query(default=None),
    before: Optional[str] = Query(default=None),
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    """Occurrences overlapping the window, recurring series expanded."""
    win_start, win_end = _day(after, "after"), _day(before, "before")
    now = dt.datetime.now(dt.timezone.utc)
    if win_start is None and win_end is None:
        win_start = now - dt.timedelta(days=7)
        win_end = now + dt.timedelta(days=DEFAULT_WINDOW_DAYS)
    elif win_start is None:
        win_start = win_end - dt.timedelta(days=DEFAULT_WINDOW_DAYS)
    elif win_end is None:
        win_end = win_start + dt.timedelta(days=DEFAULT_WINDOW_DAYS)
    if win_end < win_start:
        raise WebError(422, "`before` precedes `after`.", field="before")

    household = await session.get(Household, principal.household_id)
    default_tz = household.timezone if household else None

    rows = (await session.execute(
        select(CalendarEvent)
        .where(CalendarEvent.household_id == principal.household_id)
        .order_by(CalendarEvent.starts_at, CalendarEvent.id)
    )).scalars().all()

    masters = {ev.id: ev for ev in rows if ev.master_id is None}
    overrides = [ev for ev in rows if ev.master_id is not None]
    cats = await category_ids_for([ev.id for ev in rows], session)

    def entry(master: CalendarEvent, row: CalendarEvent, occ: dt.datetime,
              start: dt.datetime, end: Optional[dt.datetime]) -> dict:
        return event_json(master, row, occ, start, end,
                          cats.get(row.id, []))

    replaced: set[tuple[int, int]] = set()
    entries: list[tuple[dt.datetime, dict]] = []

    # Overrides are matched on their own times: an edited instance can be
    # dragged out of the window, and the series must still skip the slot it
    # replaced. Same rule as `/hq`.
    for override in overrides:
        master = masters.get(override.master_id)
        if master is None or override.recurrence_id is None:
            continue
        replaced.add((master.id, epoch(override.recurrence_id)))
        start = aware(override.starts_at)
        end = aware(override.ends_at) or start
        if start <= win_end and end >= win_start:
            entries.append((start, entry(master, override,
                                         aware(override.recurrence_id),
                                         start, aware(override.ends_at))))

    for master in masters.values():
        base_start, base_end = aware(master.starts_at), aware(master.ends_at)
        duration = (base_end - base_start) if base_end and base_end > base_start \
            else dt.timedelta(0)
        for occ in occurrences(master, win_start, win_end, default_tz):
            if (master.id, epoch(occ)) in replaced:
                continue
            entries.append((occ, entry(master, master, occ, occ,
                                       (occ + duration) if base_end else None)))

    entries.sort(key=lambda e: (e[0], e[1]["id"]))
    return [e[1] for e in entries]


@router.post("/calendar_events", status_code=201, response_model=CalendarEventOut)
async def create_calendar_event(
    body: EventCreate,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    starts = _day(body.starts_at, "starts_at")
    ends = _day(body.ends_at, "ends_at")
    if ends is not None and ends < starts:
        raise WebError(422, "`ends_at` precedes `starts_at`.", field="ends_at")

    household = await session.get(Household, principal.household_id)
    event = CalendarEvent(
        household_id=principal.household_id,
        uid=f"web-{int(starts.timestamp())}-{abs(hash(body.summary)) % 10**8}",
        summary=body.summary.strip(),
        description=body.description,
        location=body.location,
        starts_at=starts,
        ends_at=ends,
        all_day=body.all_day,
        timezone=household.timezone if household else None,
        rrule=body.rrule,
        status="approved",
    )
    session.add(event)
    await session.flush()

    for category_id in body.category_ids:
        session.add(EventCategory(event_id=event.id, category_id=category_id))
    # Same rule as the panel: a new event joins the nominated two-way source and
    # is queued for it, so "added on my phone" reaches the real calendar.
    await calendar_writeback.adopt_new_event(session, event)
    await session.commit()
    await session.refresh(event)

    start = aware(event.starts_at)
    return event_json(event, event, start, start, aware(event.ends_at),
                      list(body.category_ids))


@router.get("/calendar_events/{event_id}", response_model=CalendarEventOut)
async def get_calendar_event(
    event_id: int,
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    One series by id.

    The detail page is a real route, so it has to survive a reload with nothing
    in memory — it cannot rely on the row being in whatever window the calendar
    last fetched.
    """
    event = await session.get(CalendarEvent, event_id)
    if event is None or event.household_id != principal.household_id:
        raise WebError(404, f"No such event: {event_id}.")
    cats = await category_ids_for([event.id], session)
    base_start, base_end = aware(event.starts_at), aware(event.ends_at)
    return event_json(event, event, base_start, base_start, base_end,
                      cats.get(event.id, []))


class EventUpdate(BaseModel):
    summary: Optional[str] = Field(default=None, min_length=1, max_length=512)
    starts_at: Optional[str] = None
    ends_at: Optional[str] = None
    all_day: Optional[bool] = None
    location: Optional[str] = None
    description: Optional[str] = None
    rrule: Optional[str] = None
    category_ids: Optional[list[int]] = None


#: The `apply_to` vocabulary, shared with `/hq` (#50). `following` splits the
#: series — see `services.calendar.split_series`.
APPLY_TO = ("single", "all", "following")


async def _resolve(session: AsyncSession, household_id: int,
                   event_id: str) -> tuple[CalendarEvent, Optional[dt.datetime]]:
    """
    A bare id is the series; `<id>-<epoch>` is one occurrence of it.

    Same composite the listing emits, so a row the browser rendered can be
    addressed without a second lookup.
    """
    try:
        master, occurrence = await calendar_svc.resolve_event(
            str(event_id), household_id, session)
    except calendar_svc.EventNotFound:
        raise WebError(404, f"No such event: {event_id}.")
    return master, occurrence


def _scope(requested: Optional[str], occurrence: Optional[dt.datetime]) -> str:
    """Default follows the id, exactly as on `/hq`: an instance means `single`."""
    if requested is None:
        return "single" if occurrence else "all"
    value = requested.strip().lower()
    if value not in APPLY_TO:
        raise WebError(422, f"`apply_to` must be one of: {', '.join(APPLY_TO)}.",
                       field="apply_to")
    if value in ("single", "following") and occurrence is None:
        raise WebError(422, f"`apply_to={value}` needs an instance id "
                            f"(`<event id>-<epoch>`).", field="apply_to")
    return value


async def _default_tz(session: AsyncSession, household_id: int) -> Optional[str]:
    household = await session.get(Household, household_id)
    return household.timezone if household else None


@router.patch("/calendar_events/{event_id}", response_model=CalendarEventOut)
async def update_calendar_event(
    event_id: str, body: EventUpdate,
    apply_to: Optional[str] = Query(
        default=None, description="single, all or following."),
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Edit a series, one occurrence of it, or it and everything after.

    The same `apply_to` vocabulary `/hq` uses, over the same service code, so a
    "just this Tuesday" edit made in the browser is the same override row the
    panel would have written. This used to edit the series and nothing else,
    which meant the browser could not express two of the three things a calendar
    UI has to offer (#50).
    """
    master, occurrence = await _resolve(session, principal.household_id, event_id)
    scope = _scope(apply_to, occurrence)

    event = master
    if scope == "single" and master.rrule and occurrence is not None:
        event = await calendar_svc.ensure_override(master, occurrence, session)
    elif scope == "following" and master.rrule and occurrence is not None:
        event = await calendar_svc.split_series(
            session, master, occurrence,
            await _default_tz(session, principal.household_id))

    changes = body.model_dump(exclude_unset=True)
    if changes.get("rrule") is not None and event.master_id is None:
        event.rrule = calendar_svc.rrule_text(changes["rrule"])

    if "starts_at" in changes and changes["starts_at"] is not None:
        event.starts_at = _day(changes["starts_at"], "starts_at")
    if "ends_at" in changes:
        event.ends_at = _day(changes["ends_at"], "ends_at")
    if event.ends_at is not None and aware(event.ends_at) < aware(event.starts_at):
        raise WebError(422, "`ends_at` precedes `starts_at`.", field="ends_at")

    for field in ("summary", "location", "description", "all_day"):
        if field in changes and changes[field] is not None:
            setattr(event, field, changes[field])

    # Replace rather than accumulate: the client sends the full set it wants.
    if changes.get("category_ids") is not None:
        for link in (await session.execute(
            select(EventCategory).where(EventCategory.event_id == event.id)
        )).scalars().all():
            await session.delete(link)
        await session.flush()
        for category_id in changes["category_ids"]:
            session.add(EventCategory(event_id=event.id, category_id=category_id))

    await calendar_writeback.enqueue(session, event, "update")
    await session.commit()
    await session.refresh(event)
    cats = await category_ids_for([event.id], session)
    start = aware(event.starts_at)
    return event_json(event, event, start, start, aware(event.ends_at),
                      cats.get(event.id, []))


@router.delete("/calendar_events/{event_id}", response_model=DeletedOut)
async def delete_calendar_event(
    event_id: str,
    apply_to: Optional[str] = Query(
        default=None, description="single, all or following."),
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Delete a series, one occurrence, or this occurrence and every later one.

    `single` on a recurring event is an EXDATE on the series, per RFC 5545 —
    the row survives with one date fewer, so `deleted` is `0`. `following`
    truncates the rule instead of removing anything that already happened.
    """
    master, occurrence = await _resolve(session, principal.household_id, event_id)
    scope = _scope(apply_to, occurrence)
    default_tz = await _default_tz(session, principal.household_id)

    if scope == "single" and master.rrule and occurrence is not None:
        line = calendar_svc.exdate_line(occurrence, master, default_tz)
        lines = calendar_svc.rrule_lines(master.rrule) or []
        if line not in lines:
            lines.append(line)
        master.rrule = "\n".join(lines)

        override = await calendar_svc.override_at(master, occurrence, session)
        if override is not None:
            await calendar_writeback.enqueue(session, override, "delete")
            await _drop(session, override)
        # Excluding an occurrence edits the series upstream; it deletes nothing.
        await calendar_writeback.enqueue(session, master, "update")
        await session.commit()
        return {"deleted": 0}

    if scope == "following" and master.rrule and occurrence is not None:
        for row in (await session.execute(
            select(CalendarEvent).where(CalendarEvent.master_id == master.id)
        )).scalars().all():
            if row.recurrence_id is not None and \
                    aware(row.recurrence_id) >= occurrence:
                await calendar_writeback.enqueue(session, row, "delete")
                await _drop(session, row)
        if calendar_svc.truncate_before(master, occurrence, default_tz):
            await calendar_writeback.enqueue(session, master, "update")
            await session.commit()
            return {"deleted": 0}
        # Nothing precedes the split, so this is the whole series.

    event = master
    ids = [event.id] + [row.id for row in (await session.execute(
        select(CalendarEvent).where(CalendarEvent.master_id == event.id)
    )).scalars().all()]
    for link in (await session.execute(
        select(EventCategory).where(EventCategory.event_id.in_(ids))
    )).scalars().all():
        await session.delete(link)
    for row in (await session.execute(
        select(CalendarEvent).where(CalendarEvent.id.in_(ids))
    )).scalars().all():
        # Queued before the row goes: the provider's id lives on the event.
        await calendar_writeback.enqueue(session, row, "delete")
        await session.delete(row)
    await session.commit()
    return {"deleted": event.id}


async def _drop(session: AsyncSession, event: CalendarEvent) -> None:
    for link in (await session.execute(
        select(EventCategory).where(EventCategory.event_id == event.id)
    )).scalars().all():
        await session.delete(link)
    await session.delete(event)
    await session.flush()


# ---------------------------------------------------------------------------
# countdowns — a view over events that carry `countdown_enabled`
# ---------------------------------------------------------------------------

class CountdownOut(CalendarEventOut):
    """An upcoming occurrence, plus how far away it is."""
    #: Whole calendar days, computed on *dates* in the viewer's zone — an event
    #: at 00:30 tomorrow is 1 day away, and a countdown spanning a DST change
    #: does not drift into the wrong day.
    days_remaining: int


class CountdownToggle(BaseModel):
    countdown_enabled: bool = True


@router.get("/countdowns", response_model=list[CountdownOut])
async def list_countdowns(
    horizon_days: int = Query(default=365, ge=1, le=3650),
    timezone: Optional[str] = Query(
        default=None, description="Zone for the day arithmetic; defaults to the "
                                  "household's."),
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    """
    The "N days until X" strip, soonest first.

    A projection of the events listing rather than its own store, so an event
    and its countdown can never disagree about when it is. Past occurrences are
    dropped: a countdown that has arrived is not a countdown.
    """
    household = await session.get(Household, principal.household_id)
    default_tz = household.timezone if household else None
    zone = calendar_svc.zone_for(timezone or default_tz)

    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(zone).date()
    win_end = now + dt.timedelta(days=horizon_days)

    rows = (await session.execute(
        select(CalendarEvent)
        .where(CalendarEvent.household_id == principal.household_id)
        .order_by(CalendarEvent.starts_at, CalendarEvent.id)
    )).scalars().all()

    masters = {ev.id: ev for ev in rows if ev.master_id is None}
    cats = await category_ids_for([ev.id for ev in rows], session)
    out: list[tuple[int, str, dict]] = []
    replaced: set[tuple[int, int]] = set()

    for override in (ev for ev in rows if ev.master_id is not None):
        master = masters.get(override.master_id)
        if master is None or override.recurrence_id is None:
            continue
        replaced.add((master.id, epoch(override.recurrence_id)))
        if not override.countdown_enabled:
            continue
        start = aware(override.starts_at)
        days = calendar_svc.days_remaining(
            calendar_svc.countdown_date(start, override, zone), today)
        if 0 <= days and start <= win_end:
            entry = event_json(master, override, aware(override.recurrence_id),
                               start, aware(override.ends_at),
                               cats.get(override.id, []))
            out.append((days, entry["id"], {**entry, "days_remaining": days}))

    for master in masters.values():
        if not master.countdown_enabled:
            continue
        base_start, base_end = aware(master.starts_at), aware(master.ends_at)
        duration = (base_end - base_start) if base_end and base_end > base_start \
            else dt.timedelta(0)
        for occ in occurrences(master, now, win_end, default_tz):
            if (master.id, epoch(occ)) in replaced:
                continue
            days = calendar_svc.days_remaining(
                calendar_svc.countdown_date(occ, master, zone), today)
            if days < 0:
                continue
            entry = event_json(master, master, occ, occ,
                               (occ + duration) if base_end else None,
                               cats.get(master.id, []))
            out.append((days, entry["id"], {**entry, "days_remaining": days}))
            break        # one countdown per series: the next one due

    out.sort(key=lambda row: (row[0], row[1]))
    return [entry for _days, _id, entry in out]


@router.post("/calendar_events/{event_id}/countdown",
             response_model=CalendarEventOut)
async def set_countdown(
    event_id: str, body: CountdownToggle,
    apply_to: Optional[str] = Query(
        default=None, description="single or all."),
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Put an event on the countdown strip, or take it off.

    On an instance id this writes an override, so one occurrence of a series can
    be counted down to without the other fifty-one joining it.
    """
    master, occurrence = await _resolve(session, principal.household_id, event_id)
    scope = _scope(apply_to, occurrence)
    if scope == "following":
        raise WebError(422, "`apply_to=following` does not apply to countdowns; "
                            "use single or all.", field="apply_to")

    target = master
    if scope == "single" and master.rrule and occurrence is not None:
        target = await calendar_svc.ensure_override(master, occurrence, session)

    target.countdown_enabled = body.countdown_enabled
    await session.commit()
    await session.refresh(target)

    cats = await category_ids_for([target.id], session)
    start = aware(target.starts_at)
    return event_json(master, target, start, start, aware(target.ends_at),
                      cats.get(target.id, []))
