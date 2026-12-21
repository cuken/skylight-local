"""Device lifecycle: bind, release, settings, status reports."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo
import json
import logging
import secrets

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import current_frame
from ..config import settings
from ..db import get_session
from ..jsonapi import document, resource
from ..models import ActivationCode, Frame, Household, StatusReport, new_token
from ..serializers import frame_resource
from ..reqbody import coerce, parse_body

log = logging.getLogger("skylight_local")

router = APIRouter(prefix="/hq")


def _slug() -> str:
    return f"skylight-local-{secrets.randbelow(9000) + 1000}"


@router.post("/frames/bind")
async def bind(
    code: str = Form(...),
    role: str = Form(default="calendar_or_photo_frame"),
    session: AsyncSession = Depends(get_session),
):
    """Consume a pairing code and issue a device token."""
    now = dt.datetime.now(dt.timezone.utc)
    ac = (
        await session.execute(select(ActivationCode).where(ActivationCode.code == code))
    ).scalar_one_or_none()
    if ac is None or ac.consumed_at is not None:
        raise HTTPException(422, detail={"errors": ["Invalid or already-used activation code."]})
    if ac.expires_at is not None and ac.expires_at.replace(tzinfo=dt.timezone.utc) < now:
        raise HTTPException(422, detail={"errors": ["Activation code has expired."]})

    household = await session.get(Household, ac.household_id)
    frame = Frame(name=_slug(), household_id=household.id, token=new_token(),
                  timezone=household.timezone)
    session.add(frame)
    ac.consumed_at = now
    await session.commit()
    await session.refresh(frame)

    return document(
        frame_resource(frame, include_token=True),
        meta={"apps": ["calendar"], "country_code": "US"},
    )


@router.post("/frames/release")
async def release(frame: Frame = Depends(current_frame),
                  session: AsyncSession = Depends(get_session)):
    """
    Unbind the device from its household.

    **The token stays valid.** That looks wrong — a released frame keeps
    authenticating and just sees an empty household — but it is what upstream
    does and the client depends on it.

    Observed against the real client (2026-08-07): on activating a new binding
    the app calls `release` to clean up its previous one, sending the token it
    *currently* holds — the new one. Invalidating here 401s every subsequent
    request and the app shows "Your device needs to be reset to connect to
    Skylight". An earlier revision did exactly that; 274 unit tests passed while
    the device was unusable.

    Do not "fix" this without testing against a real client.
    """
    frame.released = True
    await session.commit()
    return document(frame_resource(frame))


@router.get("/frames/timezone", include_in_schema=False)
async def timezone_lookup():
    """
    The device's geo-IP timezone lookup, run during setup.

    **Unauthenticated on purpose.** The capture shows this going out with no
    Authorization header at all and returning 200 -- a freshly-reset device has
    no credentials yet. We were requiring auth and answering 401, which the
    device reports to the user as "no internet", blocking activation.

    The client's TimeZoneData declares SEVEN fields -- id, lat, lng,
    country_code, city, state_prov, country_name -- all required and all bare
    (non-nullable), with lat/lng as Float (`k0`). We previously sent null
    lat/lng/city and omitted state_prov/country_name entirely, so even once
    authenticated the payload could not be parsed.

    We cannot geo-locate, so the values come from settings rather than a guess.
    `current_time`/`gmt_offset`/`code` are extra keys upstream also sends and
    the client ignores; `id` is the IANA zone name, not a row id.
    """
    zone = settings.local_timezone
    try:
        now = dt.datetime.now(ZoneInfo(zone))
    except Exception:                      # bad SKYLIGHT_TIMEZONE -> stay usable
        zone, now = "UTC", dt.datetime.now(dt.timezone.utc)
    offset = int((now.utcoffset() or dt.timedelta()).total_seconds())
    return document(
        resource("timezone", zone, {
            "id": zone,
            "current_time": now.isoformat(timespec="seconds"),
            "gmt_offset": offset,
            "code": "",
            "lat": settings.local_lat,
            "lng": settings.local_lng,
            "country_code": settings.local_country_code,
            "city": settings.local_city,
            "state_prov": settings.local_state,
            "country_name": settings.local_country,
        })
    )


@router.post("/status_reports")
async def status_reports(request: Request, session: AsyncSession = Depends(get_session)):
    """
    Telemetry *and* the update channel.

    Deliberately unauthenticated, matching upstream — the device posts this
    before it has credentials. Returning null for every `next_*` pins the app
    on its current build, which is the whole point of self-hosting.
    """
    form = dict(await request.form())
    serial = form.get("serial_number")
    session.add(StatusReport(serial_number=serial, payload=json.dumps(form, default=str)))
    await session.commit()

    return {
        "data": resource("status_report", 1, {
            "application_version_code": form.get("application_version_code"),
            "watchdog_version_code": form.get("watchdog_version_code"),
            "skyboard_version_code": form.get("skyboard_version_code"),
            "os_build_version": form.get("os_build_version"),
            "serial_number": serial,
            "manufacturer": form.get("manufacturer"),
            "os_api_level": form.get("os_api_level"),
            "abi": form.get("abi"),
            "disk_used_mb": form.get("disk_used_mb"),
            "disk_total_mb": form.get("disk_total_mb"),
            "ram_used_mb": form.get("ram_used_mb"),
            "ram_total_mb": form.get("ram_total_mb"),
            "device_uptime_seconds": form.get("device_uptime_seconds"),
            "app_timezone": form.get("app_timezone"),
        }),
        "meta": {
            "poll_interval_minutes": settings.poll_interval_minutes,
            "next_application_version": None,
            "next_watchdog_version": None,
            "next_skyboard_version": None,
            "next_firmware_ota_package": None,
            "reinstall_application": False,
        },
    }


# ---- per-frame settings -----------------------------------------------------
# The client treats each of these as a full device refresh, so they all return
# the same payload.

_SETTABLE = {
    "brightness", "slideshow_speed", "slideshow_style", "sleeps_at", "wakes_at",
    "currently_sleeping", "sleep_mode_on", "sleep_mode", "sleep_sound",
    "sleep_sound_volume", "start_sound", "show_caption", "show_heart",
    "blur_effect", "current_album_id", "side_by_side", "nightlight",
    "nightlight_brightness", "nightlight_color", "timezone", "category_id",
    "start_week_on", "shade_weekends", "dim_past_events",
    "color_code_multi_profile_events", "show_countdowns", "schedule_view_days",
}


async def _apply(request: Request, frame: Frame, session: AsyncSession) -> dict:
    try:
        body = await parse_body(request)
    except Exception:
        body = dict(await request.form())
    if isinstance(body, dict):
        for k, v in body.items():
            if k in _SETTABLE:
                setattr(frame, k, v)
        await session.commit()
    return document(frame_resource(frame))


def _guard(frame: Frame, name: str) -> None:
    """
    The path name is **advisory**. The token is the credential.

    This used to 403 on a mismatch, which made renaming a device brick it. The
    device caches its name at bind time and puts it in the path of every
    `/hq/frames/{name}/...` call; rename it from the web UI and every one of
    those calls 403s, with nothing on the device to re-learn the new name from.
    Observed live on 2026-08-10: renaming one frame took that device from 200 to
    403 on `/show`, `/household_config` and `/event_notification_settings`
    immediately, while the frame that had not been renamed carried on fine.

    The check was never protecting anything. Every handler here operates on
    `frame` — resolved from the token by `current_frame` — and not one of them
    looks a frame up by the path segment. So a token presenting another frame's
    name could not read or write that frame's data even before this change; it
    just got a 403 instead of its own data. Dropping the failure removes a
    self-inflicted outage and gives up no isolation.

    Logged rather than silent: a persistent mismatch means some device is
    carrying a stale name, which is worth seeing even though it is now
    harmless.
    """
    if frame.name != name:
        log.info("frame %s addressed itself as %r; using the token's frame",
                 frame.name, name)


@router.get("/frames/{name}/show")
async def show(name: str, frame: Frame = Depends(current_frame)):
    _guard(frame, name)
    return document(frame_resource(frame))


@router.put("/frames/{name}/settings")
async def put_settings(name: str, request: Request, frame: Frame = Depends(current_frame),
                       session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    return await _apply(request, frame, session)


@router.put("/frames/{name}/notification_config")
async def put_notification_config(name: str, request: Request,
                                  frame: Frame = Depends(current_frame),
                                  session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    return await _apply(request, frame, session)


@router.get("/frames/{name}/event_notification_settings")
async def get_event_notification_settings(name: str, frame: Frame = Depends(current_frame)):
    _guard(frame, name)
    return document(frame_resource(frame))


@router.put("/frames/{name}/event_notification_settings")
async def put_event_notification_settings(name: str, request: Request,
                                          frame: Frame = Depends(current_frame),
                                          session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    return await _apply(request, frame, session)


#: What the frame may write here. Exactly the two attributes the GET has always
#: returned — an allow list rather than "anything on the household", because
#: this is the *device* surface and the household carries settings the frame has
#: no business setting from a toggle screen.
_HOUSEHOLD_SETTABLE = {"disney_profile_pictures", "disney_screensaver"}


def _household_config(hh: Household) -> dict:
    """The document both the GET and the PATCH answer with."""
    return document(resource("household_config", hh.id, {
        "disney_profile_pictures": hh.disney_profile_pictures,
        "disney_screensaver": hh.disney_screensaver,
    }))


@router.get("/frames/{name}/household_config")
async def household_config(name: str, frame: Frame = Depends(current_frame),
                           session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    hh = await session.get(Household, frame.household_id)
    return _household_config(hh)


@router.patch("/frames/{name}/household_config")
async def patch_household_config(name: str, request: Request,
                                 frame: Frame = Depends(current_frame),
                                 session: AsyncSession = Depends(get_session)):
    """
    The write behind *Enable Premium Avatars* and *Cinematic Screensavers* (#192).

    Only the GET existed, so both toggles fell through to the 501 catch-all and
    the frame reported a generic failure. Same shape as `/oauth/authorize_device`
    before #177: a 501 in the log is the quickest way to recognise it.

    **PATCH only, on purpose.** The frame's other sub-resources are `PUT`
    (`settings`, `notification_config`, `event_notification_settings`), so a
    `PUT` here looks like the obvious thing to add as well — but the only
    evidence is five logged `PATCH`es, and adding a method nothing sends is how
    a guess gets mistaken later for a captured fact.

    The body is not in `reference/captures/`: the capture holds `GET`s of this
    path and no write. What *is* captured is the convention every other frame
    write follows — flat fields named exactly as the GET's attributes, form or
    JSON depending on the endpoint — so that is what this accepts, and it logs
    what actually arrived so the assumption can be checked against a real
    device rather than believed.
    """
    _guard(frame, name)
    hh = await session.get(Household, frame.household_id)

    try:
        body = await parse_body(request)
    except Exception:                                     # noqa: BLE001
        body = dict(await request.form())
    if not isinstance(body, dict):
        body = {}

    # Rare (a human tapping a switch) and the one record of a contract we had
    # to infer. Keys and values are booleans; nothing here is a secret.
    log.info("household_config write from %s: %s", frame.name, body)

    for key, value in body.items():
        if key in _HOUSEHOLD_SETTABLE:
            # Through `coerce` rather than `bool()`: the fallback above parses
            # the form without coercion, and `bool("false")` is True — which
            # would turn every attempt to switch these off into switching them
            # on.
            setattr(hh, key, bool(coerce(value)))
    await session.commit()
    return _household_config(hh)


@router.get("/task_notification_settings")
async def task_notification_settings(frame: Frame = Depends(current_frame)):
    return document(resource("task_notification_setting", frame.id,
                             {"task_due": frame.task_due_notifications}))
