"""
A Pushy-compatible registration endpoint (#65).

The client embeds the Pushy SDK, and Skylight points it at their own instance:

    Pushy.setEnterpriseConfig("https://skylight-us-east-1.pushy.me",
                              "ssl://skylight-us-east-1.pushy.me", context)

That call happens on every launch, so the endpoint cannot be changed on the
device — it has to be redirected by DNS, which is a thing we already do for
`app.ourskylight.com`. This module is the API half of what has to answer.

**We are not using Pushy's service.** `refresh.py` explains why we never did:
it is Skylight's paid product and the app's credentials are theirs. That
argument was always against *their instance*, not against the mechanism. Here we
implement the same two calls ourselves, mint our own credentials, and publish
through our own broker.

Why this beats `am broadcast` over adb, which it replaces: it needs no adb
trust, no root on the device, no inbound reachability across a zone boundary,
and no hard-coded device address. The device connects *outbound* to the broker,
which is also the only way an emulator on somebody's laptop can ever be reached
— no server-initiated transport can dial into that.

## The protocol, as the SDK implements it

`POST /register`     -> `{token, auth}`   (`PushyRegistrationResponse`)
`POST /devices/auth` -> `{success}`       (`PushyAuthResponse`)

Then the SDK opens MQTT with `username = token`, `password = auth`, its client
id set to the token, and subscribes to **the topic named after that token**.
Publishing a flat JSON object to that topic delivers every key as an intent
extra, which is how `{"status": "calendar_refresh"}` reaches the app.

## Host gating

These paths sit at the root, not under `/hq` or `/api/v1`, because that is where
the SDK expects them. They are answered **only** when the request arrives for
`settings.pushy_host`, so nothing can reach `/register` through
`skylight.example.com` and mint itself a credential.
"""
from __future__ import annotations

import datetime as dt
import logging
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import get_session
from ..auth import client_ip
from ..models import Household, PushDevice

log = logging.getLogger("skylight_local")

router = APIRouter(tags=["push"])


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _mint_token() -> str:
    """
    A device token: also the MQTT username, client id and topic name.

    Never starts with `BANNED-`; `PushyMqttConnection.connect` treats that
    prefix as "your Pushy account is banned" and throws a fatal exception.
    """
    return secrets.token_hex(16)


def _mint_auth_key() -> str:
    """
    The device's MQTT password.

    **At least 45 characters, and that is a hard requirement.**
    `PushyMqttConnection.connect` logs `authKey.substring(0, 45)` before it
    connects, so a shorter key raises inside the SDK and the connection never
    happens — a failure that presents as a broker problem and is not one.
    """
    key = secrets.token_urlsafe(48)
    assert len(key) >= 45, "auth key must survive the SDK's substring(0, 45)"
    return key


async def _for_pushy_host(host: Optional[str] = Header(default=None)) -> None:
    """
    Answer only for the Pushy hostname.

    These are root paths and would otherwise be reachable through every name
    this container serves. Registration mints a credential, so it gets the
    narrowest door we can give it.
    """
    name = (host or "").split(":")[0].lower()
    if name != settings.pushy_host.lower():
        raise HTTPException(404, detail={"error": "Not found."})


async def _only_household(session: AsyncSession) -> int:
    """
    Which household a registering device belongs to.

    The SDK sends nothing that identifies a household — it registers before the
    frame is even paired — so with one household we use it, and with several we
    refuse rather than guess. Guessing would attach somebody's frame to the
    wrong family's calendar.
    """
    ids = (await session.execute(
        select(Household.id).order_by(Household.id))).scalars().all()
    if not ids:
        raise HTTPException(503, detail={"error": "No household exists yet."})
    if len(ids) > 1:
        raise HTTPException(
            409, detail={"error": "Several households exist; a registering "
                                  "device cannot say which one it belongs to."})
    return ids[0]


class RegistrationRequest(BaseModel):
    """`PushyRegistrationRequest`. Every field optional — none of it is trusted."""
    app: Optional[str] = None
    appId: Optional[str] = None
    androidId: Optional[str] = None
    sdk: Optional[int] = None
    platform: Optional[str] = None


class AuthRequest(BaseModel):
    """`PushyAuthRequest`: the SDK re-validating credentials it already holds."""
    token: Optional[str] = None
    auth: Optional[str] = None
    appId: Optional[str] = None
    androidId: Optional[str] = None
    sdk: Optional[int] = None


@router.post("/register", dependencies=[Depends(_for_pushy_host)])
async def register(body: RegistrationRequest, request: Request,
                   session: AsyncSession = Depends(get_session)) -> dict:
    """
    Issue a device token and auth key.

    Re-registration from the same `androidId` returns the *existing* credential
    rather than minting a second one. The topic is the token, so a new token
    would silently orphan whatever the device was subscribed to and leave us
    publishing into a topic nobody is listening on.
    """
    household_id = await _only_household(session)

    device = None
    if body.androidId:
        device = (await session.execute(
            select(PushDevice).where(PushDevice.android_id == body.androidId)
        )).scalars().first()

    if device is None:
        device = PushDevice(household_id=household_id,
                            token=_mint_token(), auth_key=_mint_auth_key())
        session.add(device)

    device.app_id = body.appId or device.app_id
    device.android_id = body.androidId or device.android_id
    device.platform = body.platform or device.platform
    device.sdk = body.sdk or device.sdk
    device.last_seen_at = _now()
    # The only thing tying this registration to a frame (#195): the SDK sends no
    # frame credential, so the address it came from is the whole of the
    # correlation. Recorded here and on `devices/auth` -- both are the device
    # itself -- and deliberately NOT on the `pushy/mqtt/*` endpoints, which are
    # the **broker** asking us to authorise somebody. Those carry mosquitto's
    # address, and writing it here would make every device look like the broker.
    device.registered_ip = client_ip(request) or device.registered_ip
    await session.commit()

    log.info("push: registered device %s (app %s)", device.token[:8], body.appId)
    # Field names are the SDK's, not ours: `PushyRegistrationResponse` reads
    # `token` and `auth`, and treats a non-empty `error` as fatal.
    return {"token": device.token, "auth": device.auth_key}


@router.post("/devices/auth", dependencies=[Depends(_for_pushy_host)])
async def devices_auth(body: AuthRequest, request: Request,
                       session: AsyncSession = Depends(get_session)) -> dict:
    """
    Confirm a credential the device already holds.

    Answers `{"success": true/false}`. A false here makes the SDK re-register,
    which is the correct recovery if we ever lose the row.
    """
    device = None
    if body.token:
        device = (await session.execute(
            select(PushDevice).where(PushDevice.token == body.token)
        )).scalars().first()

    if device is None or not secrets.compare_digest(body.auth or "",
                                                    device.auth_key):
        log.info("push: auth refused for token %s", (body.token or "")[:8])
        return {"success": False, "error": "Invalid credentials."}

    device.last_seen_at = _now()
    device.registered_ip = client_ip(request) or device.registered_ip
    await session.commit()
    return {"success": True}


# ---------------------------------------------------------------------------
# The broker's auth backend
#
# Mosquitto (via mosquitto-go-auth's HTTP backend) asks us these three
# questions rather than reading a password file. That matters operationally:
# credentials are minted here, in the database, and a password file would have
# to be written by this container and reloaded by that one — cross-container
# file sync and a SIGHUP, for state we already own.
#
# `acc` is the plugin's access code: 1 read, 2 write, 3 readwrite, 4 subscribe.
# ---------------------------------------------------------------------------

READ, WRITE, READWRITE, SUBSCRIBE = 1, 2, 3, 4


class MqttAuthRequest(BaseModel):
    """mosquitto-go-auth's HTTP backend payload. One shape for all three calls."""
    username: Optional[str] = None
    password: Optional[str] = None
    clientid: Optional[str] = None
    topic: Optional[str] = None
    acc: Optional[int] = None


def _allow(ok: bool, why: str = "") -> dict:
    """The plugin's `jsonResponse` shape. 200 either way; `Ok` is the verdict."""
    return {"Ok": ok, "Error": "" if ok else (why or "denied")}


def _is_publisher(username: Optional[str], password: Optional[str]) -> bool:
    """The server's own credential, used to publish to any device's topic."""
    if not settings.mqtt_username or not settings.mqtt_password:
        return False
    return (secrets.compare_digest(username or "", settings.mqtt_username)
            and secrets.compare_digest(password or "", settings.mqtt_password))


@router.post("/pushy/mqtt/user")
async def mqtt_user(body: MqttAuthRequest,
                    session: AsyncSession = Depends(get_session)) -> dict:
    """
    Is this username/password pair allowed to connect?

    Not host-gated, unlike registration: the broker reaches this over the
    internal overlay, and the endpoint only *verifies* a credential — it cannot
    mint one. Anyone able to answer it correctly already holds the secret.
    """
    if _is_publisher(body.username, body.password):
        return _allow(True)

    device = (await session.execute(
        select(PushDevice).where(PushDevice.token == (body.username or ""))
    )).scalars().first()
    if device is None:
        return _allow(False, "unknown token")
    if not secrets.compare_digest(body.password or "", device.auth_key):
        return _allow(False, "bad auth key")

    device.last_seen_at = _now()
    await session.commit()
    return _allow(True)


@router.post("/pushy/mqtt/superuser")
async def mqtt_superuser(body: MqttAuthRequest) -> dict:
    """
    Only the publisher is a superuser.

    A device must never be one: superusers bypass ACLs entirely, and a frame
    that could subscribe to every topic would receive every other device's
    notifications.
    """
    # `compare_digest`, like `_publisher_ok` below it. Only the name is checked
    # here -- the broker has already run the password past `/pushy/mqtt/user` --
    # so this is not a secret comparison in the usual sense, but a plain `==`
    # on a credential is the kind of thing that gets copied into a place where
    # it is one.
    return _allow(bool(settings.mqtt_username)
                  and secrets.compare_digest(body.username or "",
                                             settings.mqtt_username))


@router.post("/pushy/mqtt/acl")
async def mqtt_acl(body: MqttAuthRequest,
                   session: AsyncSession = Depends(get_session)) -> dict:
    """
    May this client use this topic, this way?

    A device may only read the topic named after its own token — which is the
    single topic the SDK subscribes to. Publishing is the server's alone: a
    device that could publish could forge a `calendar_refresh`, or worse a
    payload carrying `data`, to any frame in the house.
    """
    if body.username and settings.mqtt_username and secrets.compare_digest(
            body.username, settings.mqtt_username):
        return _allow(True)

    if body.acc not in (READ, SUBSCRIBE):
        return _allow(False, "devices may not publish")

    device = (await session.execute(
        select(PushDevice).where(PushDevice.token == (body.username or ""))
    )).scalars().first()
    if device is None:
        return _allow(False, "unknown token")
    # The SDK subscribes to `client.getClientId()`, which it set to the token.
    return _allow(body.topic == device.token, "not your topic")
