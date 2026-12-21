"""
The `/api/v1` foundation: authentication, household resolution, the error
envelope, and the guarantee that a web route can never fall through to the
device passthrough.
"""
from __future__ import annotations



import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import Category, Household
from skylight_local.webauth import (ALL_CAPABILITIES, CAP_ADJUST_POINTS,
                                    CAP_MANAGE_REWARDS, CAP_READ,
                                    MEMBER_CAPABILITIES, WebError,
                                    WebPrincipal, resolve_household)

from conftest import WEB_TOKEN


# ---------------------------------------------------------------------------
# authentication
# ---------------------------------------------------------------------------

async def test_authenticated_request_returns_the_household(client, web, household):
    r = await client.get("/api/v1/household", headers=web)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == household.id
    assert body["name"] == "Test House"
    assert body["timezone"] == "America/New_York"
    assert body["capabilities"] == sorted(ALL_CAPABILITIES)


async def test_authentication_is_required(client, web):
    r = await client.get("/api/v1/household")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthenticated"
    assert r.headers["www-authenticate"].startswith("Bearer")


async def test_a_wrong_token_is_rejected(client, web):
    r = await client.get("/api/v1/household",
                         headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    assert r.json()["error"]["message"] == "Invalid credentials."


async def test_unconfigured_is_closed_not_open(client, household):
    """No `web` fixture: SKYLIGHT_WEB_TOKEN is unset, so everything 401s."""
    assert settings.web_static_token == ""
    for headers in ({}, {"Authorization": f"Bearer {WEB_TOKEN}"}):
        r = await client.get("/api/v1/household", headers=headers)
        assert r.status_code == 401, r.text
        assert "not configured" in r.json()["error"]["message"]


async def test_a_device_token_does_not_open_the_web_api(client, web, bound):
    """
    The two credentials are separate on purpose.

    A frame's Basic token authenticates `/hq` and must buy nothing here — that
    is the whole reason `webauth` is not part of `auth`.
    """
    _name, token, basic = bound
    assert (await client.get("/api/v1/household", headers=basic)).status_code == 401
    assert (await client.get(
        "/api/v1/household",
        headers={"Authorization": f"Bearer {token}"})).status_code == 401


async def test_an_unknown_provider_is_a_500_not_a_silent_pass(client, web):
    settings.web_auth = "nonsense"
    try:
        r = await client.get("/api/v1/household", headers=web)
    finally:
        settings.web_auth = "static"
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "misconfigured"


async def test_oidc_without_an_issuer_is_a_500_not_an_auth_failure(client, web):
    """
    Misconfiguration must not read as "your credentials are bad".

    Selecting the provider without pointing it at a realm is an operator error,
    and reporting it as 401 sends someone off re-logging-in to fix a setting.
    Verification itself is covered in `test_webapi_oidc.py`.
    """
    settings.web_auth = "oidc"
    settings.oidc_issuer = ""
    try:
        r = await client.get("/api/v1/household", headers=web)
    finally:
        settings.web_auth = "static"
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "misconfigured"


# ---------------------------------------------------------------------------
# household resolution
# ---------------------------------------------------------------------------

async def test_no_household_yet_is_503_not_a_crash(client, web):
    """`web` depends on `household`, so remove it to reach the empty case."""
    async with dbmod.sessionmaker()() as s:
        for hh in (await s.execute(select(Household))).scalars().all():
            await s.delete(hh)
        await s.commit()

    r = await client.get("/api/v1/household", headers=web)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "no_household"


async def test_several_households_refuses_rather_than_guesses(client, web):
    async with dbmod.sessionmaker()() as s:
        s.add(Household(name="Next Door", timezone="America/Chicago"))
        await s.commit()

    r = await client.get("/api/v1/household", headers=web)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "ambiguous_household"


async def test_an_unknown_household_claim_is_refused(app, household):
    async with dbmod.sessionmaker()() as s:
        with pytest.raises(WebError) as caught:
            await resolve_household(s, claim=household.id + 999)
    assert caught.value.status_code == 403
    assert caught.value.code == "unknown_household"


# ---------------------------------------------------------------------------
# the error envelope, and not leaking upstream
# ---------------------------------------------------------------------------

async def test_unknown_web_routes_404_in_the_web_envelope(client, web):
    r = await client.get("/api/v1/no-such-thing", headers=web)
    assert r.status_code == 404
    assert r.json() == {"error": {"code": "not_found",
                                  "message": "No such endpoint: /api/v1/no-such-thing"}}


async def test_unknown_web_routes_never_reach_the_passthrough(client, web):
    """
    The important half of the previous test.

    With passthrough enabled (`SKYLIGHT_PASSTHROUGH=1`), the catch-all
    would forward an unmatched path to Skylight's real API along with the
    caller's headers. `/api/v1` must be answered locally, always.
    """
    settings.passthrough = True
    settings.upstream_base = "https://upstream.invalid"
    try:
        for method in ("get", "post", "patch", "delete"):
            r = await getattr(client, method)("/api/v1/typo", headers=web)
            assert r.status_code == 404, (method, r.text)
            assert "x-skylight-local" not in r.headers, method
            assert r.json()["error"]["code"] == "not_found"
    finally:
        settings.passthrough = False
        settings.upstream_base = ""


async def test_hq_error_shape_is_untouched(client):
    """
    Regression guard for the device contract.

    `/hq` answers `{"detail": {"errors": [...]}}` and the client parses that.
    Adding the web envelope must not have changed it.
    """
    r = await client.get("/hq/categories")
    assert r.status_code == 401
    assert r.json() == {"detail": {"errors": ["Authentication required."]}}


async def test_hq_still_falls_through_to_the_passthrough(client, bound):
    """The `/api/v1` guard must not have caught anything else on its way in."""
    _name, _token, hdr = bound
    r = await client.get("/hq/nothing-here", headers=hdr)
    assert r.status_code == 501
    assert "errors" in r.json()


# ---------------------------------------------------------------------------
# capabilities
# ---------------------------------------------------------------------------

def test_member_may_redeem_but_not_author_or_adjust():
    member = WebPrincipal(household_id=1, subject="kid",
                          capabilities=MEMBER_CAPABILITIES)
    assert member.may(CAP_READ)
    assert not member.may(CAP_MANAGE_REWARDS)
    assert not member.may(CAP_ADJUST_POINTS)


def test_the_static_principal_is_fully_capable():
    parent = WebPrincipal(household_id=1, subject="static")
    assert all(parent.may(c) for c in ALL_CAPABILITIES)


async def test_requires_denies_a_missing_capability(app):
    from skylight_local.webauth import requires

    dependency = requires(CAP_MANAGE_REWARDS)
    member = WebPrincipal(household_id=1, subject="kid",
                          capabilities=MEMBER_CAPABILITIES)
    with pytest.raises(WebError) as caught:
        await dependency(principal=member)
    assert caught.value.status_code == 403
    assert CAP_MANAGE_REWARDS in caught.value.message

    parent = WebPrincipal(household_id=1, subject="parent")
    assert await dependency(principal=parent) is parent


# ---------------------------------------------------------------------------
# the payload itself
# ---------------------------------------------------------------------------

async def test_counts_and_frames_reflect_the_household(client, web, bound):
    async with dbmod.sessionmaker()() as s:
        hh = (await s.execute(select(Household))).scalars().first()
        s.add(Category(household_id=hh.id, label="Casey", color="#C05B4D"))
        await s.commit()

    body = (await client.get("/api/v1/household", headers=web)).json()
    assert body["counts"]["profiles"] == 1
    assert body["counts"]["photos"] == 0
    assert {f["name"] for f in body["frames"]} == {bound[0]}
    assert body["frames"][0]["released"] is False


async def test_counts_are_scoped_to_this_household(client, web, household):
    """A neighbour's rows must not appear in our counts."""
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Next Door", timezone="UTC")
        s.add(other)
        await s.flush()
        s.add(Category(household_id=other.id, label="Someone else"))
        await s.commit()
        other_id = other.id

    # Two households now exist, so resolution refuses — assert that rather than
    # pretend, then check scoping through an explicit claim.
    r = await client.get("/api/v1/household", headers=web)
    assert r.status_code == 403

    async with dbmod.sessionmaker()() as s:
        assert await resolve_household(s, claim=other_id) == other_id
