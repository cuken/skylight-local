"""
Chores / tasks.

Four classes, distinguished by how they are scheduled and when they expire:

* ``timed``   — a specific date *and* a time (``start`` + ``start_time``).
* ``allday``  — a specific date, no time (``start`` only).
* ``anytime`` — neither; it sits on the chart until somebody does it.
* ``late``    — **derived, never stored as a class.** A ``timed``/``allday``
  chore whose day has passed without being completed. It keeps rolling forward
  onto the current day, indefinitely, and still counts toward that day's goal.

``group`` and ``series`` are both on the model and both matter:

* assigning one chore to N profiles writes **N rows sharing a ``group``**;
* a recurring definition shares a **``series``** across all its occurrences.

Recurring chores are stored once (the *master* row, ``recurring=True`` with an
RFC 5545 ``recurrence_set``) and expanded on read with ``python-dateutil``.
Generated occurrences are virtual: they carry the synthetic id
``"<master_id>-<YYYY-MM-DD>"`` seen in the live capture. Writing to one
materialises a concrete override row in the same ``series``, which then wins
over the generated occurrence for that date.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import current_frame
from ..db import get_session
from ..http_cache import conditional
from ..jsonapi import document, iso, rel_one, resource
from ..serializers import category_resource
from ..models import Category, Chore, Frame, Household
from ..reqbody import parse_body
from ..services import chores as svc
from ..services import rewards

router = APIRouter(prefix="/hq")

log = logging.getLogger("skylight_local")

#: How far a bare ``GET /hq/chores`` (no window) looks ahead. The only knob in
#: this module that is genuinely about HTTP rather than about chores.
_DEFAULT_WINDOW_DAYS = 30


# --------------------------------------------------------------------------- #
# adapters over services/chores.py
#
# The domain moved under #72. What is left here is HTTP: body parsing, the
# JSON:API envelope, and translating the service's plain-Python errors into the
# exact envelope the device already parses. The route bodies below are
# unchanged, which is the point — the `/hq` tests are the safety net for this
# extraction and they had to stay green *and unmodified*.
#
# #72 did not actually land: the extraction was written and then the original
# implementation was left below it, so every one of these names was rebound by a
# `def` further down the file and the service layer was dead code on this side.
# `webapi/` was on the service the whole time, which meant the frame and the
# browser ran different implementations of the same rules — and #79 was the
# first bill for it, a bug that could not be fixed in the service because the
# router's private copy is what ran. The copies are gone; these are the only
# bindings now (#83).
# --------------------------------------------------------------------------- #

_utc = svc.utc
_date_of = svc.date_of
_tz = svc.zone_for
_today = svc.today_in
_recurrence_lines = svc.recurrence_lines
_collect = svc.collect
_set_status = svc.set_status
classify = svc.classify
promote_late_chores = svc.promote_late_chores
completion_by_category = svc.completion_by_category


def _bad_request(exc: svc.ChoreError) -> HTTPException:
    return HTTPException(422, detail={"errors": [str(exc)]})


def _parse_date(value):
    try:
        return svc.parse_date(value)
    except svc.ChoreError as exc:
        raise _bad_request(exc)


def _parse_time(value):
    try:
        return svc.parse_time(value)
    except svc.ChoreError as exc:
        raise _bad_request(exc)


def clean_recurrence_set(raw):
    try:
        return svc.clean_recurrence_set(raw)
    except svc.ChoreError as exc:
        raise _bad_request(exc)


def _apply(chore: Chore, body: dict) -> None:
    try:
        svc.apply_fields(chore, body)
    except svc.ChoreError as exc:
        raise _bad_request(exc)


def _status_from(body: dict) -> Optional[str]:
    try:
        return svc.status_from(body)
    except svc.ChoreError as exc:
        raise _bad_request(exc)


async def _owned_category(cid, frame: Frame, session: AsyncSession) -> Category:
    try:
        return await svc.owned_category(session, frame.household_id, cid)
    except svc.ChoreError as exc:
        raise _bad_request(exc)
    except svc.CategoryNotFound:
        raise HTTPException(404, detail={"errors": ["Category not found."]})


async def _owned(cid: int, frame: Frame, session: AsyncSession) -> Chore:
    try:
        return await svc.owned(session, frame.household_id, cid)
    except svc.ChoreNotFound:
        raise HTTPException(404, detail={"errors": ["Chore not found."]})


async def _resolve(cid: str, frame: Frame, session: AsyncSession) -> Chore:
    try:
        return await svc.resolve(session, frame.household_id, cid)
    except svc.ChoreNotFound:
        raise HTTPException(404, detail={"errors": ["Chore not found."]})


# --------------------------------------------------------------------------- #
# serialisation
# --------------------------------------------------------------------------- #

def chore_resource(chore: Chore, *, on: Optional[dt.date] = None,
                   today: Optional[dt.date] = None, tz: Optional[ZoneInfo] = None) -> dict:
    """
    One `chore` resource.

    Attribute names come from the live `GET /hq/chores` capture. Generated
    occurrences reuse the master's attributes but carry their own date, their
    own synthetic id, and are always ``pending`` — completion of an occurrence
    materialises a real row, which is serialised as itself instead.
    """
    generated = on is not None and on != _date_of(chore.start)
    ident = f"{chore.id}-{on.isoformat()}" if generated else chore.id
    day = on if on is not None else _date_of(chore.start)
    status = "pending" if generated else chore.status
    completed_at = None if generated else _utc(chore.completed_at)
    completed_on = None
    if completed_at is not None:
        completed_on = completed_at.astimezone(tz or dt.timezone.utc).date().isoformat()

    klass = classify(chore, on=day, today=today, status=status,
                     is_late=False if generated else None)

    return resource(
        "chore",
        ident,
        {
            "id": ident,
            "group": chore.group,
            "series": chore.series,
            "summary": chore.summary,
            "description": chore.description,
            "status": status,
            "start": day.isoformat() if day else None,
            "recurring_until": (_date_of(chore.recurring_until).isoformat()
                                if chore.recurring_until else None),
            "recurrence_set": _recurrence_lines(chore),
            "completed_on": completed_on,
            "completed_at": iso(completed_at),
            "reward_points": chore.star_value or None,
            "emoji_icon": chore.emoji,
            "routine": chore.routine_block is not None,
            "position": chore.position,
            "timer_seconds": None,
            "renewal_unit": None,
            "renewal_interval": None,
            "origin": "user",
            "start_time": chore.start_time,
            "up_for_grabs": chore.up_for_grabs,
            "recurring": bool(chore.recurring),
            # --- below here: ours, not in the capture. Kept deliberately.
            #
            # `is_late` is NOT derivable by the client. Rollover moves a late
            # chore's `start` onto today, so after the roll nothing else on the
            # wire distinguishes "due today" from "was due Monday and has been
            # dragged forward" — the two are byte-identical without this flag.
            # The device renders them differently, so it has to be told.
            #
            # `chore_class` is derivable *given* is_late, so it is convenience —
            # but it is also the contract: the server computes the day's goal
            # denominator from this same classification, so publishing it keeps
            # a client's own derivation from silently disagreeing with the
            # `meta.chore_completion` fraction sitting next to it.
            #
            # `routine_block` is deliberately NOT emitted: the captured
            # `routine` boolean already tells the client what it needs, and the
            # block name has no capture backing it. Still writable.
            "chore_class": klass,
            "is_late": klass == "late",
        },
        relationships={
            "category": rel_one("category", chore.category_id),
            "completed_category": {"data": None},
            "linked_task_group": {"data": None},
            "habit_tracker": {"data": None},
        },
    )



# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

async def _household_tz(session: AsyncSession, frame: Frame) -> ZoneInfo:
    household = await session.get(Household, frame.household_id)
    return _tz(frame.timezone or (household.timezone if household else None))



async def _included_categories(session: AsyncSession, frame: Frame,
                               chores: list) -> list[dict]:
    """
    Side-load the categories the returned chores reference.

    The client resolves `relationships.category` against `included`; with an
    empty `included` it cannot tell which profile a chore belongs to and renders
    everything as Up For Grabs. The real API side-loads them (verified in
    a captured upstream response). Observed against a live device 2026-08-07.
    """
    ids = {getattr(c, "category_id", None) for c in chores}
    ids.discard(None)
    if not ids:
        return []
    rows = (await session.execute(
        select(Category)
        .where(Category.household_id == frame.household_id,
               Category.id.in_(ids))
        .order_by(Category.position, Category.id)
    )).scalars().all()
    return [category_resource(c) for c in rows]


# --------------------------------------------------------------------------- #
# endpoints
# --------------------------------------------------------------------------- #

async def chores_document(frame: Frame, session: AsyncSession, *,
                          after: Optional[str] = None,
                          before: Optional[str] = None,
                          include_late: bool = True,
                          include_up_for_grabs: bool = False) -> dict:
    """
    The chores document, without the conditional-GET wrapper.

    Extracted so the phone app's `/api/frames/{id}/chores` returns the same
    document from the same code (#251) — it needs the dict, because it rewrites
    one attribute for its own surface (`serializers_mobile.as_mobile_statuses`)
    before hashing it into an ETag. Splitting here rather than duplicating the
    assembly keeps rollover, the window defaults and the completion meta in one
    place.
    """
    tz = await _household_tz(session, frame)
    now = dt.datetime.now(dt.timezone.utc)

    # Rollover runs on read: nothing else is guaranteed to run at midnight on a
    # box that may have been asleep. Deliberately *before* the ETag check — a
    # 304 must still mean rollover happened, or a device that polls all night
    # and always gets 304 would never roll anything forward.
    await promote_late_chores(session, frame.household_id, now)

    today = _today(now, tz)
    start = _parse_date(after) or today
    end = _parse_date(before) or (today + dt.timedelta(days=_DEFAULT_WINDOW_DAYS))
    if end < start:
        start, end = end, start

    pairs = await _collect(session, frame.household_id, start, end, today,
                           include_late=include_late,
                           include_up_for_grabs=include_up_for_grabs, tz=tz)
    pairs.sort(key=lambda p: (p[1] or dt.date.max, p[0].start_time or "",
                              p[0].position, p[0].id))

    data = [chore_resource(c, on=on, today=today, tz=tz) for c, on in pairs]
    meta = {
        "after": start.isoformat(),
        "before": end.isoformat(),
        "chore_completion": {
            "date": today.isoformat(),
            "denominator": "due_today_plus_open_anytime",
            "by_category": completion_by_category(pairs, today, tz),
        },
    }
    included = await _included_categories(session, frame, [c for c, _ in pairs])
    return document(data, included=included, meta=meta)


@router.get("/chores")
async def list_chores(request: Request, after: Optional[str] = None,
                      before: Optional[str] = None, include_late: bool = True,
                      include_up_for_grabs: bool = False,
                      frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    return conditional(
        await chores_document(frame, session, after=after, before=before,
                              include_late=include_late,
                              include_up_for_grabs=include_up_for_grabs),
        request)


@router.get("/chores/search")
async def search_chores(q: str = "", frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    """Substring match over summary/description. Concrete rows only — searching
    generated occurrences would return the same chore once per future date."""
    tz = await _household_tz(session, frame)
    today = _today(dt.datetime.now(dt.timezone.utc), tz)
    term = q.strip()
    if not term:
        return document([], included=[], meta={"query": q, "total": 0})

    needle = f"%{term.lower()}%"
    rows = (await session.execute(
        select(Chore)
        .where(Chore.household_id == frame.household_id,
               Chore.status != "skipped",
               or_(func.lower(Chore.summary).like(needle),
                   func.lower(func.coalesce(Chore.description, "")).like(needle)))
        .order_by(Chore.start, Chore.position, Chore.id)
    )).scalars().all()
    data = [chore_resource(c, today=today, tz=tz) for c in rows]
    included = await _included_categories(session, frame, rows)
    return document(data, included=included, meta={"query": term, "total": len(data)})


@router.post("/chores")
async def create_chore(request: Request, frame: Frame = Depends(current_frame),
                       session: AsyncSession = Depends(get_session)):
    body = await parse_body(request)
    try:
        chore = await svc.create(session, frame.household_id, body)
    except svc.ChoreError as exc:
        raise _bad_request(exc)
    except svc.CategoryNotFound:
        raise HTTPException(404, detail={"errors": ["Category not found."]})

    tz = await _household_tz(session, frame)
    today = _today(dt.datetime.now(dt.timezone.utc), tz)
    return document(chore_resource(chore, today=today, tz=tz))


@router.post("/chores/create_multiple")
async def create_multiple(request: Request, frame: Frame = Depends(current_frame),
                          session: AsyncSession = Depends(get_session)):
    """
    Assign one chore to N profiles.

    That's N rows — each profile ticks off their own — sharing a ``group`` so
    the client can still edit or delete the assignment as one thing.
    """
    body = await parse_body(request)
    ids = body.get("category_ids") or ([body["category_id"]] if body.get("category_id") else [])
    try:
        created, group = await svc.create_many(session, frame.household_id, body, ids)
    except svc.ChoreError as exc:
        raise _bad_request(exc)
    except svc.CategoryNotFound:
        raise HTTPException(404, detail={"errors": ["Category not found."]})

    tz = await _household_tz(session, frame)
    today = _today(dt.datetime.now(dt.timezone.utc), tz)
    return document([chore_resource(c, today=today, tz=tz) for c in created],
                    meta={"group": group})


@router.patch("/chores/{cid}")
@router.put("/chores/{cid}")
async def update_chore(cid: str, request: Request, frame: Frame = Depends(current_frame),
                       session: AsyncSession = Depends(get_session)):
    chore = await _resolve(cid, frame, session)
    body = await parse_body(request)
    if "category_id" in body:
        # Form bodies send the key with an empty value, which coerces to None.
        # Treat that as "leave the assignment alone" rather than 422 — otherwise
        # reassigning a chore to a profile is impossible and every task appears
        # Up For Grabs. Observed against a live device 2026-08-07.
        if body["category_id"] not in (None, ""):
            chore.category_id = (
                await _owned_category(body["category_id"], frame, session)
            ).id
    _apply(chore, body)

    status = _status_from(body)
    if status is not None:
        await _set_status(chore, status, session, dt.datetime.now(dt.timezone.utc))
    await session.commit()
    if status is not None:
        # Crossing into or out of `completed` moves the star ledger, and the
        # count beside the name has to move with it (#224).
        await rewards.push_balances(session, frame.household_id,
                                    [chore.category_id])

    tz = await _household_tz(session, frame)
    today = _today(dt.datetime.now(dt.timezone.utc), tz)
    return document(chore_resource(chore, today=today, tz=tz))


@router.put("/chores/{series_id}/completions")
@router.post("/chores/{series_id}/completions")
async def set_completion(series_id: str, request: Request,
                         frame: Frame = Depends(current_frame),
                         session: AsyncSession = Depends(get_session)):
    """
    Tick a chore off **from the panel**.

    This is the endpoint the device actually calls, and it was never
    implemented — the frame showed "Chore status could not be changed! Please
    try again!" for every tap while `/hq/chores/{id}` PATCH worked fine for
    everyone else. Found in production 2026-08-09.

    The path segment is a **series** id, not a row id: the app's own Retrofit
    interface spells it `hq/chores/{seriesId}/completions`. For a standalone
    chore the two are the same value, since `create_chore` sets
    `series = str(id)`.

    **The request body is not in `reference/`.** There is no capture of this
    call and no kotlinx serialiser for it (the client posts form-encoded here,
    so it never had one), so rather than guess a shape and enforce it, this
    accepts every spelling we have seen the client use elsewhere and logs the
    raw body once per call. Tighten it when a capture exists; until then a
    wrong guess would fail closed and put the panel right back where it was.
    """
    try:
        body = await parse_body(request)
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    # Deliberately noisy: this is how the real contract gets written down.
    log.info("chores: completions body for series=%s: %r", series_id, body)

    rows = (await session.execute(
        select(Chore).where(Chore.household_id == frame.household_id,
                            Chore.series == str(series_id))
        .order_by(Chore.id)
    )).scalars().all()
    if not rows:
        # Fall back to the row id. A chore written before `series` was
        # backfilled, or by a path that forgot to set it, still has to be
        # tickable rather than 404 at someone standing in front of the panel.
        chore = await _resolve(str(series_id), frame, session)
        rows = [chore]

    # A date picks one occurrence out of a recurring series; `_resolve`
    # materialises a concrete row for it, which is how "complete just this
    # Tuesday" already works on the PATCH path.
    #
    # `instance_date` first, and the distinction matters (#79): the panel sends
    # *both* it and `completed_on`, and they are only equal when you tick a
    # chore on its own day. Ticking Tuesday's occurrence on Wednesday — which is
    # the whole point of seeing chores on the calendar — would otherwise
    # complete Wednesday and leave Tuesday to roll forward as late.
    on = _parse_date(body.get("instance_date") or body.get("occurrence_date")
                     or body.get("date") or body.get("completed_on")
                     or body.get("completion_date"))
    if on is not None and rows[0].recurring:
        rows = [await _resolve(f"{rows[0].id}-{on.isoformat()}", frame, session)]

    status = _status_from(body)
    if status is None:
        # PUT /completions with nothing to say means "completed". The client
        # also un-ticks through here, and that arrives as an explicit false.
        state = str(body.get("completion_state") or body.get("state") or "").lower()
        status = "pending" if state in ("pending", "incomplete", "false") else "completed"

    # Ticking an Up For Grabs chore *is* claiming it, and the panel says who by
    # putting a `category_id` in this body (#217). Nothing read it, so the chore
    # stayed unowned and the ledger row it writes hit the NOT NULL on
    # `reward_points.category_id` -- a 500, and the panel's "Chore status could
    # not be changed!" for every starred chore in the column.
    #
    # Only when the chore has no owner: completing somebody else's chore records
    # that it got done, and must not quietly reassign it to whoever tapped.
    claimant = body.get("category_id") or body.get("assignee_id")
    if claimant and status == "completed":
        category = await _owned_category(claimant, frame, session)
        for chore in rows:
            if chore.category_id is None:
                chore.category_id = category.id
                # One fact, one representation (#158): Up For Grabs *is* having
                # no owner, so naming one has to clear the flag in the same
                # breath or the two disagree.
                chore.up_for_grabs = False

    now = dt.datetime.now(dt.timezone.utc)
    for chore in rows:
        await _set_status(chore, status, session, now)
    await session.commit()
    # This is the tick a child actually makes, so this is the one that has to
    # land instantly: the star count is the entire point of doing the chore
    # (#224). After the commit, so the balance summed here is the stored one.
    await rewards.push_balances(session, frame.household_id,
                                [c.category_id for c in rows])

    tz = await _household_tz(session, frame)
    today = _today(now, tz)
    return document(chore_resource(rows[0], today=today, tz=tz))


@router.delete("/chores/{cid}")
async def delete_chore(cid: str, request: Request, frame: Frame = Depends(current_frame),
                       session: AsyncSession = Depends(get_session)):
    """
    Delete one chore.

    ``scope=group`` deletes the whole multi-profile assignment, ``scope=series``
    the whole recurring definition. Deleting a *generated* occurrence keeps the
    series intact: it materialises the occurrence as ``skipped``, which the
    expander then hides — the RFC 5545 EXDATE effect without rewriting the rule.
    """
    try:
        body = await parse_body(request)
    except Exception:
        body = {}
    scope = (body or {}).get("scope") or request.query_params.get("scope") or "one"

    try:
        await svc.delete_chore(session, frame.household_id, cid, scope)
    except svc.ChoreNotFound:
        raise HTTPException(404, detail={"errors": ["Chore not found."]})
    except svc.ChoreError as exc:
        raise _bad_request(exc)
    return document(None)


@router.post("/chores/destroy_multiple")
async def destroy_multiple(request: Request, frame: Frame = Depends(current_frame),
                           session: AsyncSession = Depends(get_session)):
    """Bulk delete by ``ids``, or by ``group``/``series``."""
    body = await parse_body(request)
    try:
        destroyed = await svc.destroy_many(session, frame.household_id,
                                           ids=body.get("ids") or [],
                                           group=body.get("group"),
                                           series=body.get("series"))
    except svc.ChoreNotFound:
        raise HTTPException(404, detail={"errors": ["Chore not found."]})
    return document(None, meta={"destroyed": destroyed})
