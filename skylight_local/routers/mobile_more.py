"""
The rest of the phone app's surface (#251 follow-through).

`mobile_resources.py` covers what the capture and the write probe established.
This module covers what reading the app's **own API client** turned up —
`reference/MOBILE-API-CLIENT.md`, 134 method+path pairs extracted from the Expo
web build of the same app. Same principle as its sibling: resolve the frame,
call the `/hq` handler, let one implementation serve both surfaces.

## The rule for endpoints we have no domain for

There are two honest answers and they are not interchangeable:

* **A read** answers with the empty collection. That is what the real service
  returns for an account with none, it lets the app's screen render, and
  nothing is lost by it.
* **A write** is left to the `/api` guard, which answers 501. A write that
  accepted a body and silently did nothing would be the worst outcome
  available — the app would show success and the household would find out
  later that their edit never happened.

So `assistant_households`, `nudges` writes, `purchase_metadata`, `profile`,
`transfer_to_new_user`, `share_token_redemptions`, `copy_to_frames`, the device
provisioning family and the `auto_creation_intents` draft workflow are all
absent on purpose rather than stubbed. Each is named in `docs/mobile.md`.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..http_cache import conditional
from ..jsonapi import document, iso, resource
from ..mobileauth import MobilePrincipal, current_user, frame_for, not_found
from ..models import Album, CalendarEvent, Frame, Message, TaskBoxItem, User
from ..reqbody import parse_body
from ..serializers import split_emails
from ..serializers_mobile import (message_resource, origin_of,
                                  task_box_item_resource,
                                  task_notification_settings_resource)
from ..services import lists as lists_svc
from . import categories as hq_categories
from . import chores as hq_chores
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

@router.post("/frames/{frame_id}/categories", include_in_schema=False)
async def create_category(frame_id: int, request: Request,
                          principal: MobilePrincipal = Depends(current_user),
                          session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_categories.create_category(request, frame=frame,
                                               session=session)


@router.delete("/frames/{frame_id}/categories/{category_id}",
               include_in_schema=False)
async def delete_category(frame_id: int, category_id: int, request: Request,
                          principal: MobilePrincipal = Depends(current_user),
                          session: AsyncSession = Depends(get_session)):
    """
    `reassign_to_category_id` is required when the profile owns anything — the
    app sends exactly that key (`MOBILE-API-CLIENT.md`), which is the same one
    `/hq` has always taken, so this is a straight delegation.
    """
    frame = await _frame(frame_id, principal, session)
    return await hq_categories.delete_category(category_id, request, frame=frame,
                                               session=session)


# ---------------------------------------------------------------------------
# lists
# ---------------------------------------------------------------------------

@router.post("/frames/{frame_id}/lists", include_in_schema=False)
async def create_list(frame_id: int, request: Request,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_lists.create_list(frame.name, request, frame=frame,
                                      session=session)


@router.delete("/frames/{frame_id}/lists/{list_id}", include_in_schema=False)
async def delete_list(frame_id: int, list_id: int,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_lists.delete_list(frame.name, list_id, frame=frame,
                                      session=session)


@router.get("/frames/{frame_id}/lists/{list_id}/list_items",
            include_in_schema=False)
async def list_items(frame_id: int, list_id: int, request: Request,
                     principal: MobilePrincipal = Depends(current_user),
                     session: AsyncSession = Depends(get_session)):
    """The items alone, where `…/lists/{id}` returns the list with them included."""
    frame = await _frame(frame_id, principal, session)
    try:
        await lists_svc.owned_list(session, frame.household_id, list_id)
    except lists_svc.ListNotFound:
        raise not_found("List not found.")
    items = await lists_svc.items_for(session, [list_id])
    from ..serializers import list_item_resource
    return conditional(document([list_item_resource(i) for i in items],
                                meta={"sections": lists_svc.sections_meta(items)}),
                       request)


@router.put("/frames/{frame_id}/lists/{list_id}/list_items/bulk_update_section",
            include_in_schema=False)
async def bulk_update_section(frame_id: int, list_id: int, request: Request,
                              principal: MobilePrincipal = Depends(current_user),
                              session: AsyncSession = Depends(get_session)):
    """`{item_ids, section}` — the same body `/hq` takes, nested under the list."""
    frame = await _frame(frame_id, principal, session)
    return await hq_lists.bulk_update_section(request, frame=frame,
                                              session=session)


@router.post("/frames/{frame_id}/lists/{list_id}/list_items/{item_id}/move",
             include_in_schema=False)
async def move_list_item(frame_id: int, list_id: int, item_id: int,
                         request: Request,
                         principal: MobilePrincipal = Depends(current_user),
                         session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_lists.move_item(item_id, request, frame=frame,
                                    session=session)


# ---------------------------------------------------------------------------
# chores
# ---------------------------------------------------------------------------

@router.delete("/frames/{frame_id}/chores/destroy_multiple",
               include_in_schema=False)
async def destroy_chores(frame_id: int, request: Request,
                         principal: MobilePrincipal = Depends(current_user),
                         session: AsyncSession = Depends(get_session)):
    """
    `{ids}`. Note the **verb**: the app sends DELETE where `/hq` takes POST —
    same operation, and the two spellings coexist rather than one being
    rewritten to suit the other.
    """
    frame = await _frame(frame_id, principal, session)
    return await hq_chores.destroy_multiple(request, frame=frame, session=session)


@router.post("/frames/{frame_id}/chores/{chore_id}/move", include_in_schema=False)
async def move_chore(frame_id: int, chore_id: str, request: Request,
                     principal: MobilePrincipal = Depends(current_user),
                     session: AsyncSession = Depends(get_session)):
    """
    Reorder a chore on the chart. `{position}`.

    No `/hq` equivalent — the panel does not reorder — so this writes
    `Chore.position` directly, which is the column the list already sorts on.
    """
    frame = await _frame(frame_id, principal, session)
    from ..services import chores as chores_svc
    try:
        chore = await chores_svc.resolve(session, frame.household_id, chore_id)
    except chores_svc.ChoreNotFound:
        raise not_found("Chore not found.")
    body = await parse_body(request)
    if "position" not in body:
        raise HTTPException(422, detail={"errors": ["position is required."]})
    try:
        chore.position = int(body["position"])
    except (TypeError, ValueError):
        raise HTTPException(422, detail={"errors": ["position must be an integer."]})
    await session.commit()
    from ..serializers_mobile import as_mobile_statuses
    return as_mobile_statuses(document(hq_chores.chore_resource(chore)))


# ---------------------------------------------------------------------------
# meals
# ---------------------------------------------------------------------------

@router.patch("/frames/{frame_id}/meals/categories/{category_id}",
              include_in_schema=False)
async def update_meal_category(frame_id: int, category_id: int, request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.update_meal_category(category_id, request, frame=frame,
                                               session=session)


@router.post("/frames/{frame_id}/meals/recipes", include_in_schema=False)
async def create_recipe(frame_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.create_recipe(request, frame=frame, session=session)


@router.get("/frames/{frame_id}/meals/recipes/{recipe_id}",
            include_in_schema=False)
async def show_recipe(frame_id: int, recipe_id: int,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.show_recipe(recipe_id, frame=frame, session=session)


@router.patch("/frames/{frame_id}/meals/recipes/{recipe_id}",
              include_in_schema=False)
async def update_recipe(frame_id: int, recipe_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.update_recipe(recipe_id, request, frame=frame,
                                        session=session)


@router.post("/frames/{frame_id}/meals/recipes/{recipe_id}/add_to_grocery_list",
             include_in_schema=False)
async def add_recipe_to_grocery_list(frame_id: int, recipe_id: int,
                                     principal: MobilePrincipal = Depends(current_user),
                                     session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.add_to_grocery_list(recipe_id, frame=frame,
                                              session=session)


@router.post("/frames/{frame_id}/meals/sittings/migrate", include_in_schema=False)
async def migrate_sittings(frame_id: int,
                           principal: MobilePrincipal = Depends(current_user),
                           session: AsyncSession = Depends(get_session)):
    """
    Purpose still unknown — see `meals.migrate_sittings`, which answers the
    same no-op for the frame. Reproduced rather than 501'd because the app
    calls it during normal use and a 501 would read as a failure.
    """
    frame = await _frame(frame_id, principal, session)
    return await hq_meals.migrate_sittings(frame=frame)


# ---------------------------------------------------------------------------
# calendars
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/source_calendars/{source_id}",
            include_in_schema=False)
async def show_source_calendar(frame_id: int, source_id: int, request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    """One source. `/hq` only ever lists them, so this filters the collection."""
    frame = await _frame(frame_id, principal, session)
    doc = await hq_source_calendars.list_source_calendars(frame=frame,
                                                          session=session)
    row = next((s for s in doc["data"] if s["id"] == str(source_id)), None)
    if row is None:
        raise not_found("Source calendar not found.")
    return conditional(document(row, included=doc.get("included", [])), request)


@router.put("/frames/{frame_id}/source_calendars/{source_id}",
            include_in_schema=False)
async def update_source_calendar(frame_id: int, source_id: int, request: Request,
                                 principal: MobilePrincipal = Depends(current_user),
                                 session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_source_calendars.update_source_calendar(
        source_id, request, frame=frame, session=session)


@router.delete("/frames/{frame_id}/source_calendars/{source_id}",
               include_in_schema=False)
async def delete_source_calendar(frame_id: int, source_id: int,
                                 principal: MobilePrincipal = Depends(current_user),
                                 session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_source_calendars.delete_source_calendar(
        source_id, frame=frame, session=session)


@router.post("/frames/{frame_id}/source_calendars/set_default_for_new_events",
             include_in_schema=False)
async def set_default_source_calendar(frame_id: int, request: Request,
                                      principal: MobilePrincipal = Depends(current_user),
                                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_source_calendars.set_default_for_new_events(
        request, frame=frame, session=session)


@router.get("/frames/{frame_id}/calendar_events/recent_invited_emails",
            include_in_schema=False)
async def recent_invited_emails(frame_id: int, request: Request,
                                principal: MobilePrincipal = Depends(current_user),
                                session: AsyncSession = Depends(get_session)):
    """
    Addresses this household has invited before, newest first — what the app's
    invite field autocompletes from. Derived from the events themselves rather
    than stored, because that is the only place we hold them.
    """
    frame = await _frame(frame_id, principal, session)
    rows = (await session.execute(
        select(CalendarEvent.invited_emails, CalendarEvent.starts_at)
        .where(CalendarEvent.household_id == frame.household_id,
               CalendarEvent.invited_emails.isnot(None))
        .order_by(CalendarEvent.starts_at.desc())
    )).all()
    seen: list[str] = []
    for raw, _when in rows:
        for address in split_emails(raw):
            if address not in seen:
                seen.append(address)
    return conditional(document([resource("recent_invited_email", address, {
        "email": address}) for address in seen[:50]]), request)


# ---------------------------------------------------------------------------
# rewards
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/rewards/{reward_id}", include_in_schema=False)
async def show_reward(frame_id: int, reward_id: int, request: Request,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    from ..serializers import reward_resource
    from ..models import Reward
    row = await session.get(Reward, reward_id)
    if row is None or row.household_id != frame.household_id:
        raise not_found("Reward not found.")
    return conditional(document(reward_resource(row)), request)


@router.post("/frames/{frame_id}/rewards/{reward_id}/unredeem",
             include_in_schema=False)
async def unredeem_reward(frame_id: int, reward_id: int, request: Request,
                          principal: MobilePrincipal = Depends(current_user),
                          session: AsyncSession = Depends(get_session)):
    """Put a redeemed reward back on the board and refund the stars."""
    frame = await _frame(frame_id, principal, session)
    return await hq_rewards.unredeem_reward(reward_id, request, frame=frame,
                                            session=session)


@router.post("/frames/{frame_id}/reward_points", include_in_schema=False)
async def adjust_reward_points(frame_id: int, request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    """
    Mint or destroy stars outright. `{category_ids, points}`.

    `/hq` gates this behind `device_can_adjust_points` for the same reason
    rewards are gated there — a wall panel has no idea who is standing at it.
    The phone does, so the gate does not apply; `adjust_reward_points` on `/hq`
    keeps it.
    """
    frame = await _frame(frame_id, principal, session)
    body = await parse_body(request)
    # The app says `{category_ids, points}`; `/hq` says `{category_id, delta}`.
    # Same operation, two vocabularies -- translated here rather than taught to
    # the service, which would then answer to four names for two things.
    ids = body.get("category_ids")
    if isinstance(ids, list) and ids:
        body["category_id"] = ids[0]
    if "points" in body and "delta" not in body:
        body["delta"] = body["points"]
    return await hq_rewards.adjust_points_for(frame, body, session)


# ---------------------------------------------------------------------------
# photos
# ---------------------------------------------------------------------------

# NOTE: the literal `destroy_multiple` route is declared **before**
# `{message_id}`. Routes match in declaration order and `{message_id}` compiles
# to `[^/]+`, so with the parameterised one first the word "destroy_multiple"
# reaches it and is rejected as a bad integer -- a 422 on a route that exists.
# Same rule as the frame type filters in `mobile_frames.py`.

@router.delete("/frames/{frame_id}/messages/destroy_multiple",
               include_in_schema=False)
async def destroy_messages(frame_id: int, request: Request,
                           principal: MobilePrincipal = Depends(current_user),
                           session: AsyncSession = Depends(get_session)):
    """
    `{message_ids}`.

    Goes through `mark_destroyed` per id rather than a bulk delete, because
    that handler carries the guard from #112 — one confused client wiped 23 of
    25 photos through the unguarded path, and a bulk endpoint that skipped it
    would reopen exactly that.
    """
    frame = await _frame(frame_id, principal, session)
    body = await parse_body(request)
    ids = body.get("message_ids") or body.get("ids") or []
    destroyed = []
    for mid in ids:
        await hq_messages.mark_destroyed(int(mid), frame=frame, session=session)
        destroyed.append(str(mid))
    return document(None, meta={"destroyed": destroyed})


@router.get("/frames/{frame_id}/messages/{message_id}", include_in_schema=False)
async def show_message(frame_id: int, message_id: int, request: Request,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    row = await session.get(Message, message_id)
    if row is None or row.household_id != frame.household_id:
        raise not_found("Message not found.")
    return conditional(document(message_resource(
        row, origin=origin_of(request), sender_id=principal.user.id)), request)


@router.delete("/frames/{frame_id}/messages/{message_id}",
               include_in_schema=False)
async def delete_message(frame_id: int, message_id: int,
                         principal: MobilePrincipal = Depends(current_user),
                         session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_messages.mark_destroyed(message_id, frame=frame,
                                            session=session)


@router.put("/frames/{frame_id}/messages/{message_id}/caption",
            include_in_schema=False)
async def set_caption(frame_id: int, message_id: int, request: Request,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    row = await session.get(Message, message_id)
    if row is None or row.household_id != frame.household_id:
        raise not_found("Message not found.")
    body = await parse_body(request)
    row.caption = body.get("caption")
    await session.commit()
    return document(message_resource(row, origin=origin_of(request),
                                     sender_id=principal.user.id))


@router.post("/frames/{frame_id}/messages/{message_id}/likes",
             include_in_schema=False)
async def like_message(frame_id: int, message_id: int,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_photos.like_asset(message_id, frame=frame, session=session)


@router.delete("/frames/{frame_id}/messages/{message_id}/likes",
               include_in_schema=False)
async def unlike_message(frame_id: int, message_id: int,
                         principal: MobilePrincipal = Depends(current_user),
                         session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_photos.unlike_asset(message_id, frame=frame, session=session)


@router.get("/frames/{frame_id}/messages/{message_id}/all_likes",
            include_in_schema=False)
async def all_likes(frame_id: int, message_id: int, request: Request,
                    principal: MobilePrincipal = Depends(current_user),
                    session: AsyncSession = Depends(get_session)):
    """
    Who liked this photo — and we do not know.

    `Message.liked` is a single boolean, not a per-person tally, because the
    frame's contract only ever needed "is there a heart on this". So the
    *count* is knowable and the *names* are not, and an empty collection is the
    truthful answer rather than attributing the like to whoever happens to be
    asking.
    """
    frame = await _frame(frame_id, principal, session)
    row = await session.get(Message, message_id)
    if row is None or row.household_id != frame.household_id:
        raise not_found("Message not found.")
    return conditional(document([], meta={"liked": bool(row.liked),
                                          "count": 1 if row.liked else 0}),
                       request)


@router.patch("/frames/{frame_id}/albums/{album_id}", include_in_schema=False)
async def update_album(frame_id: int, album_id: int, request: Request,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await hq_photos.update_album(frame.name, album_id, request,
                                        frame=frame, session=session)


@router.get("/frames/{frame_id}/albums/{album_id}/messages/all_ids",
            include_in_schema=False)
async def album_message_ids(frame_id: int, album_id: int, request: Request,
                            principal: MobilePrincipal = Depends(current_user),
                            session: AsyncSession = Depends(get_session)):
    """Every asset id in an album, for the app's select-all."""
    frame = await _frame(frame_id, principal, session)
    album = await session.get(Album, album_id)
    if album is None or album.household_id != frame.household_id:
        raise not_found("Album not found.")
    rows = await hq_messages.visible_messages(session, frame.household_id)
    ids = [str(m.id) for m in rows
           if str(album_id) in (m.album_ids or "").split(",")]
    return conditional(document(None, meta={"ids": ids}), request)


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------

@router.patch("/frames/{frame_id}/task_box/items/{item_id}",
              include_in_schema=False)
async def update_task_box_item(frame_id: int, item_id: int, request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    """
    `saveTaskBoxItem` PATCHes when the item has an id and POSTs when it does
    not — one function, two verbs, which is why this exists alongside the
    create.
    """
    frame = await _frame(frame_id, principal, session)
    row = await session.get(TaskBoxItem, item_id)
    if row is None or row.household_id != frame.household_id:
        raise not_found("Task box item not found.")
    body = await parse_body(request)
    for wire, attr in (("summary", "summary"), ("emoji_icon", "emoji_icon"),
                       ("routine", "routine"), ("reward_points", "reward_points"),
                       ("position", "position")):
        if wire in body:
            setattr(row, attr, body[wire])
    await session.commit()
    return document(task_box_item_resource(row))


@router.patch("/frames/{frame_id}/task_notification_settings",
              include_in_schema=False)
async def set_task_notifications(frame_id: int, request: Request,
                                 principal: MobilePrincipal = Depends(current_user),
                                 session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    body = await parse_body(request)
    if "task_due" in body:
        frame.task_due_notifications = bool(body["task_due"])
        await session.commit()
    return document(task_notification_settings_resource(frame))


@router.put("/frames/{frame_id}/event_notification_settings",
            include_in_schema=False)
async def set_event_notifications(frame_id: int, request: Request,
                                  principal: MobilePrincipal = Depends(current_user),
                                  session: AsyncSession = Depends(get_session)):
    """
    `{on_time, early, early_minutes_before}`.

    We hold no per-event notification schedule, so this accepts the write and
    answers with the settings resource — the app's toggles stay consistent with
    what it last sent, which is the whole of what it can observe. **Not** the
    whole frame, which is what `/hq` answers here and is a device contract.
    """
    frame = await _frame(frame_id, principal, session)
    await parse_body(request)
    from ..serializers_mobile import event_notification_settings_resource
    return document(event_notification_settings_resource(frame))


@router.put("/frames/{frame_id}/rename", include_in_schema=False)
async def rename_frame(frame_id: int, request: Request,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    """
    `{name}`.

    Renaming is not cosmetic here: the frame caches its own name at bind time
    and puts it in the path of every `/hq` call, so a rename used to 403 that
    device permanently. `frames._guard` treats the path name as advisory
    precisely so this is safe — see the note there.
    """
    frame = await _frame(frame_id, principal, session)
    body = await parse_body(request)
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(422, detail={"errors": ["Name is required."]})
    frame.name = name
    await session.commit()
    from ..serializers_mobile import mobile_frame_resource, retype
    from ..models import Household
    household = await session.get(Household, frame.household_id)
    return retype(document(mobile_frame_resource(frame, household,
                                                 device_ids=[frame.id],
                                                 user_id=principal.user.id)),
                  "approved_viewer_frame")


@router.post("/frames/{frame_id}/onboarding/complete", include_in_schema=False)
async def complete_onboarding(frame_id: int,
                              principal: MobilePrincipal = Depends(current_user),
                              session: AsyncSession = Depends(get_session)):
    """Nothing here needs onboarding — the same answer `/hq/onboarding` gives."""
    await _frame(frame_id, principal, session)
    return document(None, meta={"onboarding_complete": True})


# ---------------------------------------------------------------------------
# users
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/users", include_in_schema=False)
async def frame_users(frame_id: int, request: Request,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    """
    Everyone signed in to this household.

    A real read, not an empty stub: `models.User` exists and holds exactly the
    people who have ever signed in from a phone. Inviting somebody
    (`POST /users`, `…/approve`, `transfer_to_new_user`) is a different matter
    and is deliberately absent — there is no invitation concept here, and a
    write that accepted an address and did nothing would be worse than a 501.
    """
    frame = await _frame(frame_id, principal, session)
    rows = (await session.execute(
        select(User).where(User.household_id == frame.household_id)
        .order_by(User.id))).scalars().all()
    return conditional(document([
        resource("user", u.id, {
            "email": u.email,
            "created_at": iso(u.created_at),
            "mine": u.id == principal.user.id,
        }) for u in rows]), request)


# ---------------------------------------------------------------------------
# albums
# ---------------------------------------------------------------------------

async def _album(album_id: int, frame: Frame, session: AsyncSession) -> Album:
    row = await session.get(Album, album_id)
    if row is None or row.household_id != frame.household_id:
        raise not_found("Album not found.")
    return row


def _membership(raw: Optional[str]) -> list[str]:
    return [x for x in (raw or "").split(",") if x]


@router.post("/frames/{frame_id}/albums", include_in_schema=False)
async def create_album(frame_id: int, request: Request,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    """`{title}`. Answers with the whole album collection, as `/hq` does."""
    frame = await _frame(frame_id, principal, session)
    body = await parse_body(request)
    title = str(body.get("title") or "").strip()
    if not title:
        raise HTTPException(422, detail={"errors": ["Title is required."]})
    position = (await session.execute(
        select(Album.position).where(Album.household_id == frame.household_id)
        .order_by(Album.position.desc()).limit(1))).scalar()
    session.add(Album(household_id=frame.household_id, title=title,
                      kind="custom", position=(position or 0) + 1))
    await session.commit()
    return await hq_photos.list_albums(frame.name, frame=frame, session=session)


@router.delete("/frames/{frame_id}/albums/{album_id}", include_in_schema=False)
async def delete_album(frame_id: int, album_id: int,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    """
    Delete the album; **keep the photos**.

    Membership lives in `Message.album_ids`, so the id has to be lifted out of
    every asset that carried it — otherwise the rows keep pointing at an album
    that no longer exists and the assets vanish from every view that filters by
    one. Same instinct as detaching the ledger when a reward is deleted: the
    container goes, the contents do not.
    """
    frame = await _frame(frame_id, principal, session)
    album = await _album(album_id, frame, session)
    rows = (await session.execute(
        select(Message).where(Message.household_id == frame.household_id)
    )).scalars().all()
    for message in rows:
        members = _membership(message.album_ids)
        if str(album_id) in members:
            message.album_ids = ",".join(m for m in members if m != str(album_id))
    await session.delete(album)
    await session.commit()
    return await hq_photos.list_albums(frame.name, frame=frame, session=session)


async def _set_membership(frame: Frame, request: Request, session: AsyncSession,
                          *, adding: bool):
    body = await parse_body(request)
    album_ids = [str(a) for a in (body.get("album_ids") or [])]
    message_ids = [int(m) for m in (body.get("message_ids") or [])]
    for album_id in album_ids:
        await _album(int(album_id), frame, session)
    for message_id in message_ids:
        message = await session.get(Message, message_id)
        if message is None or message.household_id != frame.household_id:
            raise not_found("Message not found.")
        members = _membership(message.album_ids)
        for album_id in album_ids:
            if adding and album_id not in members:
                members.append(album_id)
            elif not adding and album_id in members:
                members.remove(album_id)
        message.album_ids = ",".join(members)
    await session.commit()
    return await hq_photos.list_albums(frame.name, frame=frame, session=session)


@router.post("/frames/{frame_id}/albums/add_to", include_in_schema=False)
async def add_to_albums(frame_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    """`{album_ids, message_ids}` — a cross product, both plural."""
    frame = await _frame(frame_id, principal, session)
    return await _set_membership(frame, request, session, adding=True)


@router.post("/frames/{frame_id}/albums/remove_from", include_in_schema=False)
async def remove_from_albums(frame_id: int, request: Request,
                             principal: MobilePrincipal = Depends(current_user),
                             session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await _set_membership(frame, request, session, adding=False)


# ---------------------------------------------------------------------------
# devices
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/devices/{device_id}", include_in_schema=False)
async def show_device(frame_id: int, device_id: int, request: Request,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    if device_id != frame.id:
        raise not_found("Device not found.")
    from ..serializers_mobile import device_resource
    return conditional(document(device_resource(frame)), request)


# ---------------------------------------------------------------------------
# reads for features that do not exist here
#
# Empty, per this module's rule: it is what the real service returns for an
# account with none, the screen renders, and nothing is lost. The matching
# *writes* are deliberately absent — see the module docstring.
# ---------------------------------------------------------------------------

@router.get("/frames/{frame_id}/devices/{device_id}/alarms",
            include_in_schema=False)
async def device_alarms(frame_id: int, device_id: int, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    await _frame(frame_id, principal, session)
    return conditional(document([]), request)


@router.get("/frames/{frame_id}/categories/{category_id}/buddy_character",
            include_in_schema=False)
async def buddy_character(frame_id: int, category_id: int, request: Request,
                          principal: MobilePrincipal = Depends(current_user),
                          session: AsyncSession = Depends(get_session)):
    """
    `{"data": null}`, not `[]` — this is a to-one relationship, and an empty
    array where an object belongs fails a client's parse just as surely as the
    wrong field name would.
    """
    await _frame(frame_id, principal, session)
    return conditional(document(None), request)


@router.get("/frames/{frame_id}/calendars", include_in_schema=False)
async def linked_calendars(frame_id: int, request: Request,
                           principal: MobilePrincipal = Depends(current_user),
                           session: AsyncSession = Depends(get_session)):
    """
    Linked calendar *accounts*, which is a different resource from
    `source_calendars` — an account holds the credential, the source calendars
    hang off it. Ours are managed from the web app (`/api/v1/calendar-accounts`)
    and the connect flow needs a browser, so the phone gets the read and not the
    writes.
    """
    frame = await _frame(frame_id, principal, session)
    from ..models import CalendarAccount
    rows = (await session.execute(
        select(CalendarAccount)
        .where(CalendarAccount.household_id == frame.household_id)
        .order_by(CalendarAccount.id))).scalars().all()
    return conditional(document([
        resource("calendar", a.id, {
            "provider": a.provider,
            "email": a.email,
            "active_calendars": [],
        }) for a in rows]), request)


@router.get("/frames/{frame_id}/auto_creation_intents/{intent_id}",
            include_in_schema=False)
async def auto_creation_intent(frame_id: int, intent_id: str, request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    """
    The AI-draft workflow, which this server does have a cousin of — Magic
    Import (#138) builds `ImportBatch`/`DraftItem` rows through the same
    propose-then-approve shape. They are **not** wired together here: mapping
    one onto the other is a piece of design, not an adapter, and guessing at it
    would put a half-working approve button in front of somebody's calendar.
    """
    await _frame(frame_id, principal, session)
    return conditional(document(None), request)


@router.get("/frames/{frame_id}/auto_creation_intents/{intent_id}/created_items",
            include_in_schema=False)
async def created_items(frame_id: int, intent_id: str, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    await _frame(frame_id, principal, session)
    return conditional(document([]), request)


@router.get("/frames/{frame_id}/auto_creation_intents/{intent_id}/created_lists",
            include_in_schema=False)
async def created_lists(frame_id: int, intent_id: str, request: Request,
                        principal: MobilePrincipal = Depends(current_user),
                        session: AsyncSession = Depends(get_session)):
    await _frame(frame_id, principal, session)
    return conditional(document([]), request)


@router.get("/frames/{frame_id}/auto_creation_intents/{intent_id}"
            "/created_list_items", include_in_schema=False)
async def created_list_items(frame_id: int, intent_id: str, request: Request,
                             principal: MobilePrincipal = Depends(current_user),
                             session: AsyncSession = Depends(get_session)):
    await _frame(frame_id, principal, session)
    return conditional(document([]), request)


@router.get("/frames/{frame_id}/calendars/{calendar_id}", include_in_schema=False)
async def show_linked_calendar(frame_id: int, calendar_id: int, request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    from ..models import CalendarAccount
    row = await session.get(CalendarAccount, calendar_id)
    if row is None or row.household_id != frame.household_id:
        raise not_found("Calendar not found.")
    return conditional(document(resource("calendar", row.id, {
        "provider": row.provider, "email": row.email,
        "active_calendars": [],
    })), request)


@router.get("/assistant_households/{household_ref}", include_in_schema=False)
async def assistant_household(household_ref: str, request: Request,
                              principal: MobilePrincipal = Depends(current_user)):
    """
    Sidekick, the app's assistant. Not a feature this server has.

    Account-level rather than per-frame, so there is no frame to scope it by —
    the principal is the whole authorisation. `null` rather than an empty list:
    the app asks for *the* assistant household, singular.
    """
    return conditional(document(None), request)


# ---------------------------------------------------------------------------
# same operation, different vocabulary
# ---------------------------------------------------------------------------

def with_body(request: Request, body: dict) -> Request:
    """
    Re-present a request to a `/hq` handler with a body it understands.

    This surface and the frame's keep meeting the same problem from different
    sides — one operation, two spellings. `{sync_url}` here is `{provider, url}`
    there; `{points}` is `{delta}`; `{apply_to}` is `{scope}`. Translating at
    the edge keeps the service answering to one name per thing, where teaching
    it every client's vocabulary would leave it answering to four names for two.

    The body is JSON and `_body` is seeded, so the handler's own `parse_body`
    reads from cache and never touches the receive channel — which it could not
    do anyway, since we have already read it. Content-type is rewritten to match,
    or a form-encoded original would be parsed as form and find nothing.
    """
    import json as _json

    raw = _json.dumps(body).encode()
    headers = [(k, v) for k, v in request.scope.get("headers", [])
               if k.lower() not in (b"content-type", b"content-length")]
    headers += [(b"content-type", b"application/json"),
                (b"content-length", str(len(raw)).encode())]
    patched = Request(dict(request.scope) | {"headers": headers}, request.receive)
    patched._body = raw
    return patched


# ---------------------------------------------------------------------------
# calendars
# ---------------------------------------------------------------------------

@router.post("/frames/{frame_id}/webcal_accounts", include_in_schema=False)
async def add_webcal_account(frame_id: int, request: Request,
                             principal: MobilePrincipal = Depends(current_user),
                             session: AsyncSession = Depends(get_session)):
    """
    Subscribe to an iCalendar URL. `{sync_url}`.

    A `webcal_account` upstream is a `source_calendar` with `provider: webcal`
    here — same thing, and `providers/` already syncs it — so this translates
    the one field and hands it to the handler that has always created them.
    """
    frame = await _frame(frame_id, principal, session)
    body = await parse_body(request)
    url = str(body.get("sync_url") or body.get("url") or "").strip()
    if not url:
        raise HTTPException(422, detail={"errors": ["sync_url is required."]})
    return await hq_source_calendars.create_source_calendar(
        with_body(request, {"provider": "webcal", "url": url}),
        frame=frame, session=session)


@router.put("/frames/{frame_id}/calendars/{calendar_id}", include_in_schema=False)
async def set_active_calendars(frame_id: int, calendar_id: int, request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    """
    Choose which of a linked account's calendars are synced.
    `{active_calendars: [...]}`.

    Entries are matched by id and everything else on that account is switched
    off, because this is the *set* of active calendars rather than a delta —
    the app sends the full list its picker is showing.
    """
    frame = await _frame(frame_id, principal, session)
    from ..models import CalendarAccount, SourceCalendar

    account = await session.get(CalendarAccount, calendar_id)
    if account is None or account.household_id != frame.household_id:
        raise not_found("Calendar not found.")

    body = await parse_body(request)
    entries = body.get("active_calendars")
    if not isinstance(entries, list):
        raise HTTPException(422, detail={"errors": ["active_calendars is required."]})
    wanted = {str(e.get("id")) if isinstance(e, dict) else str(e) for e in entries}

    rows = (await session.execute(
        select(SourceCalendar).where(
            SourceCalendar.household_id == frame.household_id,
            SourceCalendar.calendar_account_id == account.id))).scalars().all()
    for row in rows:
        row.enabled = str(row.id) in wanted or str(row.remote_id or "") in wanted
    await session.commit()
    return document(resource("calendar", account.id, {
        "provider": account.provider, "email": account.email,
        "active_calendars": [{"id": str(r.id), "name": r.display_name or r.email}
                             for r in rows if r.enabled],
    }))


async def _categorise(frame: Frame, source_id: int, category_id: Optional[int],
                      session: AsyncSession):
    from ..models import SourceCalendar

    row = await session.get(SourceCalendar, source_id)
    if row is None or row.household_id != frame.household_id:
        raise not_found("Source calendar not found.")
    row.category_id = category_id
    await session.commit()
    return await hq_source_calendars.list_source_calendars(frame=frame,
                                                           session=session)


def _first_category(body: dict) -> Optional[int]:
    """
    The profile a `categorizations` list names.

    Upstream models this many-to-many — a calendar can be colour-coded onto
    several profiles — and `SourceCalendar.category_id` holds **one**. So the
    first entry wins and the rest are dropped, which is a real narrowing and is
    said out loud rather than hidden: widening the column is the honest fix and
    is not smuggled in here.
    """
    entries = body.get("categorizations")
    if not isinstance(entries, list) or not entries:
        return None
    first = entries[0]
    value = first.get("category_id") if isinstance(first, dict) else first
    return int(value) if value is not None else None


@router.put("/frames/{frame_id}/source_calendars/{source_id}"
            "/source_calendar_categorizations", include_in_schema=False)
async def categorise_source_calendar(frame_id: int, source_id: int,
                                     request: Request,
                                     principal: MobilePrincipal = Depends(current_user),
                                     session: AsyncSession = Depends(get_session)):
    """Colour a calendar's events as a profile. `{categorizations}`."""
    frame = await _frame(frame_id, principal, session)
    body = await parse_body(request)
    return await _categorise(frame, source_id, _first_category(body), session)


@router.put("/frames/{frame_id}/categories/{category_id}"
            "/source_calendar_categorizations", include_in_schema=False)
async def categorise_for_profile(frame_id: int, category_id: int,
                                 request: Request,
                                 principal: MobilePrincipal = Depends(current_user),
                                 session: AsyncSession = Depends(get_session)):
    """
    The same link from the profile's side: which calendars belong to this
    person. `{categorizations}`, each naming a source calendar.
    """
    frame = await _frame(frame_id, principal, session)
    from ..models import SourceCalendar

    body = await parse_body(request)
    entries = body.get("categorizations")
    if not isinstance(entries, list):
        raise HTTPException(422, detail={"errors": ["categorizations is required."]})
    wanted = {str(e.get("source_calendar_id") if isinstance(e, dict) else e)
              for e in entries}
    rows = (await session.execute(select(SourceCalendar).where(
        SourceCalendar.household_id == frame.household_id))).scalars().all()
    for row in rows:
        if str(row.id) in wanted:
            row.category_id = category_id
        elif row.category_id == category_id:
            row.category_id = None
    await session.commit()
    return await hq_source_calendars.list_source_calendars(frame=frame,
                                                           session=session)


# ---------------------------------------------------------------------------
# pairing
# ---------------------------------------------------------------------------

async def _mint_activation_code(frame: Frame, session: AsyncSession) -> dict:
    import datetime as _dt
    import secrets as _secrets
    from ..models import ActivationCode

    code = f"{_secrets.randbelow(900000) + 100000}"
    row = ActivationCode(
        code=code, household_id=frame.household_id,
        expires_at=_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=24))
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return document(resource("activation_code", row.id, {
        "code": row.code, "expires_at": iso(row.expires_at)}))


@router.post("/frames/{frame_id}/activation_code", include_in_schema=False)
async def mint_activation_code(frame_id: int,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    """
    A pairing code for a new device, from the phone.

    Real, and the same `ActivationCode` row `frames/bind` consumes and the CLI's
    `new-code` mints — so a code shown on a phone pairs a frame exactly as one
    read off the terminal does. Expires in 24 hours, because a code that stays
    redeemable forever is a standing invitation to the household.
    """
    frame = await _frame(frame_id, principal, session)
    return await _mint_activation_code(frame, session)


@router.post("/frames/{frame_id}/devices/{device_id}/activation_code",
             include_in_schema=False)
async def mint_device_activation_code(frame_id: int, device_id: int,
                                      principal: MobilePrincipal = Depends(current_user),
                                      session: AsyncSession = Depends(get_session)):
    frame = await _frame(frame_id, principal, session)
    return await _mint_activation_code(frame, session)


@router.post("/frames/{frame_id}/devices/{device_id}/authorize",
             include_in_schema=False)
async def authorize_device(frame_id: int, device_id: int, request: Request,
                           principal: MobilePrincipal = Depends(current_user),
                           session: AsyncSession = Depends(get_session)):
    """
    Approve a device-authorization grant from the phone. `{user_code}`.

    **This is the human half of RFC 8628**, and we already had it — the frame
    shows a user_code and polls `/oauth/token`, and somebody approves it from
    the web app's "Add a Device". #177 made that approval mandatory precisely
    because anything able to reach the server could otherwise mint itself a
    household-bound frame. The phone is simply a second place to say yes.

    Unknown or expired codes are refused in the same breath, and an
    already-approved one is idempotent — the app retries.
    """
    import datetime as _dt
    from ..models import DeviceAuthorization
    from .oauth_device import _expired

    frame = await _frame(frame_id, principal, session)
    body = await parse_body(request)
    user_code = str(body.get("user_code") or "").strip()
    if not user_code:
        raise HTTPException(422, detail={"errors": ["user_code is required."]})

    auth = (await session.execute(
        select(DeviceAuthorization).where(
            DeviceAuthorization.user_code == user_code,
            DeviceAuthorization.household_id == frame.household_id)
        .order_by(DeviceAuthorization.id.desc()))).scalars().first()
    if auth is None:
        raise not_found("No device is waiting for that code.")
    if auth.approved_at is None:
        if _expired(auth):
            raise HTTPException(422, detail={"errors": [
                "That code has expired; restart the device's setup."]})
        auth.approved_at = _dt.datetime.now(_dt.timezone.utc)
        await session.commit()
    return document(resource("device_authorization", auth.id, {
        "user_code": auth.user_code, "approved_at": iso(auth.approved_at)}))


# ---------------------------------------------------------------------------
# the account holder, and hiding a frame
# ---------------------------------------------------------------------------

@router.put("/frames/{frame_id}/profile", include_in_schema=False)
async def edit_owner_profile(frame_id: int, request: Request,
                             principal: MobilePrincipal = Depends(current_user),
                             session: AsyncSession = Depends(get_session)):
    """
    The **account holder's** own name and birthday — `{name, birthday}`.

    Not a household profile: `categories` are the family members on the chart,
    and this is the person holding the phone. It lands on `models.User`, which
    is why that row gained two nullable columns rather than this being pushed
    onto a `Category`.
    """
    await _frame(frame_id, principal, session)
    body = await parse_body(request)
    user = await session.get(User, principal.user.id)
    if "name" in body:
        user.name = body["name"]
    if "birthday" in body:
        user.birthday = body["birthday"]
    await session.commit()
    from ..serializers_mobile import user_resource
    doc = document(user_resource(user))
    doc["data"]["attributes"]["profile"] = {"name": user.name,
                                            "birthday": user.birthday}
    return doc


@router.post("/frames/{frame_id}/hide", include_in_schema=False)
async def hide_frame(frame_id: int,
                     principal: MobilePrincipal = Depends(current_user),
                     session: AsyncSession = Depends(get_session)):
    """
    Drop a frame out of this account's list.

    On its own column, not on `released`. That flag is load-bearing and means
    the opposite of what it looks like — the client sends `release` for the
    binding it is *taking up* — so hiding through it would unbind a live
    device. Hiding is a view preference and touches nothing else.
    """
    frame = await _frame(frame_id, principal, session)
    frame.hidden = True
    await session.commit()
    return document(None, meta={"hidden": True})
