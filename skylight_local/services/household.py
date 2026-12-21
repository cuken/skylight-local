"""
Household-level settings that used to be deployment-level (#114).

One accessor, deliberately. `device_can_edit_rewards` and
`device_can_adjust_points` are stored nullable, where null means "whatever this
deployment is configured for" — so an install that never touches them behaves
exactly as it did when they were environment variables only.

That fallback is the thing worth having in one place. Written at each call site
it becomes three subtly different fallbacks, which is the defect this codebase
has produced at every scale it has: a router shadowing its own service (#83),
one guard fixed in one of three modules (#104), and a create path disagreeing
with its listing (#87, #109).
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import Household


@dataclass(frozen=True)
class DevicePermissions:
    """What the wall panel may do, once the household's overrides are applied."""
    can_edit_rewards: bool
    can_adjust_points: bool


def _resolve(stored: bool | None, default: bool) -> bool:
    return default if stored is None else bool(stored)


def permissions_for(household: Household | None) -> DevicePermissions:
    """The synchronous half, for callers that already hold the row."""
    return DevicePermissions(
        can_edit_rewards=_resolve(
            getattr(household, "device_can_edit_rewards", None),
            settings.device_can_edit_rewards),
        can_adjust_points=_resolve(
            getattr(household, "device_can_adjust_points", None),
            settings.device_can_adjust_points),
    )


async def device_permissions(session: AsyncSession,
                             household_id: int) -> DevicePermissions:
    return permissions_for(await session.get(Household, household_id))
