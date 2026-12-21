"""
`/api/frames` — the collection, the type filters, and devices (#253).

The phone app is multi-frame in a way the frame API never is: it lists frames,
filters them by type, and reads the devices attached to each. `/hq` has no
equivalent, because there a frame only ever asks about itself.

## Route order matters here

`/api/frames/calendar` and `/api/frames/photo` are **literal** paths that must
be declared before `/api/frames/{frame_id}`. Starlette matches in declaration
order and `{frame_id}` compiles to `[^/]+`, so with the parameterised route
first the word "calendar" would reach it and be rejected as a bad integer — a
422 on a route that exists.

## The type filter

`apps` is the discriminator, and ours is `["calendar"]` for every frame — the
same constant `serializers.frame_attributes` has always sent. So `/photo`
returns an empty collection, which is exactly what the capture shows on an
account whose only frame was a calendar. Filtering on the attribute rather than
hardcoding the two answers means a photo frame, if this ever grows one, lands in
the right list without another change here.

## Released frames

Excluded from the collection, included by direct id. `release` does not
invalidate the token — the app calls it on the binding it is *taking up* (see
`frames.release`) — so a household accumulates released rows that are not
devices anybody has. Listing them would put dead entries in the app's frame
switcher; 404ing them on a direct read would break a client still holding one.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..http_cache import conditional
from ..jsonapi import document
from ..mobileauth import MobilePrincipal, current_user, frame_for
from ..models import Frame, Household
from ..serializers_mobile import (device_resource, frame_apps,
                                  mobile_frame_resource)
from ..services import mobile_auth as svc

router = APIRouter(prefix="/api")


async def _frames_of(session: AsyncSession, household_id: int) -> list[Frame]:
    """
    The frames this account should see listed.

    Two exclusions, and they mean different things. `released` is a binding the
    device itself gave up; `hidden` is a frame somebody chose not to look at
    (`POST /api/frames/{f}/hide`). Both stay readable by direct id — hiding a
    frame must not 404 a client that still holds its id.
    """
    return list((await session.execute(
        select(Frame)
        .where(Frame.household_id == household_id,
               Frame.released == False,                # noqa: E712
               Frame.hidden == False)                  # noqa: E712
        .order_by(Frame.id)
    )).scalars().all())


async def _collection(request: Request, principal: MobilePrincipal,
                      session: AsyncSession, *, app: Optional[str] = None):
    """The frame collection, optionally filtered to one `apps` entry."""
    household = await session.get(Household, principal.household_id)
    frames = await _frames_of(session, principal.household_id)
    if app is not None:
        frames = [f for f in frames if app in frame_apps(f)]

    profile_id = await svc.linked_profile_id(session, principal.user)
    data = [mobile_frame_resource(f, household, device_ids=[f.id],
                                  profile_id=profile_id,
                                  user_id=principal.user.id)
            for f in frames]
    # Devices ride in `included`, as the capture shows. One per frame, because
    # a `Frame` row *is* the device here — see `device_resource`.
    return conditional(
        document(data, included=[device_resource(f) for f in frames]), request)


@router.get("/frames", include_in_schema=False)
async def list_frames(request: Request,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    return await _collection(request, principal, session)


@router.get("/frames/calendar", include_in_schema=False)
async def list_calendar_frames(request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    return await _collection(request, principal, session, app="calendar")


@router.get("/frames/photo", include_in_schema=False)
async def list_photo_frames(request: Request,
                            principal: MobilePrincipal = Depends(current_user),
                            session: AsyncSession = Depends(get_session)):
    return await _collection(request, principal, session, app="photo")


@router.get("/frames/{frame_id}", include_in_schema=False)
async def show_frame(frame_id: str, request: Request,
                     principal: MobilePrincipal = Depends(current_user),
                     session: AsyncSession = Depends(get_session)):
    """
    One frame — or, when the segment is an app name rather than an id, every
    frame running that app.

    The app filters by type through the path (`/api/frames/calendar`,
    `/api/frames/photo`, `/api/frames/tv`) rather than a query parameter. Two of
    those had their own route and `tv` did not, so it fell through to here,
    failed to parse as an integer, and answered **422** — a validation error for
    a request that is perfectly well formed. Taking the segment as a string and
    deciding here covers whatever app they add next.
    """
    if not frame_id.isdigit():
        return await _collection(request, principal, session, app=frame_id)
    frame = await frame_for(int(frame_id), principal, session)
    household = await session.get(Household, frame.household_id)
    profile_id = await svc.linked_profile_id(session, principal.user)
    return conditional(
        document(mobile_frame_resource(frame, household, device_ids=[frame.id],
                                       profile_id=profile_id,
                                       user_id=principal.user.id),
                 included=[device_resource(frame)]),
        request)


@router.get("/frames/{frame_id}/devices", include_in_schema=False)
async def list_devices(frame_id: int, request: Request,
                       principal: MobilePrincipal = Depends(current_user),
                       session: AsyncSession = Depends(get_session)):
    frame = await frame_for(frame_id, principal, session)
    return conditional(document([device_resource(frame)]), request)
