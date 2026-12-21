"""
The phone app's browser sign-in — authorization code + PKCE (#254).

Every test here drives real HTTP through the whole flow rather than poking the
tables, because the thing being tested is a protocol: which redirects happen,
what is refused, and whether the code that comes back can actually be spent.

The frame's device grant shares the token endpoint and must be unaffected;
`test_the_device_grant_still_works` is the guard on that.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import secrets

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import MobileAuthorization, User

REDIRECT = "skylight-family://welcome"


def pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


async def start(client, **overrides) -> tuple[str, str]:
    """Begin an authorization and return `(verifier, state)`."""
    verifier, challenge = pkce()
    params = {"client_id": "skylight-mobile", "redirect_uri": REDIRECT,
              "scope": "everything", "response_type": "code",
              "code_challenge_method": "S256", "code_challenge": challenge}
    params.update(overrides)
    r = await client.get("/oauth/authorize", params=params)
    assert r.status_code == 302, r.text
    return verifier, r.headers["location"].split("state=")[1]


async def sign_in(client, state: str, password: str) -> str:
    r = await client.post("/auth/session", data={
        "authenticity_token": state, "email": "phone@example.com",
        "password": password})
    assert r.status_code == 302, r.text
    return r.headers["location"]


@pytest.fixture
def static_auth():
    previous = settings.web_auth, settings.web_static_token
    settings.web_auth, settings.web_static_token = "static", "test-web-token"
    yield "test-web-token"
    settings.web_auth, settings.web_static_token = previous


async def test_the_whole_flow_yields_a_usable_token(client, household, static_auth):
    verifier, state = await start(client)

    page = await client.get(f"/auth/session/new?state={state}")
    assert page.status_code == 200
    assert "authenticity_token" in page.text

    location = await sign_in(client, state, static_auth)
    # The redirect target is a custom scheme, not https — the app registers it
    # and the browser hands off to it. An authorize endpoint unwilling to send
    # a browser there cannot complete this flow at all.
    assert location.startswith("skylight-family://welcome?code=")
    code = location.split("code=")[1].split("&")[0]

    r = await client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": "skylight-mobile",
        "code": code, "code_verifier": verifier, "redirect_uri": REDIRECT,
        "skylight_api_client_device_fingerprint": "11111111-2222-4333-8444-5555",
        "skylight_api_client_device_platform": "android",
        "skylight_api_client_device_name": "sdk_gphone64_arm64",
        "skylight_api_client_device_app_version": "2.18.0"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 86400            # as captured
    assert body["scope"] == "everything"
    assert body["refresh_token"]
    # Epoch seconds, not ISO — the client's InstantSecondsSerializer.
    assert isinstance(body["created_at"], int)

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(MobileAuthorization))).scalars().one()
        assert row.device_platform == "android"
        assert row.device_fingerprint == "11111111-2222-4333-8444-5555"
        assert row.device_app_version == "2.18.0"


async def test_the_app_state_is_echoed_back(client, household, static_auth):
    _verifier, state = await start(client, state="app-state-1")
    location = await sign_in(client, state, static_auth)
    assert "state=app-state-1" in location


async def test_a_wrong_code_verifier_is_refused(client, household, static_auth):
    _verifier, state = await start(client)
    code = (await sign_in(client, state, static_auth)).split("code=")[1].split("&")[0]

    r = await client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": "skylight-mobile",
        "code": code, "code_verifier": "not-the-verifier",
        "redirect_uri": REDIRECT})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


async def test_a_missing_code_verifier_is_accepted(client, household, static_auth):
    """
    Skylight's own app never sends one, so refusing would lock it out.

    It starts the flow with `code_challenge` and `code_challenge_method=S256`
    and then exchanges the code without the verifier — its bundle carries
    expo-auth-session's internal `codeVerifier` field, but the string
    `code_verifier` appears nowhere in it, so the value is never serialised into
    the token request. Upstream issues tokens anyway. Observed against the real
    app on 2026-08-20, which 400'd here until this was relaxed.

    A verifier that *is* sent still has to match; see the test above.
    """
    _verifier, state = await start(client)
    code = (await sign_in(client, state, static_auth)).split("code=")[1].split("&")[0]

    r = await client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": "skylight-mobile",
        "code": code, "redirect_uri": REDIRECT})
    assert r.status_code == 200, r.text
    assert r.json()["token_type"] == "Bearer"


async def test_pkce_is_mandatory(client, household, static_auth):
    """No challenge at all is refused, rather than quietly serving without it."""
    r = await client.get("/oauth/authorize", params={
        "client_id": "skylight-mobile", "redirect_uri": REDIRECT,
        "response_type": "code"})
    assert r.status_code == 302
    assert "error=invalid_request" in r.headers["location"]


async def test_plain_pkce_is_refused(client, household, static_auth):
    """
    A downgrade that still returns a token is worse than no PKCE: it looks like
    the protection is on.
    """
    _v, challenge = pkce()
    r = await client.get("/oauth/authorize", params={
        "client_id": "skylight-mobile", "redirect_uri": REDIRECT,
        "response_type": "code", "code_challenge": challenge,
        "code_challenge_method": "plain"})
    assert r.status_code == 302
    assert "error=invalid_request" in r.headers["location"]


async def test_a_code_may_be_spent_only_once(client, household, static_auth):
    verifier, state = await start(client)
    code = (await sign_in(client, state, static_auth)).split("code=")[1].split("&")[0]
    form = {"grant_type": "authorization_code", "client_id": "skylight-mobile",
            "code": code, "code_verifier": verifier, "redirect_uri": REDIRECT}

    assert (await client.post("/oauth/token", data=form)).status_code == 200
    replay = await client.post("/oauth/token", data=form)
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


async def test_an_expired_code_is_refused(client, household, static_auth):
    verifier, state = await start(client)
    code = (await sign_in(client, state, static_auth)).split("code=")[1].split("&")[0]

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(MobileAuthorization))).scalars().one()
        row.code_issued_at = (dt.datetime.now(dt.timezone.utc)
                              - dt.timedelta(seconds=settings.mobile_code_ttl_seconds + 60))
        await s.commit()

    r = await client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": "skylight-mobile",
        "code": code, "code_verifier": verifier, "redirect_uri": REDIRECT})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


async def test_an_unregistered_redirect_uri_is_answered_not_redirected(
        client, household, static_auth):
    """
    Refused **here**, not by redirecting to the bad URI to say so — otherwise
    reporting the error is itself the open redirect.
    """
    _v, challenge = pkce()
    r = await client.get("/oauth/authorize", params={
        "client_id": "skylight-mobile", "redirect_uri": "https://evil.example/steal",
        "response_type": "code", "code_challenge": challenge,
        "code_challenge_method": "S256"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_request"


async def test_an_unknown_client_is_refused(client, household, static_auth):
    _v, challenge = pkce()
    r = await client.get("/oauth/authorize", params={
        "client_id": "somebody-elses-app", "redirect_uri": REDIRECT,
        "response_type": "code", "code_challenge": challenge,
        "code_challenge_method": "S256"})
    assert r.status_code == 400
    assert r.json()["error"] == "unauthorized_client"


async def test_a_code_cannot_be_spent_by_another_client(client, household,
                                                        static_auth):
    verifier, state = await start(client)
    code = (await sign_in(client, state, static_auth)).split("code=")[1].split("&")[0]
    settings.mobile_client_ids = "skylight-mobile,our-own-shell"
    try:
        r = await client.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": "our-own-shell",
            "code": code, "code_verifier": verifier, "redirect_uri": REDIRECT})
    finally:
        settings.mobile_client_ids = "skylight-mobile"
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


async def test_the_wrong_password_re_renders_the_form(client, household,
                                                      static_auth):
    _verifier, state = await start(client)
    r = await client.post("/auth/session", data={
        "authenticity_token": state, "password": "wrong"})
    # Not a redirect: there is nowhere to redirect to that is not either the app
    # (which would receive a code) or a URL carrying the password.
    assert r.status_code == 200
    assert "not accepted" in r.text


async def test_refresh_yields_a_new_access_token(client, household, static_auth):
    verifier, state = await start(client)
    code = (await sign_in(client, state, static_auth)).split("code=")[1].split("&")[0]
    first = (await client.post("/oauth/token", data={
        "grant_type": "authorization_code", "client_id": "skylight-mobile",
        "code": code, "code_verifier": verifier, "redirect_uri": REDIRECT})).json()

    second = await client.post("/oauth/token", data={
        "grant_type": "refresh_token", "client_id": "skylight-mobile",
        "refresh_token": first["refresh_token"]})
    assert second.status_code == 200
    body = second.json()
    assert body["access_token"] != first["access_token"]
    # Deliberately *not* rotated — see `services.mobile_auth.refresh`.
    assert body["refresh_token"] == first["refresh_token"]

    # And the old access token stops working, so a refresh is a real rotation
    # of the credential that matters.
    stale = await client.get("/api/user",
                             headers={"Authorization": f"Bearer {first['access_token']}"})
    assert stale.status_code == 401


async def test_revoke_kills_the_token(client, household, phone):
    headers, _frame_id = phone
    token = headers["Authorization"].split()[1]
    assert (await client.get("/api/user", headers=headers)).status_code == 200

    r = await client.post("/oauth/revoke", data={"token": token})
    assert r.status_code == 200
    assert (await client.get("/api/user", headers=headers)).status_code == 401

    # RFC 7009: an unknown token is still a 200. Answering otherwise is an
    # oracle for whether a token was ever real.
    assert (await client.post("/oauth/revoke",
                              data={"token": "never-existed"})).status_code == 200


async def test_an_expired_access_token_says_so(client, household, phone):
    headers, _frame_id = phone
    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(MobileAuthorization))).scalars().one()
        row.access_expires_at = (dt.datetime.now(dt.timezone.utc)
                                 - dt.timedelta(minutes=1))
        await s.commit()

    r = await client.get("/api/user", headers=headers)
    assert r.status_code == 401
    # A distinct message, because the app's correct response is to refresh
    # rather than to send somebody back through a browser sign-in.
    assert "expired" in r.json()["detail"]["errors"][0].lower()


async def test_signing_in_twice_is_one_user(client, household, static_auth):
    for _ in range(2):
        verifier, state = await start(client)
        code = (await sign_in(client, state, static_auth)).split("code=")[1].split("&")[0]
        r = await client.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": "skylight-mobile",
            "code": code, "code_verifier": verifier, "redirect_uri": REDIRECT})
        assert r.status_code == 200

    async with dbmod.sessionmaker()() as s:
        users = (await s.execute(select(User))).scalars().all()
        assert len(users) == 1, "one identity, two phones"
        assert (await s.execute(select(MobileAuthorization))).scalars().all().__len__() == 2


async def test_the_login_form_is_absent_under_oidc(client, household):
    """
    Under `oidc` this must not exist. It is a password form on the public origin
    accepting the break-glass credential, which is exactly what that credential
    being reachable only on purpose is supposed to prevent.
    """
    previous = settings.web_auth, settings.web_static_token
    settings.web_auth, settings.web_static_token = "oidc", "test-web-token"
    try:
        assert (await client.get("/auth/session/new?state=x")).status_code == 404
        assert (await client.post("/auth/session",
                                  data={"authenticity_token": "x",
                                        "password": "test-web-token"})).status_code == 404
    finally:
        settings.web_auth, settings.web_static_token = previous


async def test_the_device_grant_still_works(client, household):
    """
    One token endpoint, three grants. The frame's device flow sends no
    `grant_type` the dispatcher recognises and must fall through untouched.
    """
    r = await client.post("/oauth/authorize_device",
                          data={"client_id": "skylight", "scope": "everything"})
    assert r.status_code == 200
    device_code = r.json()["device_code"]

    poll = await client.post("/oauth/token", data={"device_code": device_code})
    assert poll.status_code == 400
    assert poll.json()["error"] == "authorization_pending"
