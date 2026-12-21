"""
Tasks/chores on the web API.

A thin adapter over `services/chores.py`. The rules there — what counts toward
a profile's daily fraction, when a chore is `late`, how a generated occurrence
becomes a real row — are subtle and were derived against the real client, so
there is exactly one copy of them and both surfaces call it.

This file used to reach across into `routers/chores.py` for the read helpers and
then hand-roll its own create. That create forgot `group` and `series`, the
client's serialiser drops a row with nulls there, and a chore added in the web
app was stored, served with a correct ETag, fetched by the device and silently
never rendered. #72 is that bug's fix.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..jsonapi import iso
from ..models import Chore, Household
from ..services import chores as svc
from ..services import rewards
from ..webauth import (CAP_WRITE, WebError, WebPrincipal, current_household,
                       requires)

router = APIRouter(prefix="/api/v1", tags=["tasks"])


async def _zone(session: AsyncSession, household_id: int) -> ZoneInfo:
    return await svc.household_zone(session, household_id)


def _parse_day(value: Optional[str], field: str,
               fallback: dt.date) -> dt.date:
    if value is None:
        return fallback
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise WebError(422, f"Could not parse {field}: {value!r}", field=field)


class ChoreCreate(BaseModel):
    summary: str = Field(min_length=1, max_length=512)
    #: Null means Up For Grabs — nobody owns it yet (#158). Required for every
    #: other chore, which the service enforces rather than the schema: "no
    #: owner" and "up for grabs" are the same state and are decided together.
    category_id: Optional[int] = None
    date: Optional[str] = None
    start_time: Optional[str] = None
    star_value: int = 0
    emoji: Optional[str] = None
    up_for_grabs: bool = False
    routine_block: Optional[str] = None
    #: An RFC 5545 rule, e.g. `RRULE:FREQ=WEEKLY;BYDAY=MO,WE`. Validated at write
    #: time by the service: read-side expansion degrades to "no occurrences" on a
    #: bad rule, so an unchecked one makes the chore vanish from the chart rather
    #: than erroring.
    recurrence_set: Optional[str] = None



class ChoreCreateMany(BaseModel):
    """
    One chore, assigned to several profiles.

    **`category_ids`, not N separate `POST /chores` calls.** Assigning a chore
    to three people is three rows — each person ticks off their own — but they
    share a `group`, which is how the client still edits or deletes the
    assignment as one thing. A web form that posted three independent chores
    would look identical on screen and be wrong in the database, and `models.py`
    says retrofitting a group afterwards is painful. So the contract carries it
    from the start (#51).
    """
    summary: str = Field(min_length=1, max_length=512)
    category_ids: list[int] = Field(min_length=1)
    date: Optional[str] = None
    start_time: Optional[str] = None
    star_value: int = 0
    emoji: Optional[str] = None
    up_for_grabs: bool = False
    routine_block: Optional[str] = None
    #: An RFC 5545 rule, e.g. `RRULE:FREQ=WEEKLY;BYDAY=MO,WE`. Validated at write
    #: time by the service: read-side expansion degrades to "no occurrences" on a
    #: bad rule, so an unchecked one makes the chore vanish from the chart rather
    #: than erroring.
    recurrence_set: Optional[str] = None



class ChoreUpdate(BaseModel):
    summary: Optional[str] = Field(default=None, min_length=1, max_length=512)
    category_id: Optional[int] = None
    date: Optional[str] = None
    start_time: Optional[str] = None
    star_value: Optional[int] = None
    emoji: Optional[str] = None
    up_for_grabs: Optional[bool] = None
    routine_block: Optional[str] = None
    status: Optional[str] = None
    #: An RFC 5545 rule, e.g. `RRULE:FREQ=WEEKLY;BYDAY=MO,WE`. Validated at write
    #: time by the service: read-side expansion degrades to "no occurrences" on a
    #: bad rule, so an unchecked one makes the chore vanish from the chart rather
    #: than erroring.
    recurrence_set: Optional[str] = None



class DestroyMany(BaseModel):
    """Bulk delete by ids, or by the `group`/`series` a row belongs to."""
    ids: list[str] = Field(default_factory=list)
    group: Optional[str] = None
    series: Optional[str] = None


class StatusChange(BaseModel):
    status: str = "completed"


# ---------------------------------------------------------------------------
# response models (#87)
# ---------------------------------------------------------------------------

class ChoreOut(BaseModel):
    #: `<id>-<date>` for a generated occurrence, else the bare id — the same
    #: composite `/hq` uses, so an occurrence can be completed without being
    #: materialised first.
    id: str
    chore_id: int
    summary: str
    emoji: Optional[str]
    category_id: Optional[int]
    date: Optional[str]
    start_time: Optional[str]
    kind: str
    status: str
    star_value: Optional[int]
    up_for_grabs: bool
    recurring: bool
    routine_block: Optional[str]
    completed_at: Optional[str]
    #: The multi-profile assignment this row belongs to, and the recurring
    #: definition it came from. Sent because a UI that cannot *see* the group
    #: cannot preserve it: editing "the dishes" for all three children means
    #: addressing the group, not three rows that happen to share a summary
    #: (#51). Both default to the row's own id, so they are never null.
    group: Optional[str]
    series: Optional[str]


class CompletionOut(BaseModel):
    completed: int
    total: int


class ChoresOut(BaseModel):
    chores: list[ChoreOut]
    #: Keyed by profile id as a string — the "3/7" in the device header.
    completion: dict[str, CompletionOut]
    today: str


class ChoreGroupOut(BaseModel):
    """A multi-profile assignment: the rows, and the `group` that ties them."""
    group: str
    chores: list[ChoreOut]


class DeletedOut(BaseModel):
    deleted: int


def chore_json(chore: Chore, on: Optional[dt.date], today: dt.date) -> dict:
    return {
        # Same composite id `/hq` uses, so a generated occurrence can be
        # addressed for completion without materialising it first.
        "id": f"{chore.id}-{on.isoformat()}" if (on and chore.recurring) else str(chore.id),
        "chore_id": chore.id,
        "summary": chore.summary,
        "emoji": chore.emoji,
        "category_id": chore.category_id,
        "date": on.isoformat() if on else None,
        "start_time": chore.start_time,
        "kind": svc.classify(chore, on=on, today=today),
        "status": chore.status,
        "star_value": chore.star_value,
        "up_for_grabs": bool(chore.up_for_grabs),
        "recurring": bool(chore.recurring),
        "routine_block": chore.routine_block,
        "completed_at": iso(chore.completed_at),
        "group": chore.group,
        "series": chore.series,
    }


@router.get("/chores", response_model=ChoresOut)
async def list_chores(
    after: Optional[str] = Query(default=None),
    before: Optional[str] = Query(default=None),
    category_id: Optional[int] = Query(
        default=None, description="Only this profile's chores."),
    status: Optional[str] = Query(
        default=None, description="pending, completed or skipped."),
    routine_block: Optional[str] = Query(
        default=None, description="Only this routine block."),
    up_for_grabs: Optional[bool] = Query(
        default=None, description="Only (or never) the unassigned ones."),
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Chores in a window, with the filters a browser needs to narrow them.

    Filtering happens after expansion, not in SQL, because a generated
    occurrence has no row to filter — it exists only once `collect` has expanded
    the series. `completion` is deliberately computed on the *unfiltered* set:
    it is the "3/7" the panel shows, and narrowing the view to one profile must
    not change what fraction of the day is done.
    """
    tz = await _zone(session, principal.household_id)
    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(tz).date()

    start = _parse_day(after, "after", today)
    end = _parse_day(before, "before", start)
    if end < start:
        raise WebError(422, "`before` precedes `after`.", field="before")

    # Rollover first: an unfinished dated chore moves onto today, which is what
    # makes `late` visible at all.
    await svc.promote_late_chores(session, principal.household_id, now)

    pairs = await svc.collect(session, principal.household_id, start, end, today,
                           include_late=True, include_up_for_grabs=True, tz=tz)

    if status is not None and status not in svc.STATUSES:
        raise WebError(422, f"Unknown status {status!r}.", field="status")

    shown = [
        (chore, on) for chore, on in pairs
        if (category_id is None or chore.category_id == category_id)
        and (status is None or chore.status == status)
        and (routine_block is None or chore.routine_block == routine_block)
        and (up_for_grabs is None or bool(chore.up_for_grabs) is up_for_grabs)
    ]

    return {
        "chores": [chore_json(chore, on, today) for chore, on in shown],
        # Unfiltered on purpose — see the docstring.
        "completion": svc.completion_by_category(pairs, today, tz),
        "today": today.isoformat(),
    }


@router.post("/chores", status_code=201, response_model=ChoreOut)
async def create_chore(
    body: ChoreCreate,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    tz = await _zone(session, principal.household_id)
    today = dt.datetime.now(dt.timezone.utc).astimezone(tz).date()
    day = _parse_day(body.date, "date", today) if body.date else None

    # One create, shared with `/hq`. The previous version of this handler was a
    # second implementation and it forgot `group` and `series`; see the module
    # docstring and `services.chores.create`.
    try:
        chore = await svc.create(session, principal.household_id, {
            "summary": body.summary,
            "category_id": body.category_id,
            "start": day.isoformat() if day else None,
            "start_time": body.start_time,
            "star_value": body.star_value,
            "emoji_icon": body.emoji,
            "up_for_grabs": body.up_for_grabs,
            "routine_block": body.routine_block,
            "recurrence_set": body.recurrence_set,
            "recurring": bool(body.recurrence_set),
        })
    except svc.ChoreError as exc:
        raise WebError(422, str(exc))
    except svc.CategoryNotFound:
        raise WebError(404, f"No such profile: {body.category_id}.",
                       field="category_id")

    await session.refresh(chore)
    return chore_json(chore, day, today)


@router.post("/chores/create_multiple", status_code=201,
             response_model=ChoreGroupOut)
async def create_multiple(
    body: ChoreCreateMany,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Assign one chore to several profiles, as one grouped assignment.

    The same `services.chores.create_many` the device uses, so the rows carry a
    shared `group` and the browser cannot accidentally create N unrelated
    chores that merely look alike.
    """
    tz = await _zone(session, principal.household_id)
    today = dt.datetime.now(dt.timezone.utc).astimezone(tz).date()
    day = _parse_day(body.date, "date", today) if body.date else None

    try:
        created, group = await svc.create_many(
            session, principal.household_id, {
                "summary": body.summary,
                "start": day.isoformat() if day else None,
                "start_time": body.start_time,
                "star_value": body.star_value,
                "emoji_icon": body.emoji,
                "up_for_grabs": body.up_for_grabs,
                "routine_block": body.routine_block,
                "recurrence_set": body.recurrence_set,
                "recurring": bool(body.recurrence_set),
            }, body.category_ids)
    except svc.ChoreError as exc:
        raise WebError(422, str(exc))
    except svc.CategoryNotFound as exc:
        raise WebError(404, f"No such profile: {exc}.", field="category_ids")

    for chore in created:
        await session.refresh(chore)
    return {"group": group,
            "chores": [chore_json(chore, day, today) for chore in created]}


@router.post("/chores/destroy_multiple", response_model=DeletedOut)
async def destroy_multiple(
    body: DestroyMany,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Delete several chores by id, or a whole `group`/`series` at once."""
    try:
        destroyed = await svc.destroy_many(session, principal.household_id,
                                           ids=body.ids, group=body.group,
                                           series=body.series)
    except svc.ChoreNotFound as exc:
        raise WebError(404, f"No such chore: {exc}.")
    return {"deleted": destroyed}


@router.patch("/chores/{chore_id}", response_model=ChoreOut)
async def update_chore(
    chore_id: str, body: ChoreUpdate,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Edit one chore.

    `chore_id` may be a row id or `<id>-<date>`; the latter materialises that
    occurrence, which is how "just this Tuesday" edits work on `/hq` too.
    """
    try:
        chore = await svc.resolve(session, principal.household_id, chore_id)
    except svc.ChoreNotFound:
        raise WebError(404, f"No such chore: {chore_id}.")

    changes = body.model_dump(exclude_unset=True)
    if changes.get("category_id") is not None:
        try:
            category = await svc.owned_category(session, principal.household_id,
                                                changes["category_id"])
        except svc.CategoryNotFound:
            raise WebError(404, f"No such profile: {changes['category_id']}.",
                           field="category_id")
        chore.category_id = category.id

    # Mapped onto the service's wire names, so one `apply_fields` sets them.
    fields = {}
    for ours, theirs in (("summary", "summary"), ("start_time", "start_time"),
                         ("star_value", "star_value"), ("emoji", "emoji_icon"),
                         ("up_for_grabs", "up_for_grabs"),
                         ("routine_block", "routine_block"), ("date", "start"),
                         ("recurrence_set", "recurrence_set")):
        if ours in changes and changes[ours] is not None:
            fields[theirs] = changes[ours]
    if "recurrence_set" in changes:
        # Explicit null clears the rule, which is the only way to stop a chore
        # repeating without deleting and recreating it.
        fields["recurrence_set"] = changes["recurrence_set"]
        fields["recurring"] = bool(changes["recurrence_set"])
    if changes.get("category_id") is not None:
        # Passed through so `apply_fields` knows this write touched ownership,
        # and can clear Up For Grabs now that somebody has taken it (#158).
        fields["category_id"] = chore.category_id
    try:
        svc.apply_fields(chore, fields)
    except svc.ChoreError as exc:
        raise WebError(422, str(exc))

    if changes.get("status") is not None:
        try:
            status = svc.status_from({"status": changes["status"]})
        except svc.ChoreError as exc:
            raise WebError(422, str(exc), field="status")
        await svc.set_status(chore, status, session,
                             dt.datetime.now(dt.timezone.utc))
    await session.commit()
    await session.refresh(chore)
    if changes.get("status") is not None:
        await rewards.push_balances(session, principal.household_id,
                                    [chore.category_id])

    tz = await _zone(session, principal.household_id)
    today = dt.datetime.now(dt.timezone.utc).astimezone(tz).date()
    return chore_json(chore, chore.start.date() if chore.start else None, today)


@router.delete("/chores/{chore_id}", response_model=DeletedOut)
async def delete_chore(
    chore_id: str,
    scope: str = Query(default="one",
                       description="one, group or series."),
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Delete one chore, the whole assignment, or the whole series.

    Deleting a generated occurrence (`<id>-<date>`) leaves the series alone and
    skips just that day — the EXDATE effect, without rewriting the rule.
    """
    try:
        destroyed = await svc.delete_chore(session, principal.household_id,
                                           chore_id, scope)
    except svc.ChoreNotFound:
        raise WebError(404, f"No such chore: {chore_id}.")
    except svc.ChoreError as exc:
        raise WebError(422, str(exc), field="scope")
    return {"deleted": destroyed}


@router.post("/chores/{chore_id}/status", response_model=ChoreOut)
async def set_status(
    chore_id: str, body: StatusChange,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Complete, un-complete or skip.

    Completion is a ledger event, not a flag — `services.chores.set_status`
    writes the
    `RewardPoint` row for the chore's star value, and writes the compensating
    negative row when it is undone. That is why this delegates rather than
    setting `status` itself.
    """
    if body.status not in ("pending", "completed", "skipped"):
        raise WebError(422, f"Unknown status {body.status!r}.", field="status")
    try:
        chore = await svc.resolve(session, principal.household_id, chore_id)
    except svc.ChoreNotFound:
        raise WebError(404, f"No such chore: {chore_id}.")

    await svc.set_status(chore, body.status, session,
                      dt.datetime.now(dt.timezone.utc))
    await session.commit()
    await session.refresh(chore)
    # The star ledger moved, so the panel's count has to as well (#224).
    await rewards.push_balances(session, principal.household_id,
                                [chore.category_id])

    tz = await _zone(session, principal.household_id)
    today = dt.datetime.now(dt.timezone.utc).astimezone(tz).date()
    on = chore.start.date() if chore.start else None
    return chore_json(chore, on, today)
