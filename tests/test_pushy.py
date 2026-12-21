"""
The Pushy-compatible registration endpoint (#65).

Shapes come from the decompiled SDK's own models — `PushyRegistrationRequest`,
`PushyRegistrationResponse`, `PushyAuthRequest`, `PushyAuthResponse` — not from
a guess about what a push service ought to look like.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import PushDevice

PUSHY = {"Host": "skylight-us-east-1.pushy.me"}


async def test_registration_returns_a_token_and_auth_key(client, household):
    r = await client.post("/register", headers=PUSHY, json={
        "app": "Skylight", "appId": "abc123",
        "androidId": "device-1", "sdk": 10118, "platform": "android"})
    assert r.status_code == 200, r.text
    body = r.json()
    # The SDK reads exactly these two names off the response.
    assert body["token"] and body["auth"]
    assert "error" not in body or not body["error"]


async def test_the_auth_key_survives_the_sdks_substring(client, household):
    """
    `PushyMqttConnection.connect` logs `authKey.substring(0, 45)` *before* it
    connects. A shorter key raises inside the SDK and the device never reaches
    the broker — which would look like a broker fault and would not be one.
    """
    r = await client.post("/register", headers=PUSHY, json={"androidId": "d"})
    assert len(r.json()["auth"]) >= 45


async def test_a_token_is_never_banned_prefixed(client, household):
    """`connect` throws a fatal 'account is banned' on a `BANNED-` prefix."""
    r = await client.post("/register", headers=PUSHY, json={"androidId": "d"})
    assert not r.json()["token"].startswith("BANNED-")


async def test_reregistering_keeps_the_same_token(client, household):
    """
    The topic *is* the token. Minting a second one would orphan the
    subscription the device already holds and leave us publishing where nobody
    is listening.
    """
    first = (await client.post("/register", headers=PUSHY,
                               json={"androidId": "same-device"})).json()
    second = (await client.post("/register", headers=PUSHY,
                                json={"androidId": "same-device"})).json()
    assert first["token"] == second["token"]
    assert first["auth"] == second["auth"]
    async with dbmod.sessionmaker()() as s:
        assert len((await s.execute(select(PushDevice))).scalars().all()) == 1


async def test_a_different_device_gets_its_own_credential(client, household):
    a = (await client.post("/register", headers=PUSHY,
                           json={"androidId": "one"})).json()
    b = (await client.post("/register", headers=PUSHY,
                           json={"androidId": "two"})).json()
    assert a["token"] != b["token"]


async def test_registration_is_not_reachable_on_our_own_hostname(client, household):
    """
    Registration mints a credential, so it answers only for the Pushy hostname.
    Reachable through `skylight.example.com` it would be an open door.
    """
    r = await client.post("/register", json={"androidId": "d"},
                          headers={"Host": "skylight.example.com"})
    assert r.status_code == 404
    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(PushDevice))).scalars().all() == []


async def test_auth_confirms_a_credential_we_issued(client, household):
    issued = (await client.post("/register", headers=PUSHY,
                                json={"androidId": "d"})).json()
    r = await client.post("/devices/auth", headers=PUSHY, json={
        "token": issued["token"], "auth": issued["auth"], "appId": "abc"})
    assert r.status_code == 200
    assert r.json() == {"success": True}


async def test_auth_refuses_a_wrong_key_without_erroring(client, household):
    """
    `{"success": false}` rather than a 4xx: the SDK reads the flag and
    re-registers, which is the recovery we want if a row is ever lost.
    """
    issued = (await client.post("/register", headers=PUSHY,
                                json={"androidId": "d"})).json()
    r = await client.post("/devices/auth", headers=PUSHY, json={
        "token": issued["token"], "auth": "wrong"})
    assert r.status_code == 200
    assert r.json()["success"] is False


async def test_auth_refuses_an_unknown_token(client, household):
    r = await client.post("/devices/auth", headers=PUSHY,
                          json={"token": "nope", "auth": "nope"})
    assert r.json()["success"] is False


async def test_registration_refuses_to_guess_between_households(client, household):
    """
    The SDK registers before the frame is paired and sends nothing that names a
    household. With more than one, guessing would attach a frame to the wrong
    family's calendar.
    """
    from skylight_local.models import Household

    async with dbmod.sessionmaker()() as s:
        s.add(Household(name="Second", timezone="UTC"))
        await s.commit()

    r = await client.post("/register", headers=PUSHY, json={"androidId": "d"})
    assert r.status_code == 409


# ---- the broker's auth backend ---------------------------------------------

@pytest.fixture
def publisher():
    """Give the server its own MQTT credential for the duration of a test."""
    before = (settings.mqtt_username, settings.mqtt_password)
    settings.mqtt_username, settings.mqtt_password = "skylight-local", "publish-me"
    yield {"username": "skylight-local", "password": "publish-me"}
    settings.mqtt_username, settings.mqtt_password = before


async def issue(client) -> dict:
    return (await client.post("/register", headers=PUSHY,
                              json={"androidId": "d"})).json()


async def test_the_broker_accepts_a_credential_we_issued(client, household):
    cred = await issue(client)
    r = await client.post("/pushy/mqtt/user", json={
        "username": cred["token"], "password": cred["auth"],
        "clientid": cred["token"]})
    assert r.status_code == 200 and r.json()["Ok"] is True


async def test_the_broker_rejects_a_bad_password(client, household):
    cred = await issue(client)
    r = await client.post("/pushy/mqtt/user",
                          json={"username": cred["token"], "password": "no"})
    assert r.json()["Ok"] is False


async def test_a_device_may_subscribe_only_to_its_own_topic(client, household):
    """
    The SDK subscribes to `client.getClientId()`, which it set to the token.
    Anything wider would hand one frame every other frame's notifications.
    """
    mine = await issue(client)
    r = await client.post("/pushy/mqtt/acl", json={
        "username": mine["token"], "topic": mine["token"], "acc": 1})
    assert r.json()["Ok"] is True

    r = await client.post("/pushy/mqtt/acl", json={
        "username": mine["token"], "topic": "somebody-elses-token", "acc": 1})
    assert r.json()["Ok"] is False


async def test_a_device_may_never_publish(client, household):
    """
    A device that could publish could forge a `calendar_refresh` — or a payload
    carrying `data` — at any frame in the house.
    """
    mine = await issue(client)
    r = await client.post("/pushy/mqtt/acl", json={
        "username": mine["token"], "topic": mine["token"], "acc": 2})
    assert r.json()["Ok"] is False


async def test_a_device_is_never_a_superuser(client, household, publisher):
    """Superusers bypass ACLs entirely, which would undo the topic rule."""
    mine = await issue(client)
    r = await client.post("/pushy/mqtt/superuser", json={"username": mine["token"]})
    assert r.json()["Ok"] is False


async def test_the_publisher_may_write_any_topic(client, household, publisher):
    r = await client.post("/pushy/mqtt/user", json=publisher)
    assert r.json()["Ok"] is True
    r = await client.post("/pushy/mqtt/acl", json={
        "username": publisher["username"], "topic": "any-device-token", "acc": 2})
    assert r.json()["Ok"] is True
    r = await client.post("/pushy/mqtt/superuser",
                          json={"username": publisher["username"]})
    assert r.json()["Ok"] is True


async def test_no_publisher_configured_means_no_superuser(client, household):
    """Unset credentials must not authenticate an empty username."""
    r = await client.post("/pushy/mqtt/superuser", json={"username": ""})
    assert r.json()["Ok"] is False
    r = await client.post("/pushy/mqtt/user", json={"username": "", "password": ""})
    assert r.json()["Ok"] is False
