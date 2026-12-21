"""
Devices, and pairing new ones.

Everything here was previously reachable only by running
`python -m skylight_local.cli` inside the container, which is fine for bring-up
and useless for a household.

One thing deliberately *not* here: upstream shows each frame an email address
(`skylight-mini-0000@ourskylight.com`) that photos can be sent to. We have no
inbound mail, so synthesising an address that silently discards anything sent
to it would be worse than showing none. The UI shows the frame's name instead.
"""
from __future__ import annotations

import datetime as dt
import secrets
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..jsonapi import iso
from ..models import (Album, ActivationCode, DeviceAuthorization, Frame,
                      StatusReport)
from ..routers.frames import _SETTABLE
# Reuse the device router's TTL rather than restating it: two copies of "how old
# is too old" drift, and then the browser and the frame disagree about whether a
# code is still good.
from ..routers.oauth_device import _expired as _grant_expired
from ..webauth import (CAP_MANAGE_HOUSEHOLD, WebError, WebPrincipal,
                       current_household, requires)

router = APIRouter(prefix="/api/v1", tags=["devices"])


# ---- response models (#87) -------------------------------------------------

class FrameOut(BaseModel):
    id: int
    name: str
    released: bool
    timezone: Optional[str]
    brightness: Optional[int]
    category_id: Optional[int]
    created_at: Optional[str]
    last_seen_at: Optional[str]
    # The settings `PATCH /frames/{id}` has always accepted but this never
    # returned, so nothing could render their current state (#68). A write
    # surface without a matching read is only half an API.
    brightness: int
    slideshow_speed: int
    slideshow_style: int
    sleeps_at: Optional[str]
    wakes_at: Optional[str]
    sleep_mode_on: bool
    start_week_on: str
    shade_weekends: bool
    dim_past_events: bool
    color_code_multi_profile_events: bool
    #: A string, not a flag — "always" is the default and the other values are
    #: the device's, so this is surfaced rather than interpreted.
    show_countdowns: str
    schedule_view_days: int

    # Photo display.
    show_caption: bool
    show_heart: bool
    blur_effect: bool
    side_by_side: bool
    current_album_id: Optional[int]

    # Nightlight and sleep. `sleep_mode`, `sleep_sound` and `nightlight_color`
    # are strings whose value sets the captures never enumerate — surfaced so
    # they can be read and written, but no picker is invented for them.
    nightlight: bool
    nightlight_brightness: int
    nightlight_color: str
    sleep_mode: str
    sleep_sound: Optional[str]
    sleep_sound_volume: int
    start_sound: bool
    #: Upstream lists several per device; we advertise only what `frames/bind`
    #: reports.
    apps: list[str]


class ActivationCodeOut(BaseModel):
    code: str
    expires_at: Optional[str]


class ApproveRequest(BaseModel):
    #: The code the frame is showing, e.g. "FHGN-TMNB". Accepted with or without
    #: the dash and in any case; people copy it off a screen across the room.
    user_code: str = Field(min_length=4, max_length=16)


class ApprovedDeviceOut(BaseModel):
    user_code: str
    #: What the device told us it is, e.g. "lineage_rpi4". Worth echoing back so
    #: the operator can see they approved the thing they meant to.
    hardware: Optional[str]
    already_approved: bool



class FrameUpdate(BaseModel):
    """
    What may be set from the browser.

    The handler already filtered against `_SETTABLE`, but this model is the
    real gate: Pydantic drops anything not declared here, so a field missing
    from *this* list was silently ignored however it was sent. #68 asks for the
    display and sleep settings, which is why they are here now — configuring
    the panel without walking to it is the point of the screen.
    """
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    timezone: Optional[str] = None
    category_id: Optional[int] = None

    brightness: Optional[int] = Field(default=None, ge=0, le=255)
    slideshow_speed: Optional[int] = Field(default=None, ge=1, le=600)
    slideshow_style: Optional[int] = Field(default=None, ge=0)

    #: Wall clocks as the device stores them ("22:30"), not datetimes.
    sleeps_at: Optional[str] = Field(default=None, max_length=16)
    wakes_at: Optional[str] = Field(default=None, max_length=16)
    sleep_mode_on: Optional[bool] = None

    start_week_on: Optional[str] = Field(default=None, max_length=10)
    shade_weekends: Optional[bool] = None
    dim_past_events: Optional[bool] = None
    color_code_multi_profile_events: Optional[bool] = None
    show_countdowns: Optional[str] = Field(default=None, max_length=24)
    schedule_view_days: Optional[int] = Field(default=None, ge=1, le=14)

    show_caption: Optional[bool] = None
    show_heart: Optional[bool] = None
    blur_effect: Optional[bool] = None
    side_by_side: Optional[bool] = None
    #: Which album the slideshow draws from. Ownership is checked below —
    #: an id from another household would otherwise point the frame at photos
    #: it may not show.
    current_album_id: Optional[int] = None

    nightlight: Optional[bool] = None
    nightlight_brightness: Optional[int] = Field(default=None, ge=0, le=255)
    nightlight_color: Optional[str] = Field(default=None, max_length=24)
    sleep_mode: Optional[str] = Field(default=None, max_length=24)
    sleep_sound: Optional[str] = Field(default=None, max_length=48)
    sleep_sound_volume: Optional[int] = Field(default=None, ge=0, le=100)
    start_sound: Optional[bool] = None


class CodeRequest(BaseModel):
    hours: int = Field(default=24, ge=1, le=24 * 30)


async def _owned(session: AsyncSession, household_id: int, frame_id: int) -> Frame:
    frame = await session.get(Frame, frame_id)
    if frame is None or frame.household_id != household_id:
        raise WebError(404, f"No such device: {frame_id}.")
    return frame


async def _last_seen(session: AsyncSession, frame: Frame) -> Optional[dt.datetime]:
    """
    When this device last made contact.

    `frames.last_seen_at` is stamped on every authenticated request (#80). The
    newest `status_report` is still consulted and the later of the two wins,
    because reports predate the column — but the device has never sent one (0
    rows for every frame ever), which is why the column had to exist: without it
    every device looked equally alive and nobody could tell a dead binding from
    the panel on the wall.
    """
    report = (await session.execute(
        select(StatusReport).where(StatusReport.frame_id == frame.id)
        .order_by(StatusReport.id.desc()).limit(1)
    )).scalars().first()

    seen = [value for value in (frame.last_seen_at,
                                report.created_at if report else None)
            if value is not None]
    aware = [v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc) for v in seen]
    return max(aware) if aware else None


async def frame_json(session: AsyncSession, frame: Frame) -> dict:
    return {
        "id": frame.id,
        "name": frame.name,
        "released": frame.released,
        "timezone": frame.timezone,
        "brightness": frame.brightness,
        "category_id": frame.category_id,
        "created_at": iso(frame.created_at),
        "last_seen_at": iso(await _last_seen(session, frame)),
        "brightness": frame.brightness,
        "slideshow_speed": frame.slideshow_speed,
        "slideshow_style": frame.slideshow_style,
        "sleeps_at": frame.sleeps_at,
        "wakes_at": frame.wakes_at,
        "sleep_mode_on": bool(frame.sleep_mode_on),
        "start_week_on": frame.start_week_on,
        "shade_weekends": bool(frame.shade_weekends),
        "dim_past_events": bool(frame.dim_past_events),
        "color_code_multi_profile_events":
            bool(frame.color_code_multi_profile_events),
        "show_countdowns": frame.show_countdowns,
        "schedule_view_days": frame.schedule_view_days,
        "show_caption": bool(frame.show_caption),
        "show_heart": bool(frame.show_heart),
        "blur_effect": bool(frame.blur_effect),
        "side_by_side": bool(frame.side_by_side),
        "current_album_id": frame.current_album_id,
        "nightlight": bool(frame.nightlight),
        "nightlight_brightness": frame.nightlight_brightness,
        "nightlight_color": frame.nightlight_color,
        "sleep_mode": frame.sleep_mode,
        "sleep_sound": frame.sleep_sound,
        "sleep_sound_volume": frame.sleep_sound_volume,
        "start_sound": bool(frame.start_sound),
        # The one app this device runs. Upstream lists several per device; we
        # advertise only `calendar`, which is what `frames/bind` reports.
        "apps": ["calendar"],
    }


@router.get("/frames", response_model=list[FrameOut])
async def list_frames(principal: WebPrincipal = Depends(current_household),
                      session: AsyncSession = Depends(get_session)) -> list[dict]:
    rows = (await session.execute(
        select(Frame).where(Frame.household_id == principal.household_id)
        .order_by(Frame.id)
    )).scalars().all()
    return [await frame_json(session, frame) for frame in rows]


@router.patch("/frames/{frame_id}", response_model=FrameOut)
async def update_frame(frame_id: int, body: FrameUpdate,
                       principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
                       session: AsyncSession = Depends(get_session)) -> dict:
    frame = await _owned(session, principal.household_id, frame_id)
    changes = body.model_dump(exclude_unset=True, exclude_none=True)

    if "name" in changes:
        clash = (await session.execute(
            select(Frame).where(Frame.name == changes["name"], Frame.id != frame.id)
        )).scalars().first()
        # `frames.name` is unique and the device addresses itself by name on
        # every `/hq/frames/{name}/...` call, so a clash would break one of them.
        if clash is not None:
            raise WebError(409, "Another device already has that name.",
                           field="name")

    if changes.get("current_album_id") is not None:
        # Otherwise an id from another household points this frame at photos it
        # may not show — the same ownership rule every other write here follows.
        album = await session.get(Album, changes["current_album_id"])
        if album is None or album.household_id != principal.household_id:
            raise WebError(404, f"No such album: {changes['current_album_id']}.",
                           field="current_album_id")

    for key, value in changes.items():
        if key == "name" or key in _SETTABLE:
            setattr(frame, key, value)
    await session.commit()
    await session.refresh(frame)
    return await frame_json(session, frame)


@router.post("/frames/{frame_id}/release", response_model=FrameOut)
async def release_frame(frame_id: int,
                        principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
                        session: AsyncSession = Depends(get_session)) -> dict:
    """
    Unbind a device.

    **The token stays valid**, matching `/hq/frames/release`. That looks wrong
    and is load-bearing: an earlier revision invalidated it, 274 tests passed,
    and the device showed "Your device needs to be reset to connect to
    Skylight". Do not turn this into a revoke.
    """
    frame = await _owned(session, principal.household_id, frame_id)
    frame.released = True
    await session.commit()
    await session.refresh(frame)
    return await frame_json(session, frame)


class DeletedOut(BaseModel):
    deleted: int


@router.delete("/frames/{frame_id}", response_model=DeletedOut)
async def delete_frame(
    frame_id: int, force: bool = False,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Remove a device for good, with its status reports and OAuth grants.

    Distinct from `release`, which unbinds a frame and deliberately leaves both
    the row and a working token. Nothing pruned those rows, so a household
    accumulated one per activation — this one reached seven frames for two real
    devices, and clearing it meant a hand-written `DELETE` against the live
    database (#80).

    **A frame holding a live OAuth grant is refused** unless `force=true`,
    because that grant is how a device that has moved to Bearer authenticates:
    deleting it unbinds the panel on the wall, which is precisely the accident
    this endpoint would otherwise make one click away.

    Note what is deliberately *not* used as the safety signal: `released`. It
    means the opposite of what it reads like — the client calls release for the
    binding it is taking *up* — so in this household both live devices were
    `released=1` and every dead one was `released=0`. Pruning on that flag
    deletes the two working devices and keeps the junk.
    """
    frame = await _owned(session, principal.household_id, frame_id)

    grants = (await session.execute(
        select(DeviceAuthorization)
        .where(DeviceAuthorization.frame_id == frame.id)
    )).scalars().all()
    live = [g for g in grants if g.access_token]
    if live and not force:
        raise WebError(
            409,
            f"{frame.name} is still signed in on a device"
            f"{' (' + live[0].hardware + ')' if live[0].hardware else ''}. "
            f"Deleting it will sign that device out. Re-send with force=true if "
            f"that is what you want.")

    for grant in grants:
        await session.delete(grant)
    for report in (await session.execute(
        select(StatusReport).where(StatusReport.frame_id == frame.id)
    )).scalars().all():
        await session.delete(report)
    await session.delete(frame)
    await session.commit()
    return {"deleted": frame_id}


@router.post("/activation_codes", status_code=201, response_model=ActivationCodeOut)
async def create_activation_code(
    body: CodeRequest,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Mint a pairing code — the "Add a Device" button. Replaces `cli new-code`.

    Returned **once**, here. There is no endpoint that reads it back: a pairing
    code is a bearer credential for the whole household, and one that can be
    re-read is one that leaks from any later screen that lists it.
    """
    code = f"{secrets.randbelow(900000) + 100000}"
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=body.hours)
    session.add(ActivationCode(code=code, household_id=principal.household_id,
                               expires_at=expires))
    await session.commit()
    return {"code": code, "expires_at": iso(expires)}


@router.post("/device_authorizations/approve", response_model=ApprovedDeviceOut)
async def approve_device_authorization(
    body: ApproveRequest,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Approve the device grant a frame is showing on screen (#177).

    This is the other half of pairing, and it runs the opposite way round from
    `create_activation_code` above. That one mints a code for a human to type
    into a device; app 26.20.0 never asks for one — it starts a device grant and
    polls — so here the *frame* shows the code and a human confirms it.

    Typing the code is the security control, not a formality: it proves whoever
    approves can physically see the screen. Without it this endpoint would be
    "approve whatever is waiting", which is the hole #177 was filed for.
    """
    code = body.user_code.strip().upper().replace(" ", "")
    # The frame renders it as FHGN-TMNB; people type it either way.
    if "-" not in code and len(code) == 8:
        code = f"{code[:4]}-{code[4:]}"

    auth = (await session.execute(
        select(DeviceAuthorization)
        .where(DeviceAuthorization.user_code == code)
        .where(DeviceAuthorization.household_id == principal.household_id)
        .order_by(DeviceAuthorization.id.desc())
    )).scalars().first()

    if auth is None:
        raise WebError(404, "No device is waiting with that code.",
                       field="user_code")
    if auth.approved_at is not None:
        # Not an error worth failing on: the operator pressed it twice, or the
        # frame already picked the approval up.
        return {"user_code": auth.user_code, "hardware": auth.hardware,
                "already_approved": True}
    if _grant_expired(auth):
        raise WebError(410, "That code has expired — restart pairing on the "
                            "device to get a new one.", field="user_code")

    auth.approved_at = dt.datetime.now(dt.timezone.utc)
    await session.commit()
    return {"user_code": auth.user_code, "hardware": auth.hardware,
            "already_approved": False}
