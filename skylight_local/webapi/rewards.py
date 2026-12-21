"""
Rewards and the star ledger on the web API.

This is the half of the design that was missing. `device_can_edit_rewards` and
`device_can_adjust_points` both default off on purpose — upstream, rewards are
authored in the phone app so a child at the wall panel cannot invent "one hour
of TV, 1 star" — but nothing ever played the part of the phone app, so authoring
a reward was impossible anywhere. The browser is that half, and the two device
flags stay off.

The ledger is append-only signed deltas and every balance is derived by summing
it. Nothing here writes a running total, and the history endpoint below is the
first thing anywhere to actually show the rows.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import refresh
from ..services import rewards as rewards_svc
from ..db import get_session
from ..jsonapi import iso
from ..models import Category, Reward, RewardPoint
from ..webauth import (CAP_ADJUST_POINTS, CAP_MANAGE_REWARDS, CAP_REDEEM,
                       WebError, WebPrincipal, current_household, requires)

router = APIRouter(prefix="/api/v1", tags=["rewards"])


class RewardCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    point_value: int = Field(default=10, ge=0)
    description: Optional[str] = None
    emoji_icon: Optional[str] = None
    respawn_on_redemption: bool = True
    category_id: Optional[int] = None


class RewardUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    point_value: Optional[int] = Field(default=None, ge=0)
    description: Optional[str] = None
    emoji_icon: Optional[str] = None
    respawn_on_redemption: Optional[bool] = None
    category_id: Optional[int] = None


class Redeem(BaseModel):
    category_id: Optional[int] = None


class Adjust(BaseModel):
    category_id: int
    delta: int
    reason: Optional[str] = None


# ---------------------------------------------------------------------------
# response models (#87)
# ---------------------------------------------------------------------------

class RewardOut(BaseModel):
    id: int
    name: str
    description: Optional[str]
    emoji_icon: Optional[str]
    point_value: int
    respawn_on_redemption: bool
    category_id: Optional[int]
    redeemed_at: Optional[str]


class BalanceOut(BaseModel):
    """`GET /reward_points` — one row per profile."""
    category_id: int
    current_point_balance: int
    lifetime_points_earned: int


class AdjustedOut(BaseModel):
    """`POST /reward_points/adjust` answers with the new total only."""
    category_id: int
    balance: int


class RedeemedOut(BaseModel):
    reward: RewardOut
    category_id: int
    balance: int


class LedgerEntryOut(BaseModel):
    id: int
    delta: int
    reason: Optional[str]
    chore_id: Optional[int]
    reward_id: Optional[int]
    created_at: Optional[str]


class LedgerPageOut(BaseModel):
    entries: list[LedgerEntryOut]
    #: Null on the last page — the ledger grows without bound, so it paginates.
    next_cursor: Optional[int]
    #: The current total. A response model **omits** what it does not declare
    #: rather than erroring, so leaving this out silently deleted it from the
    #: payload; `test_deleting_a_reward_keeps_the_ledger` caught it. Missing
    #: fields fail loudly, extra ones vanish quietly — the second is the one to
    #: watch for when typing an existing route.
    balance: int


class DeletedOut(BaseModel):
    deleted: int


def reward_json(row: Reward) -> dict:
    return {"id": row.id, "name": row.name, "description": row.description,
            "emoji_icon": row.emoji_icon, "point_value": row.point_value,
            "respawn_on_redemption": row.respawn_on_redemption,
            "category_id": row.category_id, "redeemed_at": iso(row.redeemed_at)}


async def _owned_reward(session: AsyncSession, household_id: int,
                        reward_id: int) -> Reward:
    row = await session.get(Reward, reward_id)
    if row is None or row.household_id != household_id:
        raise WebError(404, f"No such reward: {reward_id}.")
    return row


async def _owned_profile(session: AsyncSession, household_id: int,
                         profile_id: int) -> Category:
    row = await session.get(Category, profile_id)
    if row is None or row.household_id != household_id:
        raise WebError(404, f"No such profile: {profile_id}.")
    return row


#: Both live in `services.rewards` now — chore completion has to push balances
#: too (#224), and two implementations of "what is this profile's total" is how
#: the two come to disagree.
_balance = rewards_svc.balance


@router.get("/rewards", response_model=list[RewardOut])
async def list_rewards(principal: WebPrincipal = Depends(current_household),
                       session: AsyncSession = Depends(get_session)) -> list[dict]:
    rows = (await session.execute(
        select(Reward).where(Reward.household_id == principal.household_id)
        .order_by(Reward.id)
    )).scalars().all()
    return [reward_json(r) for r in rows]


@router.post("/rewards", status_code=201, response_model=RewardOut)
async def create_reward(body: RewardCreate,
                        principal: WebPrincipal = Depends(requires(CAP_MANAGE_REWARDS)),
                        session: AsyncSession = Depends(get_session)) -> dict:
    if body.category_id is not None:
        await _owned_profile(session, principal.household_id, body.category_id)
    row = Reward(household_id=principal.household_id, name=body.name.strip(),
                 description=body.description, emoji_icon=body.emoji_icon,
                 point_value=body.point_value, origin="web",
                 respawn_on_redemption=body.respawn_on_redemption,
                 category_id=body.category_id)
    session.add(row)
    await session.commit()
    await session.refresh(row)
    await _push_reward(row)
    return reward_json(row)


@router.patch("/rewards/{reward_id}", response_model=RewardOut)
async def update_reward(reward_id: int, body: RewardUpdate,
                        principal: WebPrincipal = Depends(requires(CAP_MANAGE_REWARDS)),
                        session: AsyncSession = Depends(get_session)) -> dict:
    row = await _owned_reward(session, principal.household_id, reward_id)
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    if "category_id" in changes:
        await _owned_profile(session, principal.household_id, changes["category_id"])
    for key, value in changes.items():
        setattr(row, key, value)
    await session.commit()
    await session.refresh(row)
    await _push_reward(row)
    return reward_json(row)


@router.delete("/rewards/{reward_id}", response_model=DeletedOut)
async def delete_reward(reward_id: int,
                        principal: WebPrincipal = Depends(requires(CAP_MANAGE_REWARDS)),
                        session: AsyncSession = Depends(get_session)) -> dict:
    """Delete the definition, keep the ledger — detach rather than cascade."""
    row = await _owned_reward(session, principal.household_id, reward_id)
    for entry in (await session.execute(
        select(RewardPoint).where(RewardPoint.reward_id == reward_id)
    )).scalars().all():
        entry.reward_id = None
    await session.delete(row)
    await session.commit()
    await refresh.reward_changed(refresh.REWARD_DELETED,
                                 refresh.reward_deleted_payload(reward_id))
    return {"deleted": reward_id}


@router.post("/rewards/{reward_id}/redeem", response_model=RedeemedOut)
async def redeem(reward_id: int, body: Redeem,
                 principal: WebPrincipal = Depends(requires(CAP_REDEEM)),
                 session: AsyncSession = Depends(get_session)) -> dict:
    row = await _owned_reward(session, principal.household_id, reward_id)
    profile_id = body.category_id if body.category_id is not None else row.category_id
    if profile_id is None:
        raise WebError(422, "category_id is required for a reward that is not "
                            "tied to a profile.", field="category_id")
    await _owned_profile(session, principal.household_id, profile_id)

    if row.redeemed_at is not None and not row.respawn_on_redemption:
        raise WebError(409, "Reward has already been redeemed.")

    balance = await _balance(session, principal.household_id, profile_id)
    if balance < row.point_value:
        raise WebError(409, f"Not enough stars: {balance} available, "
                            f"{row.point_value} needed.", code="insufficient_stars")

    session.add(RewardPoint(household_id=principal.household_id,
                            category_id=profile_id, delta=-row.point_value,
                            reason=f"Redeemed: {row.name}", reward_id=row.id))
    if not row.respawn_on_redemption:
        row.redeemed_at = dt.datetime.now(dt.timezone.utc)
    await session.commit()
    await session.refresh(row)
    return {"reward": reward_json(row), "category_id": profile_id,
            "balance": await _balance(session, principal.household_id, profile_id)}


@router.post("/rewards/{reward_id}/unredeem", response_model=RedeemedOut)
async def unredeem(reward_id: int, body: Redeem,
                   principal: WebPrincipal = Depends(requires(CAP_REDEEM)),
                   session: AsyncSession = Depends(get_session)) -> dict:
    """
    Put a reward back, and the stars with it.

    Redeeming is a ledger event, so undoing one is another ledger event rather
    than an erasure — the same shape chore un-completion uses, and for the same
    reason: the history is a record of what happened, including the mistake.

    `redeemed_at` is cleared so the reward is available again.

    **The guard is the ledger, not `redeemed_at`.** `respawn_on_redemption`
    defaults to true and such a reward never sets that column, so checking it
    would have let anyone "undo" a redemption that never happened — minting
    stars out of nothing, repeatably. Counting redemptions against refunds for
    this reward and profile answers the real question: is there a redemption
    left to undo?
    """
    row = await _owned_reward(session, principal.household_id, reward_id)
    profile_id = body.category_id if body.category_id is not None else row.category_id
    if profile_id is None:
        raise WebError(422, "category_id is required for a reward that is not "
                            "tied to a profile.", field="category_id")
    await _owned_profile(session, principal.household_id, profile_id)

    entries = (await session.execute(
        select(RewardPoint).where(RewardPoint.household_id == principal.household_id,
                                  RewardPoint.reward_id == row.id,
                                  RewardPoint.category_id == profile_id)
    )).scalars().all()
    spent = sum(1 for e in entries if e.delta < 0)
    refunded = sum(1 for e in entries if e.delta > 0)
    if spent <= refunded:
        raise WebError(409, "That reward has not been redeemed.")

    session.add(RewardPoint(household_id=principal.household_id,
                            category_id=profile_id, delta=row.point_value,
                            reason=f"Un-redeemed: {row.name}", reward_id=row.id))
    row.redeemed_at = None
    await session.commit()
    await session.refresh(row)
    await _push_reward(row)
    return {"reward": reward_json(row), "category_id": profile_id,
            "balance": await _balance(session, principal.household_id, profile_id)}


@router.get("/reward_points", response_model=list[BalanceOut])
async def balances(principal: WebPrincipal = Depends(current_household),
                   session: AsyncSession = Depends(get_session)) -> list[dict]:
    profiles = (await session.execute(
        select(Category).where(Category.household_id == principal.household_id)
        .order_by(Category.position, Category.id)
    )).scalars().all()

    out = []
    for profile in profiles:
        lifetime = (await session.execute(
            select(func.coalesce(func.sum(RewardPoint.delta), 0))
            .where(RewardPoint.household_id == principal.household_id,
                   RewardPoint.category_id == profile.id,
                   RewardPoint.delta > 0)
        )).scalar_one()
        out.append({
            "category_id": profile.id,
            "current_point_balance": await _balance(
                session, principal.household_id, profile.id),
            "lifetime_points_earned": lifetime,
        })
    return out


@router.get("/reward_points/{profile_id}/history", response_model=LedgerPageOut)
async def history(profile_id: int, limit: int = Query(default=50, ge=1, le=200),
                  cursor: Optional[int] = None,
                  principal: WebPrincipal = Depends(current_household),
                  session: AsyncSession = Depends(get_session)) -> dict:
    """
    The ledger itself — the first thing anywhere to show it.

    Newest first, cursored on the row id so a page boundary is stable while new
    entries land at the top.
    """
    await _owned_profile(session, principal.household_id, profile_id)

    query = (select(RewardPoint)
             .where(RewardPoint.household_id == principal.household_id,
                    RewardPoint.category_id == profile_id)
             .order_by(RewardPoint.id.desc()))
    if cursor is not None:
        query = query.where(RewardPoint.id < cursor)

    rows = (await session.execute(query.limit(limit + 1))).scalars().all()
    page, more = rows[:limit], len(rows) > limit
    return {
        "entries": [{"id": r.id, "delta": r.delta, "reason": r.reason,
                     "chore_id": r.chore_id, "reward_id": r.reward_id,
                     "created_at": iso(r.created_at)} for r in page],
        "next_cursor": page[-1].id if (page and more) else None,
        "balance": await _balance(session, principal.household_id, profile_id),
    }


@router.post("/reward_points/adjust", response_model=AdjustedOut)
async def adjust(body: Adjust,
                 principal: WebPrincipal = Depends(requires(CAP_ADJUST_POINTS)),
                 session: AsyncSession = Depends(get_session)) -> dict:
    """
    Parental correction: a signed delta plus a reason, appended like any other
    row. Correcting a balance is a fact about the history, not an edit to it.
    """
    await _owned_profile(session, principal.household_id, body.category_id)
    if body.delta == 0:
        raise WebError(422, "delta must not be zero.", field="delta")

    balance = await _balance(session, principal.household_id, body.category_id)
    if balance + body.delta < 0:
        raise WebError(409, f"Adjustment would leave a negative balance "
                            f"({balance} + {body.delta}).")

    session.add(RewardPoint(household_id=principal.household_id,
                            category_id=body.category_id, delta=body.delta,
                            reason=body.reason or "Manual adjustment"))
    await session.commit()
    balance = await _balance(session, principal.household_id, body.category_id)
    await _push_balances(session, principal.household_id, [body.category_id])
    return {"category_id": body.category_id, "balance": balance}


# ---- device push ------------------------------------------------------------
#
# Rewards have no blanket refresh; each status carries a different shape, read
# from `RewardsNotificationHandlerImpl`. See `refresh.py` for the payloads.

async def _push_reward(row: Reward) -> None:
    """`reward_updated` wants the whole JSON:API document for the reward."""
    from ..serializers import reward_resource

    await refresh.reward_changed(
        refresh.REWARD_UPDATED, refresh.reward_payload(reward_resource(row)))


async def _push_balances(session: AsyncSession, household_id: int,
                         category_ids: list[int]) -> None:
    """
    `reward_points_updated` wants a bare array of balances.

    One message for every profile that moved, not one each: the handler passes
    the whole list to `onPointProfilesUpdated`.
    """
    await rewards_svc.push_balances(session, household_id, list(category_ids))
