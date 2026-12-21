"""
Categories — the profile/family-member spine.

Thin adapter over `services.profiles`. Everything here is wire format and the
device's tolerances; the rules live in the service, shared with `/api/v1`.

Note what is deliberately *not* validated here: colour format, label length.
The device sends what its own picker produces and has done so for months, so
tightening input on this surface risks breaking a client we do not control. The
web API validates instead — see `webapi/profiles.py`.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from .. import avatar_catalog
from ..auth import current_frame
from ..db import get_session
from ..jsonapi import document
from ..models import Category, Frame, Household
from ..serializers import avatar_resource, category_resource
from ..services import profiles as svc
from ..reqbody import parse_body

router = APIRouter(prefix="/hq")


async def disney_enabled(frame: Frame, session: AsyncSession) -> bool:
    household = await session.get(Household, frame.household_id)
    return bool(household and household.disney_profile_pictures)


def categories_document(rows: list[Category] | Category, *, disney: bool) -> dict:
    """
    Categories plus the avatars they point at.

    The `avatar` relationship and its `included` resource are what carry a
    profile's *identity* to the device — `name` and `kind`, which is how it
    decides a premium celebration may play. `profile_picture_urls` alone
    renders the picture and celebrates nothing.

    One entry per distinct avatar, in first-use order: `included` is a set of
    resources, not a parallel array, and two children on the same avatar share
    one.
    """
    many = isinstance(rows, list)
    items = rows if many else [rows]

    chosen = {}
    data = []
    for c in items:
        avatar = avatar_catalog.visible(c.avatar_url, disney=disney)
        if avatar is not None:
            chosen.setdefault(avatar_catalog.identifier(avatar), avatar)
        data.append(category_resource(c, avatar=avatar))

    return document(data if many else data[0],
                    included=[avatar_resource(a) for a in chosen.values()])


@router.get("/categories")
async def list_categories(frame: Frame = Depends(current_frame),
                          session: AsyncSession = Depends(get_session)):
    rows = await svc.list_profiles(session, frame.household_id)
    return categories_document(rows, disney=await disney_enabled(frame, session))


@router.post("/categories")
async def create_category(request: Request, frame: Frame = Depends(current_frame),
                          session: AsyncSession = Depends(get_session)):
    body = await parse_body(request)
    if not (body.get("label") or "").strip():
        raise HTTPException(422, detail={"errors": ["Label is required."]})
    row = await svc.create_profile(
        session, frame.household_id,
        label=body["label"],
        color=body.get("color") or "#6E9BE0",
        selected_for_chore_chart=bool(body.get("selected_for_chore_chart", True)),
        linked_to_profile=bool(body.get("linked_to_profile", True)),
        position=body.get("position"),
        avatar_url=body.get("avatar_url"),
    )
    return categories_document(row, disney=await disney_enabled(frame, session))


@router.patch("/categories/{cid}")
@router.put("/categories/{cid}")
async def update_category(cid: int, request: Request, frame: Frame = Depends(current_frame),
                          session: AsyncSession = Depends(get_session)):
    body = await parse_body(request)
    try:
        row = await svc.update_profile(session, frame.household_id, cid, body)
    except svc.ProfileNotFound:
        raise HTTPException(404, detail={"errors": ["Category not found."]})
    return categories_document(row, disney=await disney_enabled(frame, session))


@router.delete("/categories/{cid}")
async def delete_category(cid: int, request: Request, frame: Frame = Depends(current_frame),
                          session: AsyncSession = Depends(get_session)):
    """
    Deleting requires somewhere for the dependents to go.

    Upstream enforces the same rule for events. We enforce it for everything
    that references the profile — chores, rewards and ledger entries carry
    non-nullable `category_id` columns, so a bare delete did not merely orphan
    them, it made them unreadable. See `services.profiles.delete_profile`.
    """
    try:
        body = await parse_body(request)
    except Exception:
        body = {}
    reassign_to = body.get("reassign_to_category_id") if isinstance(body, dict) else None

    try:
        await svc.delete_profile(session, frame.household_id, cid,
                                 reassign_to=None if reassign_to is None
                                 else int(reassign_to))
    except svc.ProfileNotFound:
        raise HTTPException(404, detail={"errors": ["Category not found."]})
    except svc.ProfileInUse as exc:
        raise HTTPException(422, detail={"errors": [
            f"Category is in use ({exc.dependents}); "
            f"supply reassign_to_category_id."]})
    return document(None)
