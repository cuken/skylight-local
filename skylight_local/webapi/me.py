"""
`GET /api/v1/me` — who the signed-in person is, and which profile they *are*.

The rest of the API is about the household. This is the one endpoint about the
caller, and it exists because "signed in" and "is a member of this family" are
different facts: a realm can hold accounts for people who share nothing but an
identity provider.

Knowing the profile is what lets the app behave like the panel does — default a
new chore to you, show your own tasks first — instead of treating every
signed-in user as an anonymous administrator of everyone else's data.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..services import profiles as svc
from ..webauth import WebPrincipal, current_household
from .profiles import ProfileOut, profile_json

router = APIRouter(prefix="/api/v1", tags=["auth"])


class MeOut(BaseModel):
    subject: str
    roles: list[str]
    capabilities: list[str]
    household_id: int
    #: Null is ordinary, not an error — an account with no profile can still use
    #: the app, it just has no "you" to default things to.
    profile: Optional[ProfileOut]


@router.get("/me", response_model=MeOut)
async def me(principal: WebPrincipal = Depends(current_household),
             session: AsyncSession = Depends(get_session)) -> dict:
    linked = await svc.profile_for_username(
        session, principal.household_id, principal.subject)
    return {
        "subject": principal.subject,
        "roles": sorted(principal.roles),
        "capabilities": sorted(principal.capabilities),
        "household_id": principal.household_id,
        # Null is ordinary, not an error: an account with no profile can still
        # use the app, it just has no "you" to default things to.
        "profile": profile_json(linked) if linked else None,
    }
