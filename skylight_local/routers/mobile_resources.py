"""
`/api/frames/{frame_id}/…` — the phone app's per-frame resources
(#251, #255, #256, #257).

**This module is addressing, not domain logic.** Every resource under `/api` is
one skylight-local already serves at `/hq`; what the phone app needs is a second
way to *address* it — by numeric frame id rather than by the credential the
frame authenticates with. So each handler here resolves the frame and then calls
the `/hq` handler function directly.

That is deliberate and it is the point of #255's warning. Completion in
particular has a history — override identity (#217), Up For Grabs completion
(#219), the star push (#224) — and a second implementation of it under a second
path is precisely how those fixes would come apart. Calling the same function
means there is nothing to drift: rollover, series resolution, the ledger write
and the balance push all happen exactly once, in one place, and this module
cannot accidentally not do them.

Delegating also carries conditional GET across for free: the `/hq` handlers
already return through `http_cache.conditional`, so `/api` answers 304 to a
validator without a line of its own. The capture shows the real service doing
that on `chores`, `categories`, `lists`, `calendar_events` and more.

## Where it does *not* delegate, and why

`bulk_destroy`   `/hq` answers with an empty document; the phone app expects the
                 **parent list** back. Different response, same service call.
`messages`       a genuinely different resource shape — see
                 `serializers_mobile.message_resource`.
`task_box`       no `/hq` equivalent exists at all.
`*_notification_settings`
                 `/hq` answers these with the whole frame, which is a device
                 contract we must not put on this surface.

## Pushes

A write from a phone has to reach the frame, and this is the one thing `/hq` does
*not* do for us: the frame's own writes need no push because the frame already
knows. `main.py`'s middleware covers chores (`chore_refresh`) by path substring,
but lists are explicitly excluded there because their statuses are incremental
and carry a payload a path-sniffing middleware cannot build. So the list writes
below call `refresh.list_changed` themselves, exactly as `webapi/lists.py` does.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import refresh
from ..db import get_session
from ..http_cache import conditional
from ..jsonapi import document
from ..mobileauth import MobilePrincipal, current_user, frame_for, not_found
from ..models import CalendarEvent, Frame, Household, TaskBoxItem
from ..reqbody import parse_body
from ..serializers import list_item_resource, list_resource
from ..serializers_mobile import (as_mobile_statuses, device_resource,
                                  event_notification_settings_resource,
                                  message_resource, mobile_frame_resource,
                                  origin_of, retype, task_box_item_resource,
                                  task_notification_settings_resource)
from ..services import calendar as calendar_svc
from ..services import lists as lists_svc
from ..services import profiles as profiles_svc
from ..services import rewards as rewards_svc
from . import calendar_events as hq_calendar
from . import categories as hq_categories
from . import chores as hq_chores
from . import countdowns as hq_countdowns
from . import frames as hq_frames
from . import lists as hq_lists
from . import meals as hq_meals
from . import messages as hq_messages
from . import photos as hq_photos
from . import rewards as hq_rewards
from . import source_calendars as hq_source_calendars

router = APIRouter(prefix="/api")


async def _frame(frame_id: int, principal: MobilePrincipal,
                 session: AsyncSession) -> Frame:
    return await frame_for(frame_id, principal, session)


# ---------------------------------------------------------------------------
# profiles
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/categories", include_in_schema=False)
async def list_categories(frame_id: int, request: Request,
                          principal: MobilePrincipal = Depends(current_user),
                          session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    rows = await profiles_svc.list_profiles(session, frame.household_id)
    disney = await hq_categories.disney_enabled(frame, session)
    return conditional(hq_categories.categories_document(rows, disney=disney),
                       request)


@router.get("/frames/{frame_id}/categories/{category_id}",
            include_in_schema=False)
async def show_category(frame_id: int, category_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """
    One profile. `/hq` has no show route — the device only ever fetches the
    collection — so this is the single genuinely new read in #257.
    """
    frame = await _frame(frame_id, principal, session)
    rows = await profiles_svc.list_profiles(session, frame.household_id)
    row = next((c for c in rows if c.id == category_id), None)
    if row is None:
        raise not_found("Category not found.")
    disney = await hq_categories.disney_enabled(frame, session)
    return conditional(hq_categories.categories_document(row, disney=disney),
                       request)


# ---------------------------------------------------------------------------
# chores
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/chores", include_in_schema=False)
async def list_chores(frame_id: int, request: Request,
                      after: Optional[str] = None, before: Optional[str] = None,
                      include_late: bool = True,
                      include_up_for_grabs: bool = False,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    doc = await hq_chores.chores_document(
        frame, session, after=after, before=before, include_late=include_late,
        include_up_for_grabs=include_up_for_grabs)
    return conditional(as_mobile_statuses(doc), request)


@router.post("/frames/{frame_id}/chores/create_multiple", include_in_schema=False)
async def create_chores(frame_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """
    The app's only create path, even for a single assignee — and `routine` is a
    plain boolean on this same body rather than a separate resource (#255).
    `services.chores.create_many` already reads it, so nothing special happens
    here.

    An empty `category_ids` with `up_for_grabs: true` is the Up For Grabs case
    that #238 was about; it is handled in the service, which is why this is a
    one-line delegation rather than a special case.
    """
    frame = await _frame(frame_id, principal, session)
    return as_mobile_statuses(
        await hq_chores.create_multiple(request, frame=frame, session=session))


@router.put("/frames/{frame_id}/chores/{chore_id}/completions",
            include_in_schema=False)
async def complete_chore(frame_id: int, chore_id: str, request: Request,
                         principal: MobilePrincipal = Depends(current_user),
                         session: AsyncSession = Depends(get_session)):
    """
    Tick a chore off from the phone. **PUT, and keyed on the chore id.**

    `/hq` spells this `/chores/{series_id}/completions` and the phone sends a
    chore id, which sounds like it needs a different lookup and does not:
    `chores.set_completion` matches on `series` first and falls back to the row
    id, and for a standalone chore the two are the same value. A generated
    occurrence id (`"10000005-2026-08-18"`) matches no series and falls through
    to `_resolve`, which materialises that date's override — which is exactly
    the behaviour wanted, and is the behaviour the frame already gets.

    The `meta` block is added here rather than in the shared handler because it
    is this surface's: the capture carries `reward_points` and
    `milestones_achieved`, and both strings are present in the app bundle, so
    the app does read them. `/hq` has never sent them and must not start.
    """
    frame = await _frame(frame_id, principal, session)
    result = as_mobile_statuses(
        await hq_chores.set_completion(chore_id, request, frame=frame,
                                       session=session))

    category_id = (result.get("data", {}).get("relationships", {})
                   .get("category", {}).get("data") or {}).get("id")
    balance = 0
    if category_id is not None:
        balance = await rewards_svc.balance(session, frame.household_id,
                                            int(category_id))
    # `milestones_achieved` is an empty list rather than an omitted key: we have
    # no milestone concept, and "achieved none" is a true statement the app can
    # iterate, where a missing key may not be.
    result["meta"] = {"reward_points": balance, "milestones_achieved": []}
    return result


def scope_from(body: dict) -> Optional[str]:
    """
    Translate the phone's `apply_to` / `apply_to_profiles` onto `/hq`'s `scope`.

    The app sends two booleans-ish fields where `/hq` takes one word, and they
    are **orthogonal axes** of the same chore model: `apply_to` is about the
    recurrence (this occurrence, or the whole series) and `apply_to_profiles`
    is about the assignment (just mine, or everyone's copy). `scope` collapses
    them into `one` / `series` / `group`.

    Read from `reference/MOBILE-API-CLIENT.md` — `deleteChore` posts
    `{apply_to, apply_to_profiles}` — which is how this was found at all: the
    handler read `scope`, the app has never sent one, so "delete every
    occurrence" quietly deleted exactly one.

    **The one case this cannot express is both at once.** `apply_to=all` with
    `apply_to_profiles=true` means every occurrence for every profile, and
    `scope` has no word for it; the series wins, which deletes the caller's
    whole recurrence and leaves the other profiles' copies. Widening `scope` to
    two axes is the real fix and is deliberately not smuggled in here.
    """
    raw = body.get("apply_to")
    profiles = body.get("apply_to_profiles")
    if raw is None and not profiles:
        return None
    value = str(raw or "").strip().lower()
    if value in ("all", "all_events", "series", "following_and_prior"):
        return "series"
    if profiles:
        return "group"
    return "one"


@router.delete("/frames/{frame_id}/chores/{chore_id}", include_in_schema=False)
async def delete_chore(frame_id: int, chore_id: str, request: Request,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    """
    Delete a chore, honouring the app's `apply_to` / `apply_to_profiles`.

    `/hq` reads `scope` and the app has never sent one, so without the
    translation below every "delete all occurrences" was a one-row delete that
    reported success.
    """
    frame = await _frame(frame_id, principal, session)
    raw = await request.body()
    scope = scope_from(await parse_body(request))
    if scope is not None:
        request = _with_scope(request, scope, raw)
    return await hq_chores.delete_chore(chore_id, request, frame=frame,
                                        session=session)


def _with_scope(request: Request, scope: str, raw: bytes) -> Request:
    """
    Hand `/hq` the `scope` it reads, without rewriting the body.

    `delete_chore` looks at the query string as well as the body, so putting it
    there is enough and leaves the body untouched for anything else that parses
    it. Starlette's scope dict is plain data, so a shallow copy with a new query
    string is most of the trick.

    **`_body` has to be carried across, and that is not a detail.** A request
    body is a stream that can be read once; we have already read it to find
    `apply_to`, so a fresh `Request` over the same receive channel waits for
    bytes that will never come — the handler hangs rather than fails, which
    took a two-minute test timeout to notice. Seeding `_body` makes both
    `body()` and `form()` return from cache and touch the channel not at all.
    """
    from starlette.datastructures import QueryParams

    merged = QueryParams(dict(request.query_params) | {"scope": scope})
    patched = Request(dict(request.scope) | {"query_string": str(merged).encode()},
                      request.receive)
    patched._body = raw
    return patched


@router.get("/frames/{frame_id}/task_box/items", include_in_schema=False)
async def list_task_box(frame_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """
    The saved-task templates behind the app's Task Box.

    Empty until something writes one. The app creates these by ticking "Save to
    Task Box" on its Add Task form and **that write is not captured**, so
    nothing here guesses at its path or body — see `models.TaskBoxItem`. A read
    that returns an empty collection is the honest state; a write invented from
    the read's shape would be a guess that later gets mistaken for a captured
    fact.
    """
    frame = await _frame(frame_id, principal, session)
    rows = (await session.execute(
        select(TaskBoxItem)
        .where(TaskBoxItem.household_id == frame.household_id)
        .order_by(TaskBoxItem.position, TaskBoxItem.id)
    )).scalars().all()
    return conditional(document([task_box_item_resource(r) for r in rows]),
                       request)


# ---------------------------------------------------------------------------
# lists
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/lists", include_in_schema=False)
async def list_lists(frame_id: int, request: Request,
                     principal: MobilePrincipal = Depends(current_user),
                     session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_lists.index_lists(frame.name, request, frame=frame,
                                      session=session)


@router.get("/frames/{frame_id}/lists/{list_id}", include_in_schema=False)
async def show_list(frame_id: int, list_id: int, request: Request,
                    principal: MobilePrincipal = Depends(current_user),
                    session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_lists.show_list(frame.name, list_id, request, frame=frame,
                                    session=session)


@router.post("/frames/{frame_id}/lists/{list_id}/list_items",
             include_in_schema=False)
async def add_list_item(frame_id: int, list_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """
    Add an item. `{"label": …, "section": null}` in the capture; `section` is
    the grocery category and null sorts to the top.

    The push is ours to send: a phone write is invisible to the frame until it
    is told, and `main.py`'s middleware deliberately does not cover lists.
    """
    frame = await _frame(frame_id, principal, session)
    result = await hq_lists.create_item_nested(frame.name, list_id, request,
                                               frame=frame, session=session)
    item_id = result["data"]["id"]
    await refresh.list_changed(refresh.LIST_ITEM_CREATED, list_id, int(item_id))
    return result


@router.delete("/frames/{frame_id}/lists/{list_id}/list_items/bulk_destroy",
               include_in_schema=False)
async def bulk_destroy_list_items(frame_id: int, list_id: int, request: Request,
                                  principal: MobilePrincipal = Depends(current_user),
                                  session: AsyncSession = Depends(get_session)):
    """
    **Deletion is bulk-only, and DELETE carries a body** (#256).

    The app's Select mode sends `{"ids": [...]}` even for one item and there is
    no single-item DELETE on this surface at all. The response is the **parent
    list**, not the deleted items — which is why this does not delegate to
    `/hq`'s `bulk_destroy`, which answers with an empty document. The service
    call underneath is the same one.
    """
    frame = await _frame(frame_id, principal, session)
    try:
        lst = await lists_svc.owned_list(session, frame.household_id, list_id)
    except lists_svc.ListNotFound:
        raise not_found("List not found.")

    body = await parse_body(request)
    ids = body.get("ids") or body.get("item_ids") or []
    try:
        await lists_svc.destroy_items(session, frame.household_id, ids)
    except (lists_svc.ListError, lists_svc.ListNotFound) as exc:
        raise HTTPException(
            404 if isinstance(exc, lists_svc.ListNotFound) else 422,
            detail={"errors": [str(exc)]})
    await refresh.list_changed(refresh.LIST_UPDATED, lst.id)

    items = await lists_svc.items_for(session, [lst.id])
    return document(
        list_resource(lst, [i.id for i in items]),
        included=[list_item_resource(i) for i in items],
        meta={"sections": lists_svc.sections_meta(items)},
    )


# ---------------------------------------------------------------------------
# rewards
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/rewards", include_in_schema=False)
async def list_rewards(frame_id: int, request: Request,
                       redeemed_at_min: Optional[str] = None,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_rewards.list_rewards(request, redeemed_at_min=redeemed_at_min,
                                         frame=frame, session=session)


@router.get("/frames/{frame_id}/reward_points", include_in_schema=False)
async def list_reward_points(frame_id: int, request: Request,
                             principal: MobilePrincipal = Depends(current_user),
                             session: AsyncSession = Depends(get_session)):
    """
    Balances. Note this one is a **bare array**, not a JSON:API document —
    upstream's own shape on `/hq`, and the capture returned an empty collection
    here so there is no evidence the phone's differs.
    """
    frame = await _frame(frame_id, principal, session)
    return await hq_rewards.list_reward_points(request, frame=frame,
                                               session=session)


# ---------------------------------------------------------------------------
# calendar
# ---------------------------------------------------------------------------

def _window_from_dates(date_min: Optional[str], date_max: Optional[str],
                       timezone: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """
    Translate the phone's calendar window into the frame's `after`/`before`.

    The two clients ask for the same thing in different words. The frame sends
    `after`/`before` as instants; the phone sends

        calendar_events?date_min=2026-08-16&date_max=2026-08-22&timezone=America/New_York

    -- plain calendar dates (`DateTime.toISODate()`) plus the zone they are
    meant in. Reading `date_min` as an instant would be wrong by the UTC
    offset, which is enough to drop a midnight all-day event into the previous
    day; reading it as a date in `timezone` is what the phone means.

    Until this existed the two names simply missed each other: `date_min` was
    not a parameter, so every request fell through to the default
    now-30d..now+400d window. The current month happened to sit inside it, so
    the calendar looked right while every month outside that span rendered
    empty -- the app was asking the right question and being answered about a
    different year.

    Both ends get a day of slack, and the window is the one place it is safe
    to be generous: the app filters to the range it is drawing, so a few extra
    occurrences cost a little bandwidth, while one missing occurrence is a
    blank space on somebody's calendar.

    The slack is not padding for its own sake. An all-day event is stored at
    midnight *UTC*, and a window that starts at midnight in `America/New_York`
    starts at 04:00 UTC -- four hours later. Overlap saves most of them
    (`ends_at` is the next midnight, which is inside the window), but an event
    with no `ends_at` is treated as instantaneous, so an all-day event on the
    first day of the range would land just before the window and vanish. 58 of
    this household's 273 occurrences have a null `ends_at`. A day either side
    covers that and every real UTC offset besides.
    """
    zone = calendar_svc.zone_for(timezone)

    def at(value: Optional[str], days: int) -> Optional[str]:
        if not value:
            return None
        try:
            day = dt.date.fromisoformat(value.strip())
        except ValueError:
            # Not a plain date -- either already an instant, or garbage. Hand
            # it on untouched; `after`/`before` parse the first and reject the
            # second with a message that names the field. Note this must test
            # the *whole* string: truncating to ten characters would silently
            # read `2026-08-16T12:00:00Z` as the day and throw the time away.
            return value
        return dt.datetime.combine(
            day + dt.timedelta(days=days), dt.time.min,
            tzinfo=zone).astimezone(dt.timezone.utc).isoformat()

    #: `date_max` names the last day the app is drawing, so its own day has to
    #: be inside the window before the slack is added at all: +2, not +1.
    return at(date_min, -1), at(date_max, 2)


@router.get("/frames/{frame_id}/calendar_events", include_in_schema=False)
async def list_calendar_events(frame_id: int, request: Request,
                               after: Optional[str] = None,
                               before: Optional[str] = None,
                               date_min: Optional[str] = None,
                               date_max: Optional[str] = None,
                               timezone: Optional[str] = None,
                               include: Optional[str] = None,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    from_dates = _window_from_dates(date_min, date_max, timezone)
    # `after`/`before` win if both spellings arrive, so nothing that already
    # worked changes shape.
    after = after or from_dates[0]
    before = before or from_dates[1]
    # The phone is captured receiving local time with an offset where the
    # frame receives `Z` — and for an all-day event the difference is a whole
    # day, not a formatting nicety. `timezone` is the phone's own; without it,
    # the frame's.
    return await hq_calendar.events_in_window(
        request, Response(), after=after, before=before, include=include,
        frame=frame, session=session,
        zone=calendar_svc.zone_for(timezone or frame.timezone))


@router.get("/frames/{frame_id}/source_calendars", include_in_schema=False)
async def list_source_calendars(frame_id: int, request: Request,
                                principal: MobilePrincipal = Depends(current_user),
                                session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return conditional(
        await hq_source_calendars.list_source_calendars(frame=frame,
                                                        session=session),
        request)


# ---------------------------------------------------------------------------
# meals
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/meals/categories", include_in_schema=False)
async def list_meal_categories(frame_id: int, request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.list_meal_categories(request, frame=frame,
                                               session=session)


@router.get("/frames/{frame_id}/meals/recipes", include_in_schema=False)
async def list_recipes(frame_id: int, request: Request,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.list_recipes(request, frame=frame, session=session)


@router.get("/frames/{frame_id}/meals/sittings", include_in_schema=False)
async def list_sittings(frame_id: int, request: Request,
                        date_min: Optional[str] = None,
                        date_max: Optional[str] = None,
                        include: Optional[str] = None,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """`instances` is nested inline on each sitting rather than a second call."""
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.list_sittings(request, date_min=date_min,
                                        date_max=date_max, include=include,
                                        frame=frame, session=session)


# ---------------------------------------------------------------------------
# photos
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/albums", include_in_schema=False)
async def list_albums(frame_id: int, request: Request,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return conditional(
        await hq_photos.list_albums(frame.name, frame=frame, session=session),
        request)


@router.get("/frames/{frame_id}/albums/{album_id}", include_in_schema=False)
async def show_album(frame_id: int, album_id: int, request: Request,
                     principal: MobilePrincipal = Depends(current_user),
                     session: AsyncSession = Depends(get_session)):
    """
    One album. Opening it, and the screen that adds photos to it, both ask.

    Built by narrowing the collection rather than by a second serializer:
    `photos_count`, `videos_count` and `thumbnails` are all computed from the
    household's assets, and a second implementation of that arithmetic is a
    second thing to get wrong.
    """
    frame = await _frame(frame_id, principal, session)
    doc = await hq_photos.list_albums(frame.name, frame=frame, session=session)
    mine = next((a for a in doc.get("data", [])
                 if str(a.get("id")) == str(album_id)), None)
    if mine is None:
        raise not_found("Album not found.")
    return conditional(document(mine), request)


@router.get("/frames/{frame_id}/albums/{album_id}/messages",
            include_in_schema=False)
async def list_album_messages(frame_id: int, album_id: int, request: Request,
                              principal: MobilePrincipal = Depends(current_user),
                              session: AsyncSession = Depends(get_session)):
    """
    The photos in one album — what opening an album on the Photos tab asks for.

    Same rows and the same hidden-album filter as `/messages`, narrowed to the
    ones carrying this album id. `album_ids` is a comma-joined string on the
    row, so the match is on the split list rather than on `LIKE`: album 1 must
    not match album 11.
    """
    frame = await _frame(frame_id, principal, session)
    await hq_messages.ensure_ingested(session, frame.household_id)
    rows = await hq_messages.visible_messages(session, frame.household_id)
    origin = origin_of(request)
    wanted = str(album_id)
    data = [message_resource(m, origin=origin, sender_id=principal.user.id)
            for m in rows
            if wanted in [x for x in (m.album_ids or "").split(",") if x]]
    version = await hq_messages.household_version(session, frame.household_id)
    return conditional(document(data, meta={
        "has_next": False,
        "next_sync_token": version,
        "next_page_token": None,
        "current_page_token": None,
        "plus_gated_content": False,
    }), request)


@router.get("/frames/{frame_id}/messages/{message_id}/comments",
            include_in_schema=False)
async def message_comments(frame_id: int, message_id: int, request: Request,
                           principal: MobilePrincipal = Depends(current_user),
                           session: AsyncSession = Depends(get_session)):
    """
    Comments on a photo. There are none and there is nowhere to put one — this
    server has no comment model — but the photo detail screen asks on open, and
    a 501 there is an error where the truth is "nobody has said anything".

    `all_likes` next door already answers this way.
    """
    await _frame(frame_id, principal, session)
    return conditional(document([], meta={"has_next": False,
                                          "next_page_token": None}), request)


@router.get("/frames/{frame_id}/messages", include_in_schema=False)
async def list_messages(frame_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """
    Photos, in the phone app's shape.

    Not a delegation: `/hq/messages` answers with `message_state` resources
    carrying `album_ids` and `caption`, and the phone reads `message` resources
    carrying `sender_id`, `thumbnail_url` and `updated_at`. Same rows, different
    contract.

    `sender_id` is the signed-in user: every asset on this server arrives
    through the media folder or Magic Import rather than from a named sender,
    so attributing them to anyone else would be inventing a fact. The `meta`
    keys are the captured ones, all five of which appear in the app bundle.
    """
    frame = await _frame(frame_id, principal, session)
    # The phone polls this as constantly as the frame polls `/hq/messages`, so
    # it gets the same drop-folder scan: a photo copied in appears on the next
    # poll rather than waiting for whichever client happens to ask first.
    await hq_messages.ensure_ingested(session, frame.household_id)
    rows = await hq_messages.visible_messages(session, frame.household_id)
    version = await hq_messages.household_version(session, frame.household_id)
    origin = origin_of(request)
    data = [message_resource(m, origin=origin, sender_id=principal.user.id)
            for m in rows]
    return conditional(document(data, meta={
        "has_next": False,
        "next_sync_token": version,
        "next_page_token": None,
        "current_page_token": None,
        # An **object**, not a boolean: the app reads
        # `meta.plus_gated_content.messages` and `.captions` off the document,
        # and `meta.plus_gated_content.message` and `.caption` -- singular --
        # off each item. A boolean here, and a missing per-item `meta`, took the
        # Photos screen down with "Cannot read property 'plus_gated_content' of
        # undefined" and left it blank.
        #
        # Captured 2026-08-21 by replaying the app's own request
        # (`?page_token=__START__`) against upstream; the plain unpaginated call
        # this was originally modelled on does not carry the per-item `meta` at
        # all, which is why the shape looked simpler than it is.
        #
        # False throughout: nothing here is withheld behind a paywall, and every
        # asset we hold is served to everyone in the household.
        "plus_gated_content": {"messages": False, "captions": False},
    }), request)


# ---------------------------------------------------------------------------
# notification settings
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/event_notification_settings",
            include_in_schema=False)
async def event_notification_settings(
        frame_id: int, request: Request,
        principal: MobilePrincipal = Depends(current_user),
        session: AsyncSession = Depends(get_session)):
    """
    Four attributes of its own — **not** the whole frame.

    `/hq` answers this path with `frame_resource`, which is a device contract
    (`frames.get_event_notification_settings` explains why: the client treats
    every frame sub-resource as a full device refresh). Sending that here would
    put the panel's display settings on the phone's notification screen.
    """
    frame = await _frame(frame_id, principal, session)
    return conditional(
        document(event_notification_settings_resource(frame)), request)


@router.get("/frames/{frame_id}/task_notification_settings",
            include_in_schema=False)
async def task_notification_settings(
        frame_id: int, request: Request,
        principal: MobilePrincipal = Depends(current_user),
        session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return conditional(
        document(task_notification_settings_resource(frame)), request)


# ===========================================================================
# Writes, and the reads the capture missed.
#
# Everything below was established by asking the real service directly rather
# than by watching the app — see `reference/MOBILE-API-WRITES.md` for the
# method and the measurements. That is a weaker claim than the capture and is
# worth remembering: it proves what the server *accepts*, not what the app
# *sends*.
# ===========================================================================

# ---------------------------------------------------------------------------
# chores
# ---------------------------------------------------------------------------

@router.patch("/frames/{frame_id}/chores/{chore_id}", include_in_schema=False)
async def update_chore(frame_id: int, chore_id: str, request: Request,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    """
    Edit a chore.

    `meta` carries `reward_points` **only** — the captured *completion*
    response carries `milestones_achieved` alongside it, and a plain edit does
    not. Measured, and reproduced rather than tidied into one shape.
    """
    frame = await _frame(frame_id, principal, session)
    result = as_mobile_statuses(
        await hq_chores.update_chore(chore_id, request, frame=frame,
                                     session=session))
    result["meta"] = {"reward_points": await _balance_of(result, frame, session)}
    return result


@router.put("/frames/{frame_id}/chores/{chore_id}", include_in_schema=False)
async def replace_chore(frame_id: int, chore_id: str, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """PUT and PATCH are the same operation here, as they are on `/hq`."""
    return await update_chore(frame_id, chore_id, request, principal, session)


async def _balance_of(document_: dict, frame: Frame,
                      session: AsyncSession) -> int:
    """The star balance of whoever owns the chore in `document_`."""
    data = document_.get("data")
    if isinstance(data, list):
        data = data[0] if data else {}
    owner = ((data or {}).get("relationships", {})
             .get("category", {}).get("data") or {}).get("id")
    if owner is None:
        return 0
    return await rewards_svc.balance(session, frame.household_id, int(owner))


@router.get("/frames/{frame_id}/chores/search", include_in_schema=False)
async def search_chores(frame_id: int, search_query: str = "",
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """
    **The parameter is `search_query`, not `q`.** `/hq` spells it `q`, and the
    real service answers a bare call with
    `{"errors":{"search_query":["can't be blank"]}}` — which is how the name was
    established rather than guessed.
    """
    frame = await _frame(frame_id, principal, session)
    return as_mobile_statuses(
        await hq_chores.search_chores(q=search_query, frame=frame,
                                      session=session))


# ---------------------------------------------------------------------------
# task box
# ---------------------------------------------------------------------------

@router.post("/frames/{frame_id}/task_box/items", include_in_schema=False)
async def create_task_box_item(frame_id: int, request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    """
    Save a task template. Flat body; `summary` is the only required field.

    This is the write `reference/MOBILE-API.md` recorded as uncaptured. It
    exists, it answers 200, and its JSON:API type really is `task_box_item`.
    """
    frame = await _frame(frame_id, principal, session)
    body = await parse_body(request)
    summary = str(body.get("summary") or "").strip()
    if not summary:
        raise HTTPException(422, detail={"errors": ["Summary is required."]})
    row = TaskBoxItem(
        household_id=frame.household_id,
        summary=summary,
        emoji_icon=body.get("emoji_icon"),
        routine=bool(body.get("routine", False)),
        reward_points=body.get("reward_points"),
        position=await _next_task_box_position(session, frame.household_id),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return document(task_box_item_resource(row))


async def _next_task_box_position(session: AsyncSession,
                                  household_id: int) -> int:
    return (await session.execute(
        select(func.coalesce(func.max(TaskBoxItem.position), -1) + 1)
        .where(TaskBoxItem.household_id == household_id)
    )).scalar_one()


@router.delete("/frames/{frame_id}/task_box/items/{item_id}",
               status_code=204, include_in_schema=False)
async def delete_task_box_item(frame_id: int, item_id: int,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    """**204**, with no body — the one endpoint on this surface that answers so."""
    frame = await _frame(frame_id, principal, session)
    row = await session.get(TaskBoxItem, item_id)
    if row is None or row.household_id != frame.household_id:
        raise not_found("Task box item not found.")
    await session.delete(row)
    await session.commit()
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# lists
# ---------------------------------------------------------------------------

@router.patch("/frames/{frame_id}/lists/{list_id}/list_items/{item_id}",
              include_in_schema=False)
async def update_list_item(frame_id: int, list_id: int, item_id: int,
                           request: Request,
                           principal: MobilePrincipal = Depends(current_user),
                           session: AsyncSession = Depends(get_session)):
    """
    Check an item off, rename it, or move it between sections.

    **`status` is `"completed"` here, not `"complete"`.** The chore endpoint on
    this same API wants the opposite spelling, and sending a list item
    `"complete"` is a 500 on the real service. `services.lists.update_item`
    already accepts exactly `pending`/`completed`, so nothing is remapped —
    which is the point: only chores need the mapping, and only chores have it.

    The body is flat. A `{"list_item": {...}}` wrapper is accepted and ignored
    upstream; `_body` unwraps it, which is strictly kinder and cannot break a
    client that never sends one.
    """
    frame = await _frame(frame_id, principal, session)
    result = await hq_lists.update_item_nested(frame.name, list_id, item_id,
                                               request, frame=frame,
                                               session=session)
    await refresh.list_changed(refresh.LIST_ITEM_UPDATED, list_id, item_id)
    return result


@router.put("/frames/{frame_id}/lists/{list_id}/list_items/{item_id}",
            include_in_schema=False)
async def replace_list_item(frame_id: int, list_id: int, item_id: int,
                            request: Request,
                            principal: MobilePrincipal = Depends(current_user),
                            session: AsyncSession = Depends(get_session)):
    return await update_list_item(frame_id, list_id, item_id, request,
                                  principal, session)


@router.delete("/frames/{frame_id}/lists/{list_id}/list_items/{item_id}",
               include_in_schema=False)
async def delete_list_item(frame_id: int, list_id: int, item_id: int,
                           principal: MobilePrincipal = Depends(current_user),
                           session: AsyncSession = Depends(get_session)):
    """
    Delete one item, answering with **the item that was deleted**.

    `reference/MOBILE-API.md` says deletion here is bulk-only and that no
    single-item DELETE exists. That is true of what the app was observed to
    send and false of the service, which routes this and returns the deleted
    `list_item` — where `/hq`'s equivalent returns an empty document. Serialised
    before the delete, because afterwards there is nothing left to serialise.
    """
    frame = await _frame(frame_id, principal, session)
    try:
        item = await lists_svc.owned_item(session, frame.household_id, item_id)
    except lists_svc.ListNotFound:
        raise not_found("List item not found.")
    if item.list_id != list_id:
        raise not_found("List item not found.")

    doc = document(list_item_resource(item))
    await lists_svc.delete_item(session, item)
    await refresh.list_changed(refresh.LIST_ITEM_DELETED, list_id, item_id)
    return doc


@router.patch("/frames/{frame_id}/lists/{list_id}", include_in_schema=False)
async def update_list(frame_id: int, list_id: int, request: Request,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    result = await hq_lists.update_list(frame.name, list_id, request,
                                        frame=frame, session=session)
    await refresh.list_changed(refresh.LIST_UPDATED, list_id)
    return result


# ---------------------------------------------------------------------------
# profiles
# ---------------------------------------------------------------------------

@router.patch("/frames/{frame_id}/categories/{category_id}",
              include_in_schema=False)
async def update_category(frame_id: int, category_id: int, request: Request,
                          principal: MobilePrincipal = Depends(current_user),
                          session: AsyncSession = Depends(get_session)):
    """Answers with type `category_detail`, where the collection sends `category`."""
    frame = await _frame(frame_id, principal, session)
    return retype(
        await hq_categories.update_category(category_id, request, frame=frame,
                                            session=session),
        "category_detail")


# ---------------------------------------------------------------------------
# calendar
# ---------------------------------------------------------------------------

@router.post("/frames/{frame_id}/calendar_events", include_in_schema=False)
async def create_calendar_event(frame_id: int, request: Request,
                                principal: MobilePrincipal = Depends(current_user),
                                session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_calendar.create_calendar_event(request, frame=frame,
                                                   session=session)


@router.patch("/frames/{frame_id}/calendar_events/{event_id}",
              include_in_schema=False)
async def update_calendar_event(frame_id: int, event_id: str, request: Request,
                                principal: MobilePrincipal = Depends(current_user),
                                session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_calendar.update_calendar_event(event_id, request,
                                                   frame=frame, session=session)


@router.put("/frames/{frame_id}/calendar_events/{event_id}",
            include_in_schema=False)
async def replace_calendar_event(frame_id: int, event_id: str, request: Request,
                                 principal: MobilePrincipal = Depends(current_user),
                                 session: AsyncSession = Depends(get_session)):
    return await update_calendar_event(frame_id, event_id, request, principal,
                                       session)


@router.delete("/frames/{frame_id}/calendar_events/{event_id}",
               include_in_schema=False)
async def delete_calendar_event(frame_id: int, event_id: str, request: Request,
                                principal: MobilePrincipal = Depends(current_user),
                                session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_calendar.delete_calendar_event(event_id, request,
                                                   frame=frame, session=session)


@router.get("/frames/{frame_id}/calendar_events/search", include_in_schema=False)
async def search_calendar_events(frame_id: int, search_query: str = "",
                                 principal: MobilePrincipal = Depends(current_user),
                                 session: AsyncSession = Depends(get_session)):
    """
    Substring match over summary, description and location.

    No `/hq` equivalent to delegate to — the frame has no calendar search — so
    this is the one genuinely new read here. Concrete rows only, never expanded
    occurrences: a recurring series would otherwise return the same event once
    per future date, which is the rule `chores.search_chores` already follows.
    """
    frame = await _frame(frame_id, principal, session)
    term = (search_query or "").strip()
    if not term:
        return document([], included=[], meta={"query": search_query, "total": 0})

    needle = f"%{term.lower()}%"
    rows = (await session.execute(
        select(CalendarEvent)
        .where(CalendarEvent.household_id == frame.household_id,
               CalendarEvent.master_id.is_(None),
               or_(func.lower(CalendarEvent.summary).like(needle),
                   func.lower(func.coalesce(CalendarEvent.description, "")).like(needle),
                   func.lower(func.coalesce(CalendarEvent.location, "")).like(needle)))
        .order_by(CalendarEvent.starts_at, CalendarEvent.id)
    )).scalars().all()

    cats = await hq_calendar.category_ids_for([e.id for e in rows], session)
    data = [hq_calendar.instance_resource(e, e, None, hq_calendar.aware(e.starts_at),
                                          hq_calendar.aware(e.ends_at), cats)
            for e in rows]
    used = {int(c["id"]) for item in data
            for c in item["relationships"]["categories"]["data"]}
    included = await hq_calendar.included_categories(used, frame, session)
    return document(data, included=included,
                    meta={"query": term, "total": len(data)})


@router.get("/frames/{frame_id}/calendar_events/countdowns",
            include_in_schema=False)
async def list_countdowns(frame_id: int, request: Request,
                          timezone: Optional[str] = None,
                          include: Optional[str] = None,
                          principal: MobilePrincipal = Depends(current_user),
                          session: AsyncSession = Depends(get_session)):
    """
    **`timezone` is required.** A bare call answers
    `422 {"errors":["Timezone is required."]}` on the real service, so the
    requirement is reproduced rather than quietly defaulted — a countdown
    rendered in the wrong zone is off by a day at exactly the moment it matters.
    """
    frame = await _frame(frame_id, principal, session)
    if not timezone:
        raise HTTPException(422, detail={"errors": ["Timezone is required."]})
    return await hq_countdowns.list_countdowns(request, include=include,
                                               timezone=timezone, frame=frame,
                                               session=session)


# ---------------------------------------------------------------------------
# rewards
# ---------------------------------------------------------------------------

@router.post("/frames/{frame_id}/rewards", status_code=201,
             include_in_schema=False)
async def create_reward(frame_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """
    **201**, where every other create on this surface answers 200. Measured.

    `category_ids` is required — the real service answers
    `422 {"errors":["Category ids is required."]}` without it, because a reward
    belongs to somebody. The list is accepted as `category_ids` (the phone's
    spelling) or `category_id` (the frame's), and only the first is used: a
    `Reward` row carries one owner.

    Not gated on `device_can_edit_rewards`. That flag asks whether the *panel*
    may author rewards, and the answer is normally no precisely because
    authoring belongs in the phone app (#114) — see `rewards.create_reward_for`.
    """
    frame = await _frame(frame_id, principal, session)
    body = await parse_body(request)
    ids = body.get("category_ids")
    if isinstance(ids, list) and ids:
        body["category_id"] = ids[0]
    elif body.get("category_id") is None:
        raise HTTPException(422, detail={"errors": ["Category ids is required."]})
    return await hq_rewards.create_reward_for(frame, body, session)


@router.patch("/frames/{frame_id}/rewards/{reward_id}", include_in_schema=False)
async def update_reward(frame_id: int, reward_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_rewards.update_reward_for(reward_id, frame,
                                              await parse_body(request), session)


@router.delete("/frames/{frame_id}/rewards/{reward_id}", include_in_schema=False)
async def delete_reward(frame_id: int, reward_id: int,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_rewards.delete_reward_for(reward_id, frame, session)


@router.post("/frames/{frame_id}/rewards/{reward_id}/redeem",
             include_in_schema=False)
async def redeem_reward(frame_id: int, reward_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """
    Spend stars.

    **The request body is the one thing here that is not measured.** The route
    exists — the real service answers 400 to an empty body rather than 404 —
    but what it wants was never established, so this accepts `/hq`'s contract
    (`category_id`, defaulting to the reward's own owner). Tighten it when
    somebody captures a real redemption from the app.
    """
    frame = await _frame(frame_id, principal, session)
    return await hq_rewards.redeem_reward(reward_id, request, frame=frame,
                                          session=session)


# ---------------------------------------------------------------------------
# meals
# ---------------------------------------------------------------------------

@router.post("/frames/{frame_id}/meals/sittings", include_in_schema=False)
async def create_sitting(frame_id: int, request: Request,
                         principal: MobilePrincipal = Depends(current_user),
                         session: AsyncSession = Depends(get_session)):
    """`meal_category_id` is required — the real service says so in as many words."""
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.create_sitting(request, frame=frame, session=session)


@router.get("/frames/{frame_id}/meals/sittings/{sitting_id}/instances",
            include_in_schema=False)
async def sitting_instances(frame_id: int, sitting_id: int, request: Request,
                            date_min: Optional[str] = None,
                            date_max: Optional[str] = None,
                            include: Optional[str] = None,
                            principal: MobilePrincipal = Depends(current_user),
                            session: AsyncSession = Depends(get_session)):
    """
    One sitting's occurrences.

    The list endpoint nests `instances` on each sitting, so this looked like a
    call nothing would make -- but opening a planned meal to edit it asks for
    exactly this, and got a 501. Found by opening all 226 of the app's routes
    rather than the ten a tab reaches.

    `/hq` has had the handler all along; only the delegation was missing.
    """
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.sitting_instances(
        sitting_id, request, date_min=date_min, date_max=date_max,
        include=include, frame=frame, session=session)


@router.delete("/frames/{frame_id}/meals/sittings/{sitting_id}/instances/{date}",
               include_in_schema=False)
async def delete_sitting_instance(frame_id: int, sitting_id: int, date: str,
                                  request: Request,
                                  principal: MobilePrincipal = Depends(current_user),
                                  session: AsyncSession = Depends(get_session)):
    """
    **By instance, never by id.** `DELETE …/meals/sittings/{id}` has no route on
    the phone's API — measured — which is the same shape `/hq` uses.
    """
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.delete_sitting_instance(sitting_id, date, request,
                                                  frame=frame, session=session)


# ---------------------------------------------------------------------------
# frame and device settings
# ---------------------------------------------------------------------------

@router.patch("/frames/{frame_id}", include_in_schema=False)
async def update_frame(frame_id: int, request: Request,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    """
    Change a frame's settings.

    Note the two things measured here. The response type is
    `approved_viewer_frame`, not the `frame` the collection sends. And
    `PUT /api/frames/{f}/settings` — the `/hq` spelling — has **no route** on
    this surface, so it is not offered.
    """
    frame = await _frame(frame_id, principal, session)
    await hq_frames._apply(request, frame, session)
    household = await session.get(Household, frame.household_id)
    return retype(
        document(mobile_frame_resource(frame, household, device_ids=[frame.id],
                                       user_id=principal.user.id)),
        "approved_viewer_frame")


@router.patch("/frames/{frame_id}/devices/{device_id}", include_in_schema=False)
async def update_device(frame_id: int, device_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """
    A `Frame` row *is* the device here, so the ids are the same and a device
    write is a frame write — see `serializers_mobile.device_resource`.
    """
    frame = await _frame(frame_id, principal, session)
    if device_id != frame.id:
        raise not_found("Device not found.")
    await hq_frames._apply(request, frame, session)
    return document(device_resource(frame))


# ---------------------------------------------------------------------------
# household config, and the account-level alias
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/household_config", include_in_schema=False)
async def household_config(frame_id: int,
                           principal: MobilePrincipal = Depends(current_user),
                           session: AsyncSession = Depends(get_session)):
    """Same two attributes `/hq` answers with, and the same household id."""
    frame = await _frame(frame_id, principal, session)
    return await hq_frames.household_config(frame.name, frame=frame,
                                            session=session)


@router.patch("/frames/{frame_id}/household_config", include_in_schema=False)
async def patch_household_config(frame_id: int, request: Request,
                                 principal: MobilePrincipal = Depends(current_user),
                                 session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_frames.patch_household_config(frame.name, request,
                                                  frame=frame, session=session)


# ---------------------------------------------------------------------------
# features we have no domain for
#
# Routed on the real service and answered with an empty collection (or null) on
# an account that has none — which is every account here, because none of these
# subsystems exists in skylight-local. Serving the empty answer is not a stub:
# it is the true one, and it keeps the app's screens from erroring where they
# would otherwise hit the `/api` guard and read a 501 as a broken session.
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/month_in_review", include_in_schema=False)
async def month_in_review(frame_id: int, request: Request,
                          principal: MobilePrincipal = Depends(current_user),
                          session: AsyncSession = Depends(get_session)):
    """`data: null` — what the real service answers for a month with none."""
    await _frame(frame_id, principal, session)
    return conditional(document(None), request)


@router.get("/frames/{frame_id}/nudges", include_in_schema=False)
async def nudges(frame_id: int, request: Request,
                 after: Optional[str] = None, before: Optional[str] = None,
                 principal: MobilePrincipal = Depends(current_user),
                 session: AsyncSession = Depends(get_session)):
    """Both `after` and `before` are required; the real service 422s without each."""
    await _frame(frame_id, principal, session)
    if not after:
        raise HTTPException(422, detail={"errors": ["After is required."]})
    if not before:
        raise HTTPException(422, detail={"errors": ["Before is required."]})
    return conditional(document([]), request)


@router.get("/frames/{frame_id}/auto_creation_intents", include_in_schema=False)
async def auto_creation_intents(frame_id: int, request: Request,
                                principal: MobilePrincipal = Depends(current_user),
                                session: AsyncSession = Depends(get_session)):
    await _frame(frame_id, principal, session)
    return conditional(document([]), request)


@router.get("/frames/{frame_id}/webcal_accounts", include_in_schema=False)
async def webcal_accounts(frame_id: int, request: Request,
                          principal: MobilePrincipal = Depends(current_user),
                          session: AsyncSession = Depends(get_session)):
    await _frame(frame_id, principal, session)
    return conditional(document([]), request)
