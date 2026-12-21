"""
Calendar events, with RFC 5545 recurrence.

The wire format follows the `GET /hq/calendar_events` capture. Two things there
drive most of the design:

* An instance id looks like `11309245702-1785729600` — the *series* row id, a
  dash, and the epoch-seconds of that occurrence's start. The client uses that
  id for the subsequent PATCH/DELETE, so it has to survive a round trip.
* `rrule` is an **array** of iCalendar lines, not a single string. That maps
  cleanly onto a stored recurrence *set*: an `RRULE:` line plus any `EXDATE:`
  lines, which is exactly what `dateutil.rrule.rrulestr(..., forceset=True)`
  parses. Deleting one occurrence of a series is therefore an appended EXDATE,
  and editing one is an override row (`master_id` + `recurrence_id`) that the
  expansion substitutes in.

Expansion runs on local wall-clock time in the event's timezone and the results
are converted back to UTC, so a 09:00 weekly event stays at 09:00 across a DST
boundary. **All-day events are the exception and expand in UTC** — see
`expansion_zone`, which carries the evidence for why.

**Shared surface.** Anything that is a *view* over events — countdowns today,
plausibly a schedule or agenda view later — needs this module's expansion and
serialisation rather than a second copy that drifts. The names below are
public on purpose and other routers may import them; everything else here is
private and free to change:

    aware  zone_for  expansion_zone  epoch  occurrences  resolve_event  ensure_override
    category_ids_for  included_categories  parse_body  apply_to
    instance_resource  single_document  DEFAULT_WINDOW_DAYS
"""
from __future__ import annotations

import datetime as dt
import secrets
from typing import Iterator, Optional
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import current_frame
from ..db import get_session
from ..http_cache import conditional
from ..jsonapi import document
from ..models import CalendarEvent, Category, EventCategory, Frame, Household
from ..serializers import calendar_event_resource, category_resource
from ..reqbody import parse_body as _shared_parse_body
from ..services import calendar as svc
from ..services import calendar_writeback
from ..services import geocoding

router = APIRouter(prefix="/hq")

#: Hard stops on expansion so a malformed `FREQ=SECONDLY` can't hang a request.
MAX_INSTANCES = 750
MAX_SCAN = 20_000
#: Window used when the client sends only one bound, or neither.
DEFAULT_WINDOW_DAYS = 400
DEFAULT_PAST_DAYS = 30


# ---- small helpers ----------------------------------------------------------

















# ---- recurrence -------------------------------------------------------------






# ---- adapters over services/calendar.py -------------------------------------
#
# The domain moved under #72: expansion, overrides, EXDATE and the wall-clock
# rules are the subtlest code here and were being imported across a package
# boundary by `webapi/calendar.py` and `routers/countdowns.py`. What is left is
# HTTP — body parsing, the JSON:API envelope, and translating the service's
# plain-Python errors into the exact envelope the device already parses.
#
# The route bodies below are unchanged. That is the point: the `/hq` tests are
# the safety net for this extraction and had to stay green *and unmodified*.

aware = svc.aware
zone_for = svc.zone_for
expansion_zone = svc.expansion_zone
epoch = svc.epoch
occurrences = svc.occurrences
category_ids_for = svc.category_ids_for
_new_uid = svc.new_uid
_rrule_lines = svc.rrule_lines
_exdate_line = svc.exdate_line
_override_at = svc.override_at
ensure_override = svc.ensure_override


def _bad_request(exc: svc.CalendarError) -> HTTPException:
    return HTTPException(422, detail={"errors": [str(exc)]})


def _not_found() -> HTTPException:
    return HTTPException(404, detail={"errors": ["Event not found."]})


def _parse_ts(value: Optional[str], field: str) -> Optional[dt.datetime]:
    try:
        return svc.parse_ts(value, field)
    except svc.CalendarError as exc:
        raise _bad_request(exc)


def _rrule_text(value) -> Optional[str]:
    try:
        return svc.rrule_text(value)
    except svc.CalendarError as exc:
        raise _bad_request(exc)


def _requested_category_ids(body: dict) -> Optional[list[int]]:
    try:
        return svc.requested_category_ids(body)
    except svc.CalendarError as exc:
        raise _bad_request(exc)


def _require_category(ids: Optional[list[int]]) -> list[int]:
    try:
        return svc.require_category(ids)
    except svc.CalendarError as exc:
        raise _bad_request(exc)


def _apply_attributes(ev: CalendarEvent, body: dict) -> None:
    try:
        svc.apply_attributes(ev, body)
    except svc.CalendarError as exc:
        raise _bad_request(exc)


async def _owned(event_id: int, frame: Frame, session: AsyncSession) -> CalendarEvent:
    try:
        return await svc.owned(event_id, frame.household_id, session)
    except svc.EventNotFound:
        raise _not_found()


async def resolve_event(event_id: str, frame: Frame, session: AsyncSession):
    try:
        return await svc.resolve_event(event_id, frame.household_id, session)
    except svc.EventNotFound:
        raise _not_found()


async def _set_categories(event: CalendarEvent, ids: list[int], frame: Frame,
                          session: AsyncSession) -> None:
    try:
        await svc.set_categories(event, ids, frame.household_id, session)
    except svc.CategoryNotFound as exc:
        raise HTTPException(404, detail={
            "errors": [f"Category {exc.args[0]} not found."]})


# ---- ownership / id resolution ----------------------------------------------









# ---- category links ---------------------------------------------------------









# ---- request-body normalisation ---------------------------------------------

async def parse_body(request: Request) -> dict:
    raw = await _shared_parse_body(request)
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("data"), dict):        # JSON:API envelope
        raw = raw["data"]
    merged = dict(raw)
    if isinstance(raw.get("attributes"), dict):  # the client's own resource shape
        merged.update(raw["attributes"])
    return merged


#: Writable attributes, from `CalendarEvent.Attributes` in api-schemas.json
#: (the client's Add/Edit request serialiser) intersected with what we store.
_SETTABLE = svc.SETTABLE




# ---- serialisation ----------------------------------------------------------

def instance_resource(master: CalendarEvent, row: CalendarEvent,
                      occurrence: Optional[dt.datetime], starts_at: dt.datetime,
                      ends_at: Optional[dt.datetime],
                      cats: dict[int, list[int]],
                      zone: Optional[dt.tzinfo] = None) -> dict:
    recurring = bool(master.rrule)
    return calendar_event_resource(
        row,
        instance_id=(f"{master.id}-{epoch(occurrence)}" if recurring and occurrence
                     else str(master.id)),
        starts_at=starts_at,
        ends_at=ends_at,
        category_ids=cats[row.id] if row.id in cats else cats.get(master.id, []),
        rrule_lines=_rrule_lines(master.rrule),
        recurring=recurring,
        master_event_id=row.master_id,
        zone=zone,
    )


async def single_document(master: CalendarEvent, row: CalendarEvent,
                          occurrence: Optional[dt.datetime], frame: Frame,
                          session: AsyncSession) -> dict:
    cats = await category_ids_for([row.id, master.id], session)
    data = instance_resource(master, row, occurrence,
                             aware(row.starts_at), aware(row.ends_at), cats)
    included = await included_categories(
        {cid for ids in cats.values() for cid in ids}, frame, session)
    return document(data, included=included)


async def included_categories(ids: set[int], frame: Frame,
                              session: AsyncSession) -> list[dict]:
    if not ids:
        return []
    rows = (await session.execute(
        select(Category)
        .where(Category.household_id == frame.household_id, Category.id.in_(ids))
        .order_by(Category.position, Category.id)
    )).scalars().all()
    return [category_resource(c) for c in rows]


# ---- endpoints --------------------------------------------------------------

@router.get("/calendar_events")
async def list_calendar_events(
    request: Request,
    response: Response,
    after: Optional[str] = Query(default=None),
    before: Optional[str] = Query(default=None),
    include: Optional[str] = Query(default=None),
    frame: Frame = Depends(current_frame),
    session: AsyncSession = Depends(get_session),
):
    """
    Every occurrence overlapping the `after`/`before` window, recurring series
    expanded. Conditional: an unchanged result answers `304`.
    """
    return await events_in_window(request, response, after=after, before=before,
                                  include=include, frame=frame, session=session)


async def events_in_window(
    request: Request,
    response: Response,
    *,
    after: Optional[str] = None,
    before: Optional[str] = None,
    include: Optional[str] = None,
    frame: Frame,
    session: AsyncSession,
    zone: Optional[dt.tzinfo] = None,
):
    """
    The body of `GET /calendar_events`, callable with a `zone`.

    Split out because `zone` is a `tzinfo` and FastAPI reads every parameter of
    a route handler as part of the request. The phone's router passes one; the
    frame's route does not, and its payload is byte-for-byte what it was.
    """
    win_start = _parse_ts(after, "after")
    win_end = _parse_ts(before, "before")
    now = dt.datetime.now(dt.timezone.utc)
    if win_start is None and win_end is None:
        win_start = now - dt.timedelta(days=DEFAULT_PAST_DAYS)
        win_end = now + dt.timedelta(days=DEFAULT_WINDOW_DAYS)
    elif win_start is None:
        win_start = win_end - dt.timedelta(days=DEFAULT_WINDOW_DAYS)
    elif win_end is None:
        win_end = win_start + dt.timedelta(days=DEFAULT_WINDOW_DAYS)
    if win_end < win_start:
        raise HTTPException(422, detail={"errors": ["`before` precedes `after`."]})

    household = await session.get(Household, frame.household_id)
    default_tz = frame.timezone or (household.timezone if household else None)

    rows = (await session.execute(
        select(CalendarEvent)
        .where(CalendarEvent.household_id == frame.household_id)
        .order_by(CalendarEvent.starts_at, CalendarEvent.id)
    )).scalars().all()

    masters = {ev.id: ev for ev in rows if ev.master_id is None}
    overrides = [ev for ev in rows if ev.master_id is not None]
    cats = await category_ids_for([ev.id for ev in rows], session)

    # An edited instance can be dragged clean out of the window, so overrides
    # are matched on their own times; the series then skips the slot they
    # replaced whether or not the replacement landed inside the window.
    replaced: set[tuple[int, int]] = set()
    entries: list[tuple[dt.datetime, dict]] = []

    for ov in overrides:
        master = masters.get(ov.master_id)
        if master is None or ov.recurrence_id is None:
            continue
        replaced.add((master.id, epoch(ov.recurrence_id)))
        start = aware(ov.starts_at)
        end = aware(ov.ends_at) or start
        if start <= win_end and end >= win_start:
            entries.append((start, instance_resource(
                master, ov, aware(ov.recurrence_id), start, aware(ov.ends_at),
                cats, zone)))

    for master in masters.values():
        base_start = aware(master.starts_at)
        base_end = aware(master.ends_at)
        duration = (base_end - base_start) if base_end and base_end > base_start \
            else dt.timedelta(0)
        for occ in occurrences(master, win_start, win_end, default_tz):
            if (master.id, epoch(occ)) in replaced:
                continue
            entries.append((occ, instance_resource(
                master, master, occ, occ, (occ + duration) if base_end else None,
                cats, zone)))

    entries.sort(key=lambda e: (e[0], e[1]["id"]))
    data = [e[1] for e in entries]

    # `include` is accepted (the capture lists it as a query param) but we
    # always side-load categories: the capture's `included` carries them, and
    # we have no record of which token names the client actually sends, so
    # filtering on a guess risks starving it of resources it needs.
    used = {cid for item in data
            for cid in (c["id"] for c in item["relationships"]["categories"]["data"])}
    included = await included_categories({int(c) for c in used}, frame, session)

    return conditional(document(data, included=included), request)


@router.post("/calendar_events")
async def create_calendar_event(request: Request,
                                frame: Frame = Depends(current_frame),
                                session: AsyncSession = Depends(get_session)):
    body = await parse_body(request)
    if not str(body.get("summary") or "").strip():
        raise HTTPException(422, detail={"errors": ["Summary is required."]})
    if not body.get("starts_at"):
        raise HTTPException(422, detail={"errors": ["`starts_at` is required."]})

    household = await session.get(Household, frame.household_id)
    ev = CalendarEvent(
        household_id=frame.household_id,
        uid=body.get("uid") or _new_uid(),
        summary=str(body["summary"]).strip(),
        starts_at=_parse_ts(body["starts_at"], "starts_at"),
        # The capture's `status` is "approved", not the model default.
        status=body.get("status") or "approved",
        timezone=body.get("timezone") or frame.timezone
        or (household.timezone if household else None),
        rrule=_rrule_text(body.get("rrule")),
    )
    # Validate the profiles before the row exists, so a rejected create leaves
    # nothing behind.
    ids = _require_category(_requested_category_ids(body))

    _apply_attributes(ev, body)
    session.add(ev)
    await session.commit()
    await session.refresh(ev)

    await _set_categories(ev, ids, frame, session)
    # An event created on the panel belongs to the nominated two-way source, if
    # there is one, and is queued for it. No-op otherwise.
    await calendar_writeback.adopt_new_event(session, ev)
    await session.commit()

    return await single_document(ev, ev, None, frame, session)


async def _default_tz(frame: Frame, session: AsyncSession) -> Optional[str]:
    """
    The zone a recurrence expands in when the event does not name one.

    The frame's own zone wins over the household's: the panel on the wall is
    where the dates are read.
    """
    household = await session.get(Household, frame.household_id)
    return frame.timezone or (household.timezone if household else None)


def apply_to(body: dict, request: Request, occurrence: Optional[dt.datetime]) -> str:
    """
    `apply_to` is the only field in the client's `DeleteEventRequest`; the edit
    path uses the same vocabulary. Default follows the id: a bare id means the
    series, an instance id means that instance.
    """
    raw = body.get("apply_to") or request.query_params.get("apply_to")
    if raw is None:
        return "single" if occurrence else "all"
    value = str(raw).strip().lower()
    if value in ("single", "this", "this_event", "instance", "only_this"):
        return "single"
    if value in ("all", "all_events", "series", "following_and_prior"):
        return "all"
    if value in ("following", "this_and_following", "future"):
        # Implemented under #50 by splitting the series (see
        # `services.calendar.split_series`); it used to be a 422 here.
        if occurrence is None:
            raise HTTPException(422, detail={"errors": [
                "`apply_to=following` needs an instance id "
                "(`<event id>-<epoch>`) to split at."]})
        return "following"
    raise HTTPException(422, detail={"errors": [f"Unknown apply_to: {raw!r}."]})


@router.patch("/calendar_events/{event_id}")
@router.put("/calendar_events/{event_id}")
async def update_calendar_event(event_id: str, request: Request,
                                frame: Frame = Depends(current_frame),
                                session: AsyncSession = Depends(get_session)):
    master, occurrence = await resolve_event(event_id, frame, session)
    body = await parse_body(request)
    scope = apply_to(body, request, occurrence)

    if scope == "single" and master.rrule and occurrence is not None:
        target = await ensure_override(master, occurrence, session)
    elif scope == "following" and master.rrule and occurrence is not None:
        # The original keeps its past; the edit lands on a fresh series that
        # starts here. `split_series` returns `master` itself when the split is
        # at the first occurrence, where "following" and "all" coincide.
        target = await svc.split_series(session, master, occurrence,
                                        await _default_tz(frame, session))
        if "rrule" in body:
            target.rrule = _rrule_text(body["rrule"])
    else:
        target = master
        if "rrule" in body:
            master.rrule = _rrule_text(body["rrule"])

    _apply_attributes(target, body)
    ids = _requested_category_ids(body)
    if ids is not None:
        # An explicit empty list would strip the last profile and recreate the
        # un-editable state #31 exists to prevent. Omitting the key still means
        # "leave categories alone".
        await _set_categories(target, _require_category(ids), frame, session)
    await calendar_writeback.enqueue(session, target, "update")
    await session.commit()
    await session.refresh(target)

    return await single_document(master, target, occurrence, frame, session)


@router.post("/calendar_events/{event_id}/geocode")
async def geocode_calendar_event(event_id: str,
                                 frame: Frame = Depends(current_frame),
                                 session: AsyncSession = Depends(get_session)):
    """
    Answer the client's geocode request with the event, unchanged (#197).

    The client's own declaration is
    `@o("hq/calendar_events/{event_id}/geocode")` returning
    **`CalendarAddEventResponse`** -- the same document `editCalendarEvent`
    returns -- and `geocodeEventAndUpdateCoordinates` pulls a `Float` latitude
    and longitude out of it to cache on the event.

    **We do not geocode, and this deliberately does not pretend to.**
    `CalendarEvent` has a `location` string and no coordinate columns, and
    there is no geocoder here to fill them; adding one means picking a
    third-party service and sending household addresses to it, which is a
    decision for a person and not a side effect of answering a 501.

    So it returns the event as it stands. The client parses a well-formed
    response, finds no coordinates, and moves on -- which is the truthful
    answer. Previously this fell through to the catch-all as a 501, and a 501
    is how the two worst failures of the week presented (#177, #192): the app
    reports a generic error and the real cause is invisible.

    Cache first, and the cache is the design rather than an optimisation: a
    household's events land on a handful of real places, so this collapses
    hundreds of events into dozens of lookups ever. That is what keeps a public
    geocoder inside its usage policy and the number of addresses leaving this
    network small enough to reason about. See `services/geocoding.py`.

    Coordinates are stored on the **master**, not on a generated occurrence:
    every Tuesday's football is at the same field, so looking it up once per
    week would be the same answer bought repeatedly.

    Unconfigured is not a failure. With no geocoder set up this answers the
    event with null coordinates, which is the truthful reply — the client reads
    it, finds nothing, and shows no per-event weather.
    """
    master, occurrence = await resolve_event(event_id, frame, session)

    if not master.geocoding_attempted:
        found, attempted = await geocoding.resolve(
            session, frame.household_id, master.location)
        if attempted:
            # Recorded even on a miss: that is the whole point of the flag, and
            # without it the frame asks again every poll for an address that
            # will never resolve.
            master.geocoding_attempted = True
            if found is not None:
                master.latitude = found.latitude
                master.longitude = found.longitude
            await session.commit()
            await session.refresh(master)

    return await single_document(master, master, occurrence, frame, session)


@router.delete("/calendar_events/{event_id}")
async def delete_calendar_event(event_id: str, request: Request,
                                frame: Frame = Depends(current_frame),
                                session: AsyncSession = Depends(get_session)):
    master, occurrence = await resolve_event(event_id, frame, session)
    body = await parse_body(request)
    scope = apply_to(body, request, occurrence)

    if scope == "single" and master.rrule and occurrence is not None:
        # RFC 5545 says an excluded occurrence is an EXDATE on the series, and
        # dateutil honours it when the whole recurrence set is parsed together.
        household = await session.get(Household, frame.household_id)
        default_tz = frame.timezone or (household.timezone if household else None)
        line = _exdate_line(occurrence, master, default_tz)
        lines = _rrule_lines(master.rrule) or []
        if line not in lines:
            lines.append(line)
        master.rrule = "\n".join(lines)
        override = await _override_at(master, occurrence, session)
        if override is not None:
            await calendar_writeback.enqueue(session, override, "delete")
            await _drop(override, session)
        # Excluding one occurrence edits the series upstream; it does not delete
        # anything there.
        await calendar_writeback.enqueue(session, master, "update")
        await session.commit()
        return document(None)

    if scope == "following" and master.rrule and occurrence is not None:
        # Truncate rather than delete: everything before the chosen occurrence
        # already happened and stays on the calendar. Overrides from here on
        # have nothing left to override.
        default_tz = await _default_tz(frame, session)
        for row in (await session.execute(
            select(CalendarEvent).where(CalendarEvent.master_id == master.id)
        )).scalars().all():
            if row.recurrence_id is not None and \
                    svc.aware(row.recurrence_id) >= occurrence:
                await calendar_writeback.enqueue(session, row, "delete")
                await _drop(row, session)

        if svc.truncate_before(master, occurrence, default_tz):
            await calendar_writeback.enqueue(session, master, "update")
            await session.commit()
            return document(None)
        # Nothing precedes the split, so "this and following" is the whole
        # series — fall through to the delete below.

    for row in (await session.execute(
        select(CalendarEvent).where(CalendarEvent.master_id == master.id)
    )).scalars().all():
        await calendar_writeback.enqueue(session, row, "delete")
        await _drop(row, session)
    # Queued *before* the row goes: the provider's id lives on the event, and
    # there is nothing left to read it from afterwards.
    await calendar_writeback.enqueue(session, master, "delete")
    await _drop(master, session)
    await session.commit()
    return document(None)


async def _drop(ev: CalendarEvent, session: AsyncSession) -> None:
    for link in (await session.execute(
        select(EventCategory).where(EventCategory.event_id == ev.id)
    )).scalars().all():
        await session.delete(link)
    await session.delete(ev)
    await session.flush()


@router.put("/calendar_events/{event_id}/categories")
async def set_calendar_event_categories(event_id: str, request: Request,
                                        frame: Frame = Depends(current_frame),
                                        session: AsyncSession = Depends(get_session)):
    """
    Events are multi-profile: this replaces the whole assignment set.

    There's no `apply_to` in the client's change-category request, so the id
    decides — a series id reassigns the series, an instance id detaches that
    one occurrence, same rule the PATCH path uses.
    """
    master, occurrence = await resolve_event(event_id, frame, session)
    body = await parse_body(request)
    ids = _requested_category_ids(body)
    if ids is None:
        raise HTTPException(422, detail={"errors": ["`category_ids` is required."]})

    target = master
    if occurrence is not None and master.rrule:
        target = await ensure_override(master, occurrence, session)

    await _set_categories(target, ids, frame, session)
    await session.commit()
    return await single_document(master, target, occurrence, frame, session)
