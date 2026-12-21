"""
Star balances, and telling the device when one moves (#224).

**Why this is a service and not a webapi helper.** Points move in four places —
the panel's tick (`PUT /hq/chores/{id}/completions`), the panel's edit, the web
app's tick, and a parental adjustment — and only the last of those lived beside
the code that pushed the new balance. So a child ticked a chore off, the star
was credited, and the number beside their name did not change until something
else happened to refresh it. Which is the moment the whole reward loop is for.

`reward_points_updated` cannot ride the generic refresh middleware the way
`chore_refresh` does: it carries the balances that moved as its payload, so it
has to be sent from somewhere that knows *whose* balance changed.
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import refresh
from ..models import RewardPoint


async def balance(session: AsyncSession, household_id: int,
                  profile_id: int) -> int:
    """Always summed from the ledger. Never read from a stored total."""
    return (await session.execute(
        select(func.coalesce(func.sum(RewardPoint.delta), 0))
        .where(RewardPoint.household_id == household_id,
               RewardPoint.category_id == profile_id)
    )).scalar_one()


async def push_balances(session: AsyncSession, household_id: int,
                        profile_ids: list[int | None]) -> None:
    """
    Tell the device the new totals for everyone whose balance moved.

    One message for all of them, not one each: the handler passes the whole
    list to `onPointProfilesUpdated`.

    `None` ids are dropped rather than rejected. Callers pass a chore's
    `category_id` straight in, and an Up For Grabs chore has none until
    somebody claims it — there is no balance to report for nobody, and making
    every caller filter first is how one of them comes to forget.
    """
    ids = sorted({pid for pid in profile_ids if pid is not None})
    if not ids:
        return
    balances = [{"category_id": pid,
                 "current_point_balance": await balance(session, household_id, pid)}
                for pid in ids]
    await refresh.reward_changed(refresh.REWARD_POINTS_UPDATED,
                                 refresh.reward_points_payload(balances))
