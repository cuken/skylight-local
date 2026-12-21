"""
`GET /api/v1/household` — the web API's walking skeleton.

Deliberately the first endpoint: it exercises authentication, household
resolution, the error envelope and the response conventions end to end, while
touching no domain logic that a later issue will want to move into a service.
"""
from __future__ import annotations

from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..jsonapi import iso
from ..models import (Album, CalendarEvent, Category, Chore, Frame, Household,
                      ListModel, Message, Recipe, Reward, Sitting,
                      SourceCalendar)
from ..services.household import permissions_for
from ..webauth import (CAP_MANAGE_HOUSEHOLD, WebError, WebPrincipal,
                       current_household, requires)

router = APIRouter(prefix="/api/v1")


class HouseholdUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    timezone: Optional[str] = Field(default=None, min_length=1, max_length=64)
    # Wire/DB property names kept as upstream spells them; only the human-facing
    # OpenAPI title is generalised, so generated clients carry no franchise word.
    disney_profile_pictures: Optional[bool] = Field(
        default=None, title="Premium Profile Pictures")
    disney_screensaver: Optional[bool] = Field(
        default=None, title="Premium Screensaver")
    #: What the wall panel may do with rewards (#114). Off by default so a child
    #: at the panel cannot invent "one hour of TV, 1 star"; the second is the
    #: consequential one, since it mints and destroys stars outright.
    device_can_edit_rewards: Optional[bool] = None
    device_can_adjust_points: Optional[bool] = None


class HouseholdFrameOut(BaseModel):
    """The short form `/household` embeds. `webapi/frames.py` has the full
    one; two classes called `FrameOut` make Pydantic module-qualify both
    component names, which is worse than picking distinct ones."""
    id: int
    name: str
    released: bool
    timezone: Optional[str]
    created_at: Optional[str]


class HouseholdOut(BaseModel):
    id: int
    name: str
    timezone: Optional[str]
    created_at: Optional[str]
    disney_profile_pictures: bool = Field(title="Premium Profile Pictures")
    disney_screensaver: bool = Field(title="Premium Screensaver")
    #: Resolved, not raw: null in the column means "the deployment default", and
    #: a client should be told what is in force rather than what is stored.
    device_can_edit_rewards: bool
    device_can_adjust_points: bool
    #: Row counts per domain, plus `photos` — which counts live messages only,
    #: since destroyed rows are tombstones the device filters out.
    counts: dict[str, int]
    frames: list[HouseholdFrameOut]
    #: What *this caller* may do, not a property of the household. Omitting it
    #: from the model silently deleted it from the payload rather than erroring
    #: — the trap when typing a route that already exists.
    capabilities: list[str]

#: What the home screen wants to know before it has loaded anything. Keyed by
#: the name the UI uses, not the table name — `profiles`, not `categories`.
_COUNTED = {
    "profiles": Category,
    "calendar_events": CalendarEvent,
    "chores": Chore,
    "lists": ListModel,
    "recipes": Recipe,
    "sittings": Sitting,
    "rewards": Reward,
    "albums": Album,
    "source_calendars": SourceCalendar,
}


async def _count(session: AsyncSession, model, household_id: int) -> int:
    return (await session.execute(
        select(func.count()).select_from(model)
        .where(model.household_id == household_id)
    )).scalar_one()


async def _household_json(session: AsyncSession, household: Household,
                          principal: WebPrincipal) -> dict:
    """
    The household payload, built once.

    Both routes answer with this. Two builders of one shape is the defect that
    turned up four times over #83, #104 and #87 — a create path that quietly
    disagreed with its listing — and there is no reason to seed a fifth.
    """
    device = permissions_for(household)
    counts = {name: await _count(session, model, household.id)
              for name, model in _COUNTED.items()}
    # Photos are messages that still exist; `destroyed` rows are tombstones the
    # device filters out, so counting them would overstate the library.
    counts["photos"] = (await session.execute(
        select(func.count()).select_from(Message)
        .where(Message.household_id == household.id,
               Message.destroyed == False)  # noqa: E712
    )).scalar_one()

    frames = (await session.execute(
        select(Frame).where(Frame.household_id == household.id)
        .order_by(Frame.id)
    )).scalars().all()

    return {
        "id": household.id,
        "name": household.name,
        "timezone": household.timezone,
        "created_at": iso(household.created_at),
        "disney_profile_pictures": household.disney_profile_pictures,
        "disney_screensaver": household.disney_screensaver,
        "device_can_edit_rewards": device.can_edit_rewards,
        "device_can_adjust_points": device.can_adjust_points,
        "counts": counts,
        "frames": [
            {
                "id": f.id,
                "name": f.name,
                "released": f.released,
                "timezone": f.timezone,
                "created_at": iso(f.created_at),
            }
            for f in frames
        ],
        # What the signed-in principal may do, so the UI can hide controls that
        # would 403 rather than offering them and apologising afterwards.
        "capabilities": sorted(principal.capabilities),
    }


@router.get("/household", response_model=HouseholdOut)
async def get_household(principal: WebPrincipal = Depends(current_household),
                        session: AsyncSession = Depends(get_session)) -> dict:
    household = await session.get(Household, principal.household_id)
    return await _household_json(session, household, principal)


@router.patch("/household", response_model=HouseholdOut)
async def update_household(
    body: HouseholdUpdate,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Change the household's name, timezone and premium add-on toggles (#68, and
    the last of #52's deliverables).

    Until now these were reachable only by editing the database, which for the
    timezone is worse than inconvenient: `promote_late_chores`, `today_in` and
    the countdown expander all derive "today" from it, so a wrong value silently
    rolls chores onto the wrong day. #38 was exactly that, and the fix had
    nowhere to be applied from.

    The timezone is validated against the zone database rather than stored as
    typed. `ZoneInfo("America/New_Yrok")` raises at read time, in whatever
    request happens to touch it next, which is a long way from the person who
    typed it.
    """
    household = await session.get(Household, principal.household_id)
    if household is None:                       # pragma: no cover - impossible
        raise WebError(404, "No such household.")

    changes = body.model_dump(exclude_unset=True, exclude_none=True)

    if "timezone" in changes:
        try:
            ZoneInfo(changes["timezone"])
        except (ZoneInfoNotFoundError, ValueError):
            raise WebError(422, f"Unknown timezone: {changes['timezone']!r}.",
                           field="timezone")

    if "name" in changes:
        changes["name"] = changes["name"].strip()
        if not changes["name"]:
            raise WebError(422, "The household needs a name.", field="name")

    for key, value in changes.items():
        setattr(household, key, value)
    await session.commit()
    await session.refresh(household)
    return await _household_json(session, household, principal)

