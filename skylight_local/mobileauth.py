"""
Phone-app authentication — who is holding the phone, and which household.

The third of three, and deliberately its own module:

    auth.py        which `Frame` sent this — a device token on a wall panel
    webauth.py     which household this browser acts on, with what authority
    mobileauth.py  which **person** this phone is signed in as

They are kept apart for the reason `webauth.py` states: different credentials,
different lifetimes, different blast radius. A phone token must never
authenticate a frame, and a frame token must buy nothing here.

**The `/api` surface is addressed by frame id, not by credential.** That is the
whole difference from `/hq`, where the token *is* the frame. So every handler
resolves `{frame_id}` through `frame_for`, which checks the frame belongs to the
signed-in person's household and 404s otherwise — another household's id is a
404, the same rule both existing surfaces follow.

Errors use `{"detail": {"errors": [...]}}`, matching `/hq` rather than the web
app's envelope: this is a JSON:API surface for a client we do not control, and
the app is known to treat a 401 on `plus_access` as an ordinary cold-start
state rather than a failure.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Optional

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .auth import parse_bearer
from .db import get_session
from .models import Frame, MobileAuthorization, User


def unauthorized(message: str) -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail={"errors": [message]},
        headers={"WWW-Authenticate": 'Bearer realm="skylight-local"'},
    )


def not_found(message: str) -> HTTPException:
    return HTTPException(404, detail={"errors": [message]})


@dataclass(frozen=True)
class MobilePrincipal:
    """Who is acting from a phone, and on which household."""
    user: User
    household_id: int
    authorization: MobileAuthorization

    @property
    def subject(self) -> str:
        return self.user.subject


async def current_user(
    authorization: Optional[str] = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> MobilePrincipal:
    """
    Resolve the phone's bearer token, or 401. The `/api` counterpart of
    `current_frame`.

    An expired access token is a 401 with a distinct message, because the app's
    correct response to it is to refresh rather than to send somebody back
    through a browser sign-in — and "Invalid credentials" for a token that was
    merely old is how a refresh loop turns into a logout loop.
    """
    token = parse_bearer(authorization)
    if not token:
        raise unauthorized("Authentication required.")

    row = (await session.execute(
        select(MobileAuthorization)
        .where(MobileAuthorization.access_token == token)
    )).scalars().first()
    if row is None or row.user_id is None:
        raise unauthorized("Invalid credentials.")

    expires = row.access_expires_at
    if expires is not None:
        if expires.tzinfo is None:                  # SQLite hands back naive
            expires = expires.replace(tzinfo=dt.timezone.utc)
        if expires <= dt.datetime.now(dt.timezone.utc):
            raise unauthorized("Access token has expired; refresh it.")

    user = await session.get(User, row.user_id)
    if user is None:                                # user pruned under a token
        raise unauthorized("Invalid credentials.")

    return MobilePrincipal(user=user,
                           household_id=row.household_id or user.household_id,
                           authorization=row)


async def frame_for(frame_id: int, principal: MobilePrincipal,
                    session: AsyncSession) -> Frame:
    """
    The frame this `/api` path names, if it is the caller's to see.

    Numeric, and it is the ordinary primary key: `Frame.id` is already what
    `frame_resource` puts on the wire as the JSON:API id, it is stable, and it
    is unique across households — so there is nothing a separate external id
    would buy except a second thing to keep in step (#251).
    """
    frame = await session.get(Frame, frame_id)
    if frame is None or frame.household_id != principal.household_id:
        raise not_found("Frame not found.")
    return frame


async def current_frame_scope(
    frame_id: int,
    principal: MobilePrincipal = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> Frame:
    """`Depends` form of `frame_for`, for routes that only need the frame."""
    return await frame_for(frame_id, principal, session)
