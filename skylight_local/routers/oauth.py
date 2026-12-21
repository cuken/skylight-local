"""
`POST /hq/oauth_legacy_token_exchange` — trade legacy Basic credentials for a
device-grant token.

**Upstream rejects this call, forever, on this hardware.** The device offers its
legacy credentials here and sends an EMPTY `skylight_api_client_device_
fingerprint`, and upstream answers `422 {"errors": ["Fingerprint is required."]}`
every time. We reproduced that faithfully for a long while, because the status
code matters: an earlier 501 (from the catch-all) is read by the client's
`AuthenticationInterceptor` as a *retryable server fault*, so it spun here and
never issued the feature requests behind it — 9 of 11 requests in one observed
session, with the Lists screen blank because its fetch never fired. 422 is
terminal, so the client proceeds on Basic auth.

**Why the fingerprint is empty, measured 2026-08-08.** Not an emulator quirk —
real hardware does it too. The app derives the fingerprint from
`Build.getSerial()`, which needs `READ_PRIVILEGED_PHONE_STATE`, a
signature|privileged permission granted only to platform-signed apps.
`tools/patch-apk.sh` strips `sharedUserId="android.uid.system"` so the APK will
install at all, so the permission is `granted=false` and the serial is
unreadable — it exists (`ro.serialno`), the app just cannot see it. logcat says
so directly:

    W TelephonyPermissions: reportAccessDeniedToReadIdentifiers:
                            com.skylight:getSerial:-1

`pm grant` cannot fix it ("managed by role"); only a signed ROM can (#33).

**So we stop mimicking the rejection.** Upstream refuses because it wants a real
fingerprint to identify a device in its fleet. We are a single household on a
LAN and have no such need, and the cost of refusing is high: after enough
failures the app puts a permanent *"Your device needs to be reset to connect to
Skylight"* banner on the calendar and offers a **Reset Device** button that
would wipe the pairing.

The exchange therefore succeeds **whenever we can tell which frame is asking**,
and otherwise falls back to the exact 422 as before. That fallback is the safety
property: a client that sends no credentials sees behaviour identical to before
this change.

`auth.py` accepts Bearer as well as Basic, which has to be true *before* this
can be enabled — a client that switches its `Authorization` header to the token
we just issued would otherwise be locked out of every endpoint at once.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Optional

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import parse_basic, parse_bearer
from ..db import get_session
from ..models import DeviceAuthorization, Frame
from ..reqbody import parse_body as _body
from .oauth_device import POLL_INTERVAL_SECONDS, TOKEN_TTL_SECONDS, _token

router = APIRouter(prefix="/hq")

log = logging.getLogger("skylight_local.oauth")


async def _frame_for(authorization: Optional[str],
                     session: AsyncSession) -> Optional[Frame]:
    """The frame these credentials belong to, if we can tell."""
    creds = parse_basic(authorization)
    if creds:
        _user, token = creds
        return (await session.execute(
            select(Frame).where(Frame.token == token)
        )).scalars().first()

    bearer = parse_bearer(authorization)
    if bearer:
        auth = (await session.execute(
            select(DeviceAuthorization)
            .where(DeviceAuthorization.access_token == bearer)
        )).scalars().first()
        if auth is not None and auth.frame_id is not None:
            return await session.get(Frame, auth.frame_id)
    return None


@router.post("/oauth_legacy_token_exchange", include_in_schema=False)
async def oauth_legacy_token_exchange(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    try:
        body = await _body(request)
    except Exception:
        body = None
    fingerprint = (body or {}).get("skylight_api_client_device_fingerprint") \
        if isinstance(body, dict) else None

    frame = await _frame_for(authorization, session)
    if frame is None:
        # Unchanged from before: no identifiable caller, same 422 upstream
        # sends. Keeps this endpoint safe for anything that is not our device.
        log.warning("legacy_token_exchange: no credentials, refusing "
                    "(fingerprint=%r)", fingerprint)
        return JSONResponse({"errors": ["Fingerprint is required."]},
                            status_code=422)

    # Reuse this frame's existing grant if it has one, so repeated exchanges are
    # idempotent and do not accumulate rows -- the client calls this on a timer.
    auth = (await session.execute(
        select(DeviceAuthorization)
        .where(DeviceAuthorization.frame_id == frame.id)
        .order_by(DeviceAuthorization.id)
    )).scalars().first()

    if auth is None:
        auth = DeviceAuthorization(
            device_code=_token(),
            user_code="LEGACY-EXCHANGE",
            household_id=frame.household_id,
            scope="frame",
            frame_id=frame.id,
            approved_at=dt.datetime.now(dt.timezone.utc),
        )
        session.add(auth)
        await session.commit()
        await session.refresh(auth)

    if auth.access_token is None:
        auth.access_token = _token()
        auth.refresh_token = _token()
        await session.commit()
        await session.refresh(auth)

    log.info("legacy_token_exchange: issued a token to frame %s", frame.name)

    created = auth.created_at
    return JSONResponse({
        "access_token": auth.access_token,
        "token_type": "Bearer",
        # DurationSecondsSerializer -> integer seconds, as on /oauth/token.
        "expires_in": TOKEN_TTL_SECONDS,
        "refresh_token": auth.refresh_token,
        "scope": auth.scope or "frame",
        # InstantSecondsSerializer -> EPOCH SECONDS, not ISO-8601.
        "created_at": int(created.replace(
            tzinfo=created.tzinfo or dt.timezone.utc).timestamp()),
        "interval": POLL_INTERVAL_SECONDS,
    })
