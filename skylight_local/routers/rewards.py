"""
Rewards and the star economy.

Two resources, one invariant: **`reward_points` is a ledger of signed deltas,
never a running total.** Every balance in this module is derived by summing
that ledger, so history stays auditable and awarding (chores) and spending
(redemption) are the same kind of row. Nothing here writes a denormalised
total, and nothing else should either.

Two capabilities are gated, both defaulting off, because the panel is a shared
wall device with no per-user identity — whoever walks past it is "the device":

* `device_can_edit_rewards` — authoring a reward. Upstream this happens in the
  phone app only, so a child can't invent "one hour of TV, 1 star".
* `device_can_adjust_points` — hand-correcting a balance. Separate flag because
  it's a strictly larger power (it mints and destroys stars outright, including
  a sibling's) and "redeem-only" is a real deployment someone may want.

Redeeming is deliberately *not* gated: spending stars you already earned is the
one thing the device is for.
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import current_frame
from ..config import settings
from ..services.household import device_permissions
from ..db import get_session
from ..http_cache import conditional
from ..jsonapi import document
from ..models import Category, Frame, Reward, RewardPoint
from ..serializers import reward_resource
from ..reqbody import parse_body

router = APIRouter(prefix="/hq")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

async def _require_edit_rights(frame: Frame, session: AsyncSession) -> None:
    """
    May *this panel* author a reward?

    Resolved per household now (#114): null falls back to the deployment
    setting, so nothing changes for an install that never sets it. Read through
    `services.household`, never `settings.*` here — one fallback, one place.
    """
    if not (await device_permissions(session, frame.household_id)).can_edit_rewards:
        raise HTTPException(403, detail={"errors": [
            "Rewards are managed in the app; this device may not edit them."]})


async def _require_adjust_rights(frame: Frame, session: AsyncSession) -> None:
    if not (await device_permissions(session,
                                     frame.household_id)).can_adjust_points:
        raise HTTPException(403, detail={"errors": [
            "Star balances are adjusted in the app; this device may not change them."]})


async def _owned_reward(rid: int, frame: Frame, session: AsyncSession) -> Reward:
    r = await session.get(Reward, rid)
    if r is None or r.household_id != frame.household_id:
        raise HTTPException(404, detail={"errors": ["Reward not found."]})
    return r


async def _owned_category(cid: int, frame: Frame, session: AsyncSession) -> Category:
    c = await session.get(Category, cid)
    if c is None or c.household_id != frame.household_id:
        raise HTTPException(404, detail={"errors": ["Category not found."]})
    return c


async def _balance(cid: int, frame: Frame, session: AsyncSession) -> int:
    """Current balance = sum of the ledger. Never read from a stored total."""
    return (await session.execute(
        select(func.coalesce(func.sum(RewardPoint.delta), 0))
        .where(RewardPoint.household_id == frame.household_id,
               RewardPoint.category_id == cid)
    )).scalar_one()


async def _lifetime(cid: int, frame: Frame, session: AsyncSession) -> int:
    """Lifetime earned = sum of the *positive* rows only."""
    return (await session.execute(
        select(func.coalesce(func.sum(RewardPoint.delta), 0))
        .where(RewardPoint.household_id == frame.household_id,
               RewardPoint.category_id == cid,
               RewardPoint.delta > 0)
    )).scalar_one()


async def _points_row(cid: int, frame: Frame, session: AsyncSession) -> dict:
    return {
        "category_id": cid,
        "lifetime_points_earned": await _lifetime(cid, frame, session),
        "current_point_balance": await _balance(cid, frame, session),
    }


def _parse_ts(value: str) -> dt.datetime:
    """Accept `2026-08-01`, `2026-08-01T00:00:00Z` and offset forms alike."""
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = dt.datetime.combine(dt.date.fromisoformat(value), dt.time())
        except ValueError:
            raise HTTPException(422, detail={"errors": [
                f"Could not parse redeemed_at_min: {value!r}"]})
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _aware(value: Optional[dt.datetime]) -> Optional[dt.datetime]:
    """SQLite hands back naive datetimes; compare in UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


async def _body(request: Request) -> dict:
    try:
        body = await parse_body(request)
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


# --------------------------------------------------------------------------
# rewards
# --------------------------------------------------------------------------

@router.get("/rewards")
async def list_rewards(request: Request, redeemed_at_min: Optional[str] = None,
                       frame: Frame = Depends(current_frame),
                       session: AsyncSession = Depends(get_session)):
    """
    List rewards, newest-redeemed pruned by `redeemed_at_min`.

    The capture shows the query param but not its exact semantics. Read here as
    "hide redemptions older than this": still-available rewards (`redeemed_at`
    null) are always returned, redeemed ones only if redeemed at or after the
    cutoff. That's what makes the device's "recently redeemed" strip work
    without dragging the whole redemption history along.
    """
    rows = (await session.execute(
        select(Reward)
        .where(Reward.household_id == frame.household_id)
        .order_by(Reward.id)
    )).scalars().all()

    if redeemed_at_min is not None:
        cutoff = _parse_ts(redeemed_at_min)
        rows = [r for r in rows
                if r.redeemed_at is None or _aware(r.redeemed_at) >= cutoff]

    return conditional(document([reward_resource(r) for r in rows], included=[]),
                       request)


# --------------------------------------------------------------------------
# The operations, without the device gate.
#
# `_require_edit_rights` asks "may this *panel* author a reward", and the answer
# is normally no: the panel hangs on a wall with no per-user identity, so
# upstream keeps reward authoring in the phone app (#114). That check therefore
# belongs to `/hq` and not to the operation itself — the phone app is exactly
# the client it was protecting the household *for*, and gating it there would
# reproduce the restriction in the one place it was never meant to apply.
#
# So the rules live here and the route bodies below are the gate plus a call.
# `routers/mobile_resources.py` calls these directly.
# --------------------------------------------------------------------------

async def create_reward_for(frame: Frame, body: dict,
                            session: AsyncSession) -> dict:
    if not (body.get("name") or "").strip():
        raise HTTPException(422, detail={"errors": ["Name is required."]})
    try:
        point_value = int(body.get("point_value", 10))
    except (TypeError, ValueError):
        raise HTTPException(422, detail={"errors": ["point_value must be an integer."]})
    if point_value < 0:
        raise HTTPException(422, detail={"errors": ["point_value must not be negative."]})

    category_id = body.get("category_id")
    if category_id is not None:
        category_id = (await _owned_category(int(category_id), frame, session)).id

    r = Reward(
        household_id=frame.household_id,
        name=body["name"].strip(),
        description=body.get("description"),
        emoji_icon=body.get("emoji_icon"),
        point_value=point_value,
        respawn_on_redemption=bool(body.get("respawn_on_redemption", True)),
        origin=body.get("origin") or "user",
        category_id=category_id,
    )
    session.add(r)
    await session.commit()
    await session.refresh(r)
    return document(reward_resource(r))


@router.post("/rewards")
async def create_reward(request: Request, frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    await _require_edit_rights(frame, session)
    return await create_reward_for(frame, await _body(request), session)


async def update_reward_for(rid: int, frame: Frame, body: dict,
                            session: AsyncSession) -> dict:
    r = await _owned_reward(rid, frame, session)
    if "category_id" in body and body["category_id"] is not None:
        await _owned_category(int(body["category_id"]), frame, session)
    for field in ("name", "description", "emoji_icon", "point_value",
                  "respawn_on_redemption", "origin", "category_id"):
        if field in body:
            setattr(r, field, body[field])
    await session.commit()
    return document(reward_resource(r))


@router.patch("/rewards/{rid}")
@router.put("/rewards/{rid}")
async def update_reward(rid: int, request: Request,
                        frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    await _require_edit_rights(frame, session)
    return await update_reward_for(rid, frame, await _body(request), session)


async def delete_reward_for(rid: int, frame: Frame,
                            session: AsyncSession) -> dict:
    """The rules; the route below carries the published description."""
    r = await _owned_reward(rid, frame, session)
    for row in (await session.execute(
        select(RewardPoint).where(RewardPoint.reward_id == rid)
    )).scalars().all():
        row.reward_id = None
    await session.delete(r)
    await session.commit()
    return document(None)


@router.delete("/rewards/{rid}")
async def delete_reward(rid: int, frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    """
    Delete the definition; keep the ledger.

    The `reward_points` rows that reference it are detached rather than removed
    — deleting a reward must not silently rewrite anyone's balance.
    """
    await _require_edit_rights(frame, session)
    return await delete_reward_for(rid, frame, session)


# --------------------------------------------------------------------------
# redemption
# --------------------------------------------------------------------------

async def _redeeming_category(body: dict, reward: Reward, frame: Frame,
                              session: AsyncSession) -> int:
    """Who is spending: the body's `category_id`, else the reward's own."""
    cid = body.get("category_id", reward.category_id)
    if cid is None:
        raise HTTPException(422, detail={"errors": [
            "category_id is required for a reward that isn't tied to a profile."]})
    return (await _owned_category(int(cid), frame, session)).id


@router.post("/rewards/{rid}/redeem")
async def redeem_reward(rid: int, request: Request,
                        frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    """
    Spend `point_value` stars: one negative ledger row, nothing denormalised.

    `respawn_on_redemption` decides whether the reward survives: true keeps it
    on the board (the "10 stars = one movie night, as often as you like" case),
    false stamps `redeemed_at` and takes it out of circulation.
    """
    r = await _owned_reward(rid, frame, session)
    body = await _body(request)
    cid = await _redeeming_category(body, r, frame, session)

    if r.redeemed_at is not None and not r.respawn_on_redemption:
        raise HTTPException(422, detail={"errors": ["Reward has already been redeemed."]})

    balance = await _balance(cid, frame, session)
    if balance < r.point_value:
        raise HTTPException(422, detail={"errors": [
            f"Not enough stars: {balance} available, {r.point_value} needed."]})

    redeemed_at = _now()
    session.add(RewardPoint(
        household_id=frame.household_id,
        category_id=cid,
        delta=-r.point_value,
        reason=f"Redeemed: {r.name}",
        reward_id=r.id,
    ))
    if not r.respawn_on_redemption:
        r.redeemed_at = redeemed_at
    await session.commit()
    await session.refresh(r)

    # The stamp is persisted only for a reward that is now gone, but it is
    # *reported* either way: the device reads `redeemed_at` on this response to
    # decide a redemption happened at all, and plays the premium celebration off
    # that. Persisting it for a respawning reward would take it off the board;
    # omitting it from the response redeems in silence. See `reward_resource`.
    return document(
        reward_resource(r, just_redeemed=True, redeemed_by_device_id=frame.id,
                        redeemed_at=redeemed_at),
        meta=await _points_row(cid, frame, session),
    )


@router.post("/rewards/{rid}/unredeem")
async def unredeem_reward(rid: int, request: Request,
                          frame: Frame = Depends(current_frame),
                          session: AsyncSession = Depends(get_session)):
    """
    Undo a redemption: refund with a positive row, don't delete the negative one.

    The ledger is append-only, so "give it back" is itself a ledger entry. The
    refund mirrors the most recent unrefunded charge for this reward, which is
    what makes it safe when `point_value` has been edited since.
    """
    r = await _owned_reward(rid, frame, session)
    body = await _body(request)

    q = (select(RewardPoint)
         .where(RewardPoint.household_id == frame.household_id,
                RewardPoint.reward_id == rid)
         .order_by(RewardPoint.id.desc()))
    if body.get("category_id") is not None:
        cid = (await _owned_category(int(body["category_id"]), frame, session)).id
        q = q.where(RewardPoint.category_id == cid)

    rows = (await session.execute(q)).scalars().all()   # newest first
    charges = [p for p in rows if p.delta < 0]
    refunds = [p for p in rows if p.delta > 0]
    outstanding = charges[len(refunds):]
    if not outstanding:
        raise HTTPException(422, detail={"errors": [
            "This reward has no redemption to undo."]})

    charge = outstanding[0]
    session.add(RewardPoint(
        household_id=frame.household_id,
        category_id=charge.category_id,
        delta=-charge.delta,
        reason=f"Un-redeemed: {r.name}",
        reward_id=r.id,
    ))
    r.redeemed_at = None
    await session.commit()
    await session.refresh(r)

    return document(reward_resource(r),
                    meta=await _points_row(charge.category_id, frame, session))


# --------------------------------------------------------------------------
# balances
# --------------------------------------------------------------------------

@router.get("/reward_points")
async def list_reward_points(request: Request, frame: Frame = Depends(current_frame),
                             session: AsyncSession = Depends(get_session)):
    """
    Per-profile balances, summed from the ledger on every request.

    Note the shape: the capture is a **bare array**, not a JSON:API document —
    one of the few endpoints upstream doesn't wrap. Every category in the
    household appears, including those that have never earned anything (the
    capture shows a 0/0 row).
    """
    cats = (await session.execute(
        select(Category)
        .where(Category.household_id == frame.household_id)
        .order_by(Category.position, Category.id)
    )).scalars().all()
    payload = [await _points_row(c.id, frame, session) for c in cats]
    return conditional(payload, request)


@router.post("/reward_points/adjust")
async def adjust_reward_points(request: Request, frame: Frame = Depends(current_frame),
                               session: AsyncSession = Depends(get_session)):
    """
    Manual parental correction — the "adjust stars" screen.

    A signed delta plus a reason, appended like any other row: correcting a
    balance is a fact about the history, not an edit to it.

    Gated by its own flag. Minting stars from nothing is a bigger power than
    authoring a reward — it's the same abuse the app-only rule exists to
    prevent, only more direct, and on a shared panel there's no identity to
    hold it against.
    """
    await _require_adjust_rights(frame, session)
    return await adjust_points_for(frame, await _body(request), session)


async def adjust_points_for(frame: Frame, body: dict,
                            session: AsyncSession) -> dict:
    """
    The adjustment itself, without the panel gate — see `create_reward_for` for
    why that check belongs to `/hq` and not to the operation.
    """
    if body.get("category_id") is None:
        raise HTTPException(422, detail={"errors": ["category_id is required."]})
    cid = (await _owned_category(int(body["category_id"]), frame, session)).id

    try:
        delta = int(body.get("delta"))
    except (TypeError, ValueError):
        raise HTTPException(422, detail={"errors": ["delta must be an integer."]})
    if delta == 0:
        raise HTTPException(422, detail={"errors": ["delta must not be zero."]})

    balance = await _balance(cid, frame, session)
    if balance + delta < 0:
        raise HTTPException(422, detail={"errors": [
            f"Adjustment would leave a negative balance ({balance} + {delta})."]})

    session.add(RewardPoint(
        household_id=frame.household_id,
        category_id=cid,
        delta=delta,
        reason=(body.get("reason") or "Manual adjustment"),
    ))
    await session.commit()
    return document(await _points_row(cid, frame, session))
