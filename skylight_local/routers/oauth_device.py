"""
The modern activation flow -- OAuth 2.0 device authorization (RFC 8628).

App version 26.20.0 does NOT activate via `/hq/frames/bind`. Its `Activation2Api`
runs a four-step flow, and it runs it immediately after network selection:

    POST oauth/authorize_device   -> device_code, user_code, verification_uri_complete, interval
    POST oauth/token              -> access_token, refresh_token, ... (polled)
    POST hq/device/activate       -> household + watchdog_token   (Authorization: Bearer)
    GET  hq/onboarding            -> onboarding_complete

We only ever implemented the legacy bind, so `/oauth/authorize_device` fell
through to the 501 catch-all. The app retried, gave up, and showed its generic
"Something Went Wrong -- try checking your Wi-Fi network" screen. That is the
error that looked for hours like a WiFi problem and never was: the device had
working DNS, working TLS and a reachable server the whole time.

**Approval.** The frame shows its user_code and polls; a human approves the
grant from the web app's "Add a Device", and the next poll succeeds.

This used to auto-approve on creation, on the reasoning that a single-household
local server had nobody to approve to. That was wrong twice over (#177): the web
app *is* the second device, and the effect was that anything able to reach the
server could mint itself a household-bound frame and read the calendar, lists,
meals and photos without anyone touching anything. A Pi that had been on the
network for ten minutes did exactly that.

Note the direction. The operator does not type a code *into* the frame -- app
26.20.0 never prompts for one, it only polls -- so pairing is the frame showing
a code and a human confirming it in the browser, which is what RFC 8628
describes and what `verification_uri_complete` has always pointed at.

Contracts are taken from the client's own kotlinx serializers, not guessed:
  * `ok.b`   user_code, verification_uri_complete, interval, device_code -- all required
  * `OauthTokenResponse`  access_token, token_type, expires_in, refresh_token,
    scope, created_at -- all required
  * `interval`/`expires_in` use DurationSecondsSerializer -> integer SECONDS
  * `created_at` uses InstantSecondsSerializer -> integer EPOCH SECONDS (not ISO)
"""

from __future__ import annotations

import datetime as dt
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import get_session
from ..models import DeviceAuthorization, Frame, Household
from ..reqbody import parse_body as _body
from ..serializers import frame_resource
from .frames import _slug, new_token

router = APIRouter()

# How often the client should poll /oauth/token, in seconds. Kept short so the
# frame lights up promptly once someone approves it.
POLL_INTERVAL_SECONDS = 2
TOKEN_TTL_SECONDS = 315360000          # 10 years; this device should never re-auth

#: How long an unapproved grant stays redeemable. Deliberately not a column on
#: DeviceAuthorization: adding one is a migration, and `created_at` already
#: carries everything needed to answer the question.
GRANT_TTL_SECONDS = 900                # 15 minutes


def _oauth_error(code: str, status: int = 400) -> JSONResponse:
    """
    An RFC 8628 error, shaped the way the client parses it.

    Deliberately a JSONResponse and not an HTTPException: FastAPI renders the
    latter as `{"detail": ...}`, and the client's `OAuthErrorBody` reads `error`
    from the top level. One layer of nesting is the difference between the frame
    waiting politely for approval and showing "Something Went Wrong".
    """
    return JSONResponse(status_code=status, content={"error": code})


def _expired(auth: DeviceAuthorization) -> bool:
    """True once an unapproved grant is too old to redeem."""
    created = auth.created_at
    if created is None:
        return False
    # SQLite hands these back naive; compare in UTC rather than crashing on a
    # naive/aware subtraction (the same trick frames.bind uses on expires_at).
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.timezone.utc)
    age = (dt.datetime.now(dt.timezone.utc) - created).total_seconds()
    return age > GRANT_TTL_SECONDS


def _token() -> str:
    return secrets.token_urlsafe(32)[:43]


def _user_code() -> str:
    """Human-shaped, like upstream's. Never actually typed here -- we auto-approve."""
    alphabet = "BCDFGHJKLMNPQRSTVWXZ"      # no vowels, no ambiguous digits
    return "".join(secrets.choice(alphabet) for _ in range(4)) + "-" + \
           "".join(secrets.choice(alphabet) for _ in range(4))


async def _household(session: AsyncSession) -> Household:
    """
    The household this device joins, creating one on a virgin database.

    The legacy path got a household from the activation code. Nothing issues a
    code in this flow, so a first device on a fresh install would otherwise have
    nothing to join. Later devices land in the same (first) household, which is
    what a single-home server wants.
    """
    h = (await session.execute(select(Household).order_by(Household.id))).scalars().first()
    if h is None:
        h = Household(name="Home", timezone=settings.local_timezone)
        session.add(h)
        await session.commit()
        await session.refresh(h)
    return h


@router.post("/oauth/authorize_device", include_in_schema=False)
async def authorize_device(request: Request,
                           session: AsyncSession = Depends(get_session)):
    """
    Start a device-authorization grant.

    Form-encoded per the client (`@k60.e` + `@k60.c` fields): client_id, scope,
    and the `skylight_api_client_device_*` set. We record what is useful and
    approve immediately.
    """
    body = await _body(request)
    household = await _household(session)

    auth = DeviceAuthorization(
        device_code=_token(),
        user_code=_user_code(),
        household_id=household.id,
        scope=str(body.get("scope") or ""),
        fingerprint=(body.get("skylight_api_client_device_fingerprint") or None),
        hardware=(body.get("skylight_api_client_device_hardware") or None),
        # Left unapproved on purpose (#177). A human approves this from the web
        # app's "Add a Device", which is the whole point of a device grant: the
        # frame is not trusted merely for being able to reach the server.
        approved_at=None,
    )
    session.add(auth)
    await session.commit()
    await session.refresh(auth)

    base = settings.asset_base.rstrip("/")
    return {
        "device_code": auth.device_code,
        "user_code": auth.user_code,
        "verification_uri_complete": f"{base}/activate?user_code={auth.user_code}",
        # DurationSecondsSerializer -> plain integer seconds
        "interval": POLL_INTERVAL_SECONDS,
    }


@router.post("/oauth/token", include_in_schema=False)
async def oauth_token(request: Request,
                      session: AsyncSession = Depends(get_session)):
    """
    Exchange an approved device_code for tokens.

    The client polls this every `interval` seconds while the frame shows its
    user_code. Until someone approves the grant from the web app this answers
    `authorization_pending`, and the client waits and polls again.

    **The error body must be `{"error": "..."}` at the top level.** Not
    `HTTPException(detail=...)`, which FastAPI renders as
    `{"detail": {"error": "..."}}`. `TokenResponseKt.toDeviceTokenPollError`
    deserialises the body straight into `OAuthErrorBody`, a single top-level
    `error` field; nested, it reads null, maps to `UNKNOWN`, and the poll loop
    treats UNKNOWN as terminal — the frame drops to "Something Went Wrong, try
    checking your Wi-Fi network" and restarts the whole grant. Only
    `authorization_pending` and `slow_down` make it wait and retry.
    """
    body = await _body(request)

    # One token endpoint, three grants. The phone app's authorization-code and
    # refresh grants are answered by `mobile_oauth`; the frame's device grant —
    # which sends `device_code` and no `grant_type` the client ever varies — is
    # everything below. Dispatched on what the caller sent rather than split
    # across two paths, because upstream serves one path and the clients choose
    # by body. Imported here rather than at module scope: `mobile_oauth` imports
    # nothing from this module, but keeping the frame's flow free of a
    # start-up-time dependency on the phone's is worth one local import.
    from .mobile_oauth import is_mobile_grant, token_grant

    if is_mobile_grant(body):
        return await token_grant(body, session)

    device_code = body.get("device_code")
    if not device_code:
        return _oauth_error("invalid_request")

    auth = (await session.execute(
        select(DeviceAuthorization).where(
            DeviceAuthorization.device_code == str(device_code))
    )).scalars().first()
    if auth is None:
        return _oauth_error("invalid_grant")
    if auth.approved_at is None:
        if _expired(auth):
            # A user_code that stays redeemable forever is a standing invitation
            # to the household; the client restarts the grant on this error.
            return _oauth_error("expired_token")
        return _oauth_error("authorization_pending")

    if auth.access_token is None:
        auth.access_token = _token()
        auth.refresh_token = _token()
        await session.commit()
        await session.refresh(auth)

    return {
        "access_token": auth.access_token,
        "token_type": "Bearer",
        "expires_in": TOKEN_TTL_SECONDS,          # DurationSeconds -> integer
        "refresh_token": auth.refresh_token,
        "scope": auth.scope or "",
        # InstantSecondsSerializer -> EPOCH SECONDS, not ISO-8601.
        "created_at": int(auth.created_at.replace(
            tzinfo=auth.created_at.tzinfo or dt.timezone.utc).timestamp()),
    }


async def _auth_from_header(request: Request,
                            session: AsyncSession) -> DeviceAuthorization:
    raw = request.headers.get("authorization") or ""
    token = raw.split(None, 1)[1].strip() if " " in raw else raw.strip()
    if not token:
        raise HTTPException(401, detail={"errors": ["Missing bearer token."]})
    auth = (await session.execute(
        select(DeviceAuthorization).where(DeviceAuthorization.access_token == token)
    )).scalars().first()
    if auth is None:
        raise HTTPException(401, detail={"errors": ["Unknown token."]})
    return auth


@router.post("/hq/device/activate", include_in_schema=False)
async def device_activate(request: Request,
                          session: AsyncSession = Depends(get_session)):
    """
    Turn an authorized device into a frame.

    Annotated `@Unauthenticated` on the client, meaning it does not attach the
    usual Basic credentials -- it passes the bearer token from the device grant
    in the Authorization header instead.

    Response per `ok.a`: `data` and `meta` are both required; within attributes
    `name` and `notification_email` are required; `meta.watchdog_token` is
    required.
    """
    auth = await _auth_from_header(request, session)

    frame = None
    if auth.frame_id is not None:
        frame = await session.get(Frame, auth.frame_id)
    if frame is None:
        # Seed the timezone from the household, exactly as `frames.bind` does.
        # Leaving it NULL is not neutral: the device falls back to its own
        # built-in default (observed: `America/Los_Angeles`) and every clock and
        # agenda on the frame is then wrong by that offset, regardless of the
        # Android system timezone. Caught on the Pi 2026-08-07 -- it showed
        # 7:28 PM at 22:28 EDT.
        household = await session.get(Household, auth.household_id)
        frame = Frame(name=_slug(), household_id=auth.household_id,
                      token=new_token(), released=False,
                      timezone=(household.timezone if household else None))
        session.add(frame)
        await session.commit()
        await session.refresh(frame)
        auth.frame_id = frame.id
        await session.commit()

    # include_token is not optional here (#177). Without it the client finishes
    # activation never having been told `frame.token`, and falls back to the
    # only other secret in this response -- `meta.watchdog_token`, which is
    # random and never persisted. It then sends that as its Basic password, so
    # every Basic-authenticated endpoint (calendar_events, albums) 401s while
    # the Bearer-authenticated ones keep working. `frames.bind` has always
    # passed it; the device grant simply forgot to.
    doc = frame_resource(frame, include_token=True)
    attrs = doc.setdefault("attributes", {})
    # `name` and `notification_email` are REQUIRED and non-null on ok.a --
    # frame_resource leaves the email blank, which fails the client's parse.
    attrs["name"] = attrs.get("name") or frame.name
    attrs["notification_email"] = (attrs.get("notification_email")
                                   or f"{frame.name}@ourskylight.com")
    attrs.setdefault("apps", ["calendar"])
    return {
        "data": doc,
        "meta": {
            "country_code": settings.local_country_code,
            # The frame app (26.20.0, ok/a$e$a.smali) stores `meta.watchdog_token`
            # as its HTTP Basic *password* and ignores `data.attributes.token`
            # entirely -- so this MUST be the frame's real token, or every
            # Basic-authenticated /hq endpoint (calendar_events, categories,
            # albums, messages) 401s while Bearer ones keep working. Setting it
            # to `frame.token` is also correct under the older #177 assumption
            # that the client reads `data.attributes.token`, so it is safe
            # regardless of which field a given build actually reads.
            "watchdog_token": frame.token,
        },
    }


@router.get("/hq/onboarding", include_in_schema=False)
async def onboarding():
    """`ok.c` -- a single optional boolean. Nothing here needs onboarding."""
    return {"onboarding_complete": True}
