"""
Frame authentication — HTTP Basic, or a device-grant Bearer token.

Upstream issues a 36-char token at `frames/bind` and thereafter accepts it as
the Basic *password*. The username is whatever the client sends; we don't rely
on it. That is what the device uses today and it stays the primary path.

**Bearer is accepted too, on purpose, before anything needs it.** The client
also runs an OAuth flow (`oauth_device.py`) and periodically offers its legacy
credentials at `oauth_legacy_token_exchange` hoping for a token. If that
exchange is ever made to succeed, the client is likely to switch its
`Authorization` header from Basic to Bearer for *every* subsequent request — and
a server that only understood Basic would turn a working frame into a dead one
at exactly that moment. Accepting both means the switch is a non-event, so the
exchange can be enabled and rolled back independently of this.
"""
from __future__ import annotations

import base64
import datetime as dt
from typing import Optional

from fastapi import Depends, Header, HTTPException, status, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import get_session
from .models import Frame

#: How stale `last_seen_at` may get before it is written again.
#:
#: This runs on *every* authenticated device request and the panel polls
#: constantly, so stamping unconditionally would turn every read into a write.
#: Five minutes is far finer than the question the value answers — "is this
#: device alive, or is it a dead binding from an activation months ago" (#80).
LAST_SEEN_RESOLUTION = dt.timedelta(minutes=5)



def client_ip(request: Request) -> Optional[str]:
    """
    The address this request came from, as the pair to a push registration.

    `X-Forwarded-For` first: uvicorn runs with `--forwarded-allow-ips *` behind
    Traefik on the overlay network, so `request.client` is the ingress for every
    device and would make all frames look like one host. The leftmost entry is
    the original client. Nothing security-relevant hangs off this — it is a hint
    for a diagnostic (#195), never an authorisation input.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first[:45]
    return request.client.host[:45] if request.client else None


async def touch(frame: Frame, session: AsyncSession,
                ip: Optional[str] = None) -> None:
    """Record that this device just spoke to us, at `LAST_SEEN_RESOLUTION`."""
    now = dt.datetime.now(dt.timezone.utc)
    seen = frame.last_seen_at
    if seen is not None and seen.tzinfo is None:
        seen = seen.replace(tzinfo=dt.timezone.utc)   # SQLite hands back naive
    if seen is None or (now - seen) >= LAST_SEEN_RESOLUTION:
        frame.last_seen_at = now
        # Kept on the same schedule rather than written every request: it is
        # the pair to `PushDevice.registered_ip` and only has to be roughly
        # current to answer "did anything from here ever register?" (#195).
        if ip:
            frame.last_seen_ip = ip
        await session.commit()


def parse_basic(header: Optional[str]) -> Optional[tuple[str, str]]:
    if not header or not header.lower().startswith("basic "):
        return None
    try:
        raw = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8", "replace")
    except Exception:
        return None
    if ":" not in raw:
        return None
    user, _, password = raw.partition(":")
    return user, password


def parse_bearer(header: Optional[str]) -> Optional[str]:
    if not header or not header.lower().startswith("bearer "):
        return None
    return header.split(" ", 1)[1].strip() or None


def _unauthorized(message: str) -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail={"errors": [message]},
        headers={"WWW-Authenticate": 'Basic realm="skylight-local"'},
    )


async def current_frame(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Frame:
    """Resolve the authenticated frame from Basic or Bearer credentials, or 401."""
    creds = parse_basic(authorization)
    if creds:
        _user, token = creds
        frame = (
            await session.execute(select(Frame).where(Frame.token == token))
        ).scalar_one_or_none()
        if frame is None:
            raise _unauthorized("Invalid credentials.")
        await touch(frame, session, client_ip(request))
        return frame

    bearer = parse_bearer(authorization)
    if bearer:
        # Imported here rather than at module scope: `models` is shared, but a
        # top-level import of DeviceAuthorization alongside Frame is fine —
        # this is local only to keep the Basic path's imports unchanged.
        from .models import DeviceAuthorization

        auth = (await session.execute(
            select(DeviceAuthorization)
            .where(DeviceAuthorization.access_token == bearer)
        )).scalars().first()
        if auth is not None and auth.frame_id is not None:
            frame = await session.get(Frame, auth.frame_id)
            if frame is not None:
                await touch(frame, session, client_ip(request))
                return frame
        raise _unauthorized("Invalid credentials.")

    raise _unauthorized("Authentication required.")
