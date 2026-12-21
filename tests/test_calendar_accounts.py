"""
Linking external calendar accounts: credentials, the handshake, and `two_way`.

No network anywhere — the Google provider's `transport` seam carries an
`httpx.MockTransport`, so every request is answered from a recorded shape.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json

import httpx
import pytest
from sqlalchemy import select

from skylight_local import crypto
from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import (CalendarAccount, CalendarEvent, Category,
                                   OAuthState, SourceCalendar)
from skylight_local.providers import base as providers
from skylight_local.providers.google_http import google
from skylight_local.services import calendar_accounts as accounts

CAL_LIST = {
    "items": [
        {"id": "me@example.com", "summary": "Me", "primary": True,
         "accessRole": "owner", "backgroundColor": "#4285f4"},
        {"id": "school@group.calendar.google.com", "summary": "School",
         "accessRole": "reader", "backgroundColor": "#0b8043"},
    ]
}


def responder(routes):
    """A MockTransport answering by URL substring, recording what it was asked."""
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        for fragment, make in routes.items():
            if fragment in str(request.url):
                return make(request) if callable(make) else make
        return httpx.Response(404, json={"error": {"message": "no route"}})

    return httpx.MockTransport(handle), seen


@pytest.fixture(autouse=True)
def google_configured():
    """Credentials present, and the transport reset between tests."""
    before = (settings.google_client_id, settings.google_client_secret,
              settings.public_base)
    settings.google_client_id = "client-id.apps.googleusercontent.com"
    settings.google_client_secret = "client-secret"
    settings.public_base = "https://skylight.example"
    yield
    (settings.google_client_id, settings.google_client_secret,
     settings.public_base) = before
    google.transport = None


# ---- credentials at rest ----------------------------------------------------

def test_a_credential_round_trips():
    assert crypto.decrypt(crypto.encrypt("refresh-token")) == "refresh-token"
    assert crypto.encrypt(None) is None and crypto.decrypt(None) is None


def test_ciphertext_does_not_contain_the_secret():
    assert "refresh-token" not in crypto.encrypt("refresh-token")


def test_without_a_key_it_refuses_rather_than_storing_plaintext():
    """
    The whole point. A plaintext fallback would put a standing grant to
    somebody's calendar into every fifteen-minute backup, and nothing about the
    running system would look any different afterwards.
    """
    before = settings.secret_key
    settings.secret_key = ""
    try:
        assert crypto.configured() is False
        with pytest.raises(crypto.SecretUnavailable):
            crypto.encrypt("refresh-token")
    finally:
        settings.secret_key = before


def test_key_rotation_reads_the_old_and_writes_the_new():
    from cryptography.fernet import Fernet

    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    before = settings.secret_key
    try:
        settings.secret_key = old
        ciphertext = crypto.encrypt("refresh-token")

        # Newest first: the old key still opens what it wrote.
        settings.secret_key = f"{new},{old}"
        assert crypto.decrypt(ciphertext) == "refresh-token"

        rotated = crypto.rotate(ciphertext)
        settings.secret_key = new              # drop the old key entirely
        assert crypto.decrypt(rotated) == "refresh-token"
        with pytest.raises(crypto.SecretUndecryptable):
            crypto.decrypt(ciphertext)
    finally:
        settings.secret_key = before


# ---- the handshake ----------------------------------------------------------

async def test_connect_returns_an_authorization_url(client, web, household):
    r = await client.post("/api/v1/calendar_accounts/connect", headers=web,
                          json={"provider": "google"})
    assert r.status_code == 200, r.text
    url = r.json()["authorize_url"]
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    # Without both of these Google issues no refresh token, and background sync
    # dies silently an hour later.
    assert "access_type=offline" in url and "prompt=consent" in url
    assert "code_challenge_method=S256" in url
    assert "calendar.events" in url
    assert "redirect_uri=https%3A%2F%2Fskylight.example" in url


async def test_connect_refuses_when_credentials_cannot_be_stored(client, web,
                                                                 household):
    """Fail before the consent screen, not after: otherwise access is granted
    to a server that then throws the token away."""
    before = settings.secret_key
    settings.secret_key = ""
    try:
        r = await client.post("/api/v1/calendar_accounts/connect", headers=web,
                              json={"provider": "google"})
        assert r.status_code == 422
        assert "SKYLIGHT_SECRET_KEY" in r.json()["error"]["message"]
    finally:
        settings.secret_key = before


# ---- who an account belongs to ---------------------------------------------
#
# `services.profiles.may_manage` established the rule these mirror: being a
# parent is authority over a household, not over a person. A linked calendar
# account is the case it was written for — it holds one person's credentials.

@contextlib.contextmanager
def signed_in_as(subject, capabilities, profile_id=None):
    """Swap the static provider for a principal of our choosing."""
    from skylight_local import webauth

    original = webauth.PROVIDERS["static"]

    async def provider(token, session):
        principal = await original(token, session)
        return webauth.WebPrincipal(
            household_id=principal.household_id, subject=subject,
            roles=frozenset({subject}), capabilities=capabilities,
            profile_id=profile_id)

    webauth.PROVIDERS["static"] = provider
    try:
        yield
    finally:
        webauth.PROVIDERS["static"] = original


async def make_profile(household_id, label, username):
    async with dbmod.sessionmaker()() as s:
        row = Category(household_id=household_id, label=label,
                       web_username=username)
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


async def test_a_member_may_connect_their_own_calendar(client, web, household):
    """
    Not parent-only, deliberately. The alternatives are that nobody else can
    sync their calendar, or that a parent ends up holding everyone's
    credentials — and the second is exactly what the ownership rule exists to
    prevent.
    """
    from skylight_local.webauth import MEMBER_CAPABILITIES

    profile_id = await make_profile(household.id, "Casey", "casey")
    with signed_in_as("casey", MEMBER_CAPABILITIES, profile_id):
        r = await client.post("/api/v1/calendar_accounts/connect", headers=web,
                              json={"provider": "google"})
    assert r.status_code == 200, r.text


async def test_an_account_belongs_to_whoever_connected_it(client, web, household):
    from skylight_local.webauth import MEMBER_CAPABILITIES

    profile_id = await make_profile(household.id, "Casey", "casey")
    with signed_in_as("casey", MEMBER_CAPABILITIES, profile_id):
        account_id, _ = await connect_account(client, web)
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(CalendarAccount, account_id)).owner_profile_id == profile_id


async def test_a_parent_may_not_administer_someone_elses_account(client, web,
                                                                 household):
    """
    The whole point. A parent has `manage_household`, and that is authority over
    frames, activation codes and unclaimed profiles — not over the standing
    grant somebody else gave to their own calendar.
    """
    from skylight_local.webauth import MEMBER_CAPABILITIES, PARENT_CAPABILITIES

    casey = await make_profile(household.id, "Casey", "casey")
    jordan = await make_profile(household.id, "Jordan", "jordan")
    with signed_in_as("casey", MEMBER_CAPABILITIES, casey):
        account_id, _ = await connect_account(client, web)

    with signed_in_as("jordan", PARENT_CAPABILITIES, jordan):
        google.transport, seen = responder(
            {"calendarList": httpx.Response(200, json=CAL_LIST)})
        r = await client.get(f"/api/v1/calendar_accounts/{account_id}/calendars",
                             headers=web)
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "not_your_account"

        r = await client.delete(f"/api/v1/calendar_accounts/{account_id}",
                                headers=web)
        assert r.status_code == 403
        # And it never reached Google on the way to being refused.
        assert seen == []

    async with dbmod.sessionmaker()() as s:
        assert await s.get(CalendarAccount, account_id) is not None


async def test_everyone_can_see_that_an_account_exists(client, web, household):
    """
    Visibility and authority are different questions. Hiding the account would
    make its events look like they came from nowhere; the list says it is there
    and says it is not yours to change.
    """
    from skylight_local.webauth import MEMBER_CAPABILITIES, PARENT_CAPABILITIES

    casey = await make_profile(household.id, "Casey", "casey")
    jordan = await make_profile(household.id, "Jordan", "jordan")
    with signed_in_as("casey", MEMBER_CAPABILITIES, casey):
        account_id, _ = await connect_account(client, web)

    with signed_in_as("jordan", PARENT_CAPABILITIES, jordan):
        r = await client.get("/api/v1/calendar_accounts", headers=web)
    entry = r.json()["accounts"][0]
    assert entry["id"] == account_id
    assert entry["manageable"] is False
    assert entry["owner_profile_id"] == casey


async def test_an_unclaimed_account_is_ordinary_household_management(client, web,
                                                                     household):
    """An account connected by somebody with no linked profile belongs to the
    household, and a parent maintains it the way they maintain a profile."""
    from skylight_local.webauth import PARENT_CAPABILITIES

    account_id, _ = await connect_account(client, web)   # `static`, no profile
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(CalendarAccount, account_id)).owner_profile_id is None

    jordan = await make_profile(household.id, "Jordan", "jordan")
    with signed_in_as("jordan", PARENT_CAPABILITIES, jordan):
        google.transport, _ = responder(
            {"calendarList": httpx.Response(200, json=CAL_LIST)})
        r = await client.get(f"/api/v1/calendar_accounts/{account_id}/calendars",
                             headers=web)
    assert r.status_code == 200, r.text


async def test_a_source_from_someone_elses_account_is_read_but_not_edited(
        client, web, household):
    """
    The split that matters: the household calendar is shared on purpose, so
    everyone reads it. Changing where it comes from reaches into somebody's
    linked account, so that follows the account's owner.
    """
    from skylight_local.webauth import MEMBER_CAPABILITIES, PARENT_CAPABILITIES

    casey = await make_profile(household.id, "Casey", "casey")
    jordan = await make_profile(household.id, "Jordan", "jordan")
    with signed_in_as("casey", MEMBER_CAPABILITIES, casey):
        account_id, _ = await connect_account(client, web)
        google.transport, _ = responder(
            {"calendarList": httpx.Response(200, json=CAL_LIST)})
        r = await client.post(f"/api/v1/calendar_accounts/{account_id}/calendars",
                              headers=web,
                              json={"calendars": [{"remote_id": "me@example.com"}]})
        source_id = r.json()["source_calendars"][0]["id"]

    with signed_in_as("jordan", PARENT_CAPABILITIES, jordan):
        r = await client.get("/api/v1/source_calendars", headers=web)
        assert [s["id"] for s in r.json()["source_calendars"]] == [source_id]

        r = await client.patch(f"/api/v1/source_calendars/{source_id}",
                               headers=web, json={"enabled": False})
        assert r.status_code == 403, r.text
        r = await client.delete(f"/api/v1/source_calendars/{source_id}",
                                headers=web)
        assert r.status_code == 403

    async with dbmod.sessionmaker()() as s:
        assert await s.get(SourceCalendar, source_id) is not None


async def test_break_glass_has_no_authority_over_a_linked_account(client, web,
                                                                   household):
    """
    Stricter than the profile rule, deliberately.

    `static` is one shared secret with no per-person identity, and it exists so
    a broken *profile* link can be repaired. A linked account is not household
    data: it is a standing grant to one person's calendar, and discovery uses
    that grant to enumerate the calendars its owner chose not to import.
    """
    from skylight_local.webauth import MEMBER_CAPABILITIES

    casey = await make_profile(household.id, "Casey", "casey")
    with signed_in_as("casey", MEMBER_CAPABILITIES, casey):
        account_id, _ = await connect_account(client, web)

    # `web` is the static credential, holding every capability there is —
    # including manage_any_profile — and it still cannot touch this.
    google.transport, seen = responder(
        {"calendarList": httpx.Response(200, json=CAL_LIST),
         "revoke": httpx.Response(200, json={})})
    r = await client.get(f"/api/v1/calendar_accounts/{account_id}/calendars",
                         headers=web)
    assert r.status_code == 403, r.text
    r = await client.delete(f"/api/v1/calendar_accounts/{account_id}", headers=web)
    assert r.status_code == 403
    assert seen == [], "the credential was used on the way to being refused"


async def test_deleting_a_profile_disconnects_the_accounts_it_owned(client, web,
                                                                    household):
    """
    Why the override is not needed.

    Without this, deleting the owning profile strands the account: `may_manage`
    refuses anyone who is not the owner, and the owner no longer exists — so it
    sits there forever, handed to Google by the scheduler on a timer, with no
    way to remove it short of editing the database.

    Not reassigned to whoever inherits the chores, either. A refresh token is a
    grant to *that person's* calendar, and moving it is not a transfer anybody
    consented to.
    """
    from skylight_local.services import profiles as profiles_svc
    from skylight_local.webauth import MEMBER_CAPABILITIES

    casey = await make_profile(household.id, "Casey", "casey")
    with signed_in_as("casey", MEMBER_CAPABILITIES, casey):
        account_id, _ = await connect_account(client, web)
        google.transport, _ = responder(
            {"calendarList": httpx.Response(200, json=CAL_LIST)})
        await client.post(f"/api/v1/calendar_accounts/{account_id}/calendars",
                          headers=web,
                          json={"calendars": [{"remote_id": "me@example.com"}]})

    google.transport, seen = responder({"revoke": httpx.Response(200, json={})})
    async with dbmod.sessionmaker()() as s:
        await profiles_svc.delete_profile(s, household.id, casey)

    assert any("revoke" in str(req.url) for req in seen), "did not revoke upstream"
    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(CalendarAccount))).scalars().all() == []
        assert (await s.execute(select(SourceCalendar))).scalars().all() == []


def token_response(**extra):
    body = {"access_token": "at-1", "refresh_token": "rt-1",
            "expires_in": 3600, "scope": "calendar.events"}
    body.update(extra)
    return httpx.Response(200, json=body)


async def connect_account(client, web) -> tuple[int, str]:
    r = await client.post("/api/v1/calendar_accounts/connect", headers=web,
                          json={"provider": "google"})
    state = r.json()["state"]
    google.transport, _ = responder({
        "oauth2.googleapis.com/token": token_response(),
        "calendarList": httpx.Response(200, json=CAL_LIST),
    })
    r = await client.get("/api/v1/calendar_accounts/callback",
                         params={"state": state, "code": "auth-code"})
    assert r.status_code == 303, r.text
    assert "calendar_connect=ok" in r.headers["location"]
    return int(r.headers["location"].split("account=")[1]), state


async def test_a_completed_callback_stores_an_encrypted_account(client, web,
                                                                household):
    account_id, _state = await connect_account(client, web)
    async with dbmod.sessionmaker()() as s:
        account = await s.get(CalendarAccount, account_id)
        assert account.email == "me@example.com"
        assert account.status == "active"
        # Ciphertext in the column, plaintext only through the decrypt path.
        assert "rt-1" not in (account.refresh_token or "")
        assert crypto.decrypt(account.refresh_token) == "rt-1"


async def test_the_api_never_returns_a_token(client, web, household):
    await connect_account(client, web)
    r = await client.get("/api/v1/calendar_accounts", headers=web)
    body = json.dumps(r.json())
    assert "rt-1" not in body and "at-1" not in body
    assert "token" not in body


async def test_a_state_is_single_use(client, web, household):
    _account_id, state = await connect_account(client, web)
    r = await client.get("/api/v1/calendar_accounts/callback",
                         params={"state": state, "code": "auth-code"})
    assert r.status_code == 303
    assert "calendar_connect=failed" in r.headers["location"]


async def test_an_expired_state_is_refused(client, web, household):
    r = await client.post("/api/v1/calendar_accounts/connect", headers=web,
                          json={"provider": "google"})
    state = r.json()["state"]
    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(
            select(OAuthState).where(OAuthState.state == state))).scalar_one()
        row.expires_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
        await s.commit()

    google.transport, _ = responder({"token": token_response()})
    r = await client.get("/api/v1/calendar_accounts/callback",
                         params={"state": state, "code": "auth-code"})
    assert "calendar_connect=failed" in r.headers["location"]


async def test_an_unknown_state_never_reaches_the_provider(client, web, household):
    google.transport, seen = responder({"token": token_response()})
    r = await client.get("/api/v1/calendar_accounts/callback",
                         params={"state": "not-a-real-state", "code": "x"})
    assert "calendar_connect=failed" in r.headers["location"]
    assert seen == []


async def test_a_missing_refresh_token_fails_the_connect_loudly(client, web,
                                                                household):
    """
    An access-token-only grant syncs for an hour and then stops, with nothing
    in any response to say why. Better to refuse and say what to do.
    """
    r = await client.post("/api/v1/calendar_accounts/connect", headers=web,
                          json={"provider": "google"})
    state = r.json()["state"]
    google.transport, _ = responder({
        "token": httpx.Response(200, json={"access_token": "at-1",
                                           "expires_in": 3600}),
        "calendarList": httpx.Response(200, json=CAL_LIST),
    })
    r = await client.get("/api/v1/calendar_accounts/callback",
                         params={"state": state, "code": "auth-code"})
    assert "calendar_connect=refused" in r.headers["location"]
    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(CalendarAccount))).scalars().all() == []


async def test_reconnecting_updates_rather_than_duplicating(client, web, household):
    first, _ = await connect_account(client, web)
    second, _ = await connect_account(client, web)
    assert first == second
    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(CalendarAccount))).scalars().all()
        assert len(rows) == 1


# ---- discovery and linking --------------------------------------------------

async def test_discovery_lists_calendars_and_flags_what_can_be_written(client,
                                                                      web,
                                                                      household):
    account_id, _ = await connect_account(client, web)
    google.transport, _ = responder({"calendarList": httpx.Response(200, json=CAL_LIST)})
    r = await client.get(f"/api/v1/calendar_accounts/{account_id}/calendars",
                         headers=web)
    assert r.status_code == 200, r.text
    by_id = {c["remote_id"]: c for c in r.json()["calendars"]}
    assert by_id["me@example.com"]["can_write"] is True
    # Read-only access to a shared calendar is the common case, not an edge one.
    assert by_id["school@group.calendar.google.com"]["can_write"] is False
    assert all(c["imported"] is False for c in by_id.values())


async def test_linking_creates_one_source_per_selection(client, web, household):
    account_id, _ = await connect_account(client, web)
    async with dbmod.sessionmaker()() as s:
        category = Category(household_id=household.id, label="Alex")
        s.add(category)
        await s.commit()
        await s.refresh(category)

    google.transport, _ = responder({"calendarList": httpx.Response(200, json=CAL_LIST)})
    r = await client.post(f"/api/v1/calendar_accounts/{account_id}/calendars",
                          headers=web, json={"calendars": [
                              {"remote_id": "me@example.com",
                               "category_id": category.id,
                               "direction": "two_way"},
                              {"remote_id": "school@group.calendar.google.com"},
                          ]})
    assert r.status_code == 201, r.text
    rows = r.json()["source_calendars"]
    assert [row["direction"] for row in rows] == ["two_way", "one_way"]
    async with dbmod.sessionmaker()() as s:
        stored = (await s.execute(select(SourceCalendar))).scalars().all()
        assert {row.remote_id for row in stored} == {
            "me@example.com", "school@group.calendar.google.com"}
        assert all(row.calendar_account_id == account_id for row in stored)
        # No cursor yet, so the first round has to be a full enumeration.
        assert all(row.sync_token is None for row in stored)


async def test_two_way_is_refused_for_a_read_only_calendar(client, web, household):
    """
    `two_way` promises the edit reaches the calendar. On a calendar you can only
    read, it cannot — and the old behaviour was to accept it, mark the events
    editable and revert them on the next sync.
    """
    account_id, _ = await connect_account(client, web)
    google.transport, _ = responder({"calendarList": httpx.Response(200, json=CAL_LIST)})
    r = await client.post(f"/api/v1/calendar_accounts/{account_id}/calendars",
                          headers=web, json={"calendars": [
                              {"remote_id": "school@group.calendar.google.com",
                               "direction": "two_way"}]})
    assert r.status_code == 422, r.text
    assert "reader" in r.json()["error"]["message"]


async def test_linking_an_unknown_calendar_is_refused(client, web, household):
    account_id, _ = await connect_account(client, web)
    google.transport, _ = responder({"calendarList": httpx.Response(200, json=CAL_LIST)})
    r = await client.post(f"/api/v1/calendar_accounts/{account_id}/calendars",
                          headers=web,
                          json={"calendars": [{"remote_id": "someone-elses@x"}]})
    assert r.status_code == 422


async def test_another_households_account_is_a_404(client, web, household):
    account_id, _ = await connect_account(client, web)
    async with dbmod.sessionmaker()() as s:
        account = await s.get(CalendarAccount, account_id)
        account.household_id = account.household_id + 999
        await s.commit()
    r = await client.get(f"/api/v1/calendar_accounts/{account_id}/calendars",
                         headers=web)
    assert r.status_code == 404


# ---- disconnecting ----------------------------------------------------------

async def test_disconnect_revokes_and_removes_what_it_imported(client, web,
                                                               household):
    account_id, _ = await connect_account(client, web)
    google.transport, _ = responder({"calendarList": httpx.Response(200, json=CAL_LIST)})
    await client.post(f"/api/v1/calendar_accounts/{account_id}/calendars",
                      headers=web,
                      json={"calendars": [{"remote_id": "me@example.com"}]})

    async with dbmod.sessionmaker()() as s:
        source = (await s.execute(select(SourceCalendar))).scalars().first()
        s.add(CalendarEvent(household_id=household.id, uid="a@g", summary="Standup",
                            starts_at=dt.datetime(2026, 10, 6, 13, tzinfo=dt.timezone.utc),
                            source_calendar_id=source.id))
        await s.commit()

    google.transport, seen = responder({"revoke": httpx.Response(200, json={})})
    r = await client.delete(f"/api/v1/calendar_accounts/{account_id}", headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["source_calendars_removed"] == 1
    assert any("revoke" in str(req.url) for req in seen), "did not revoke upstream"

    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(CalendarAccount))).scalars().all() == []
        assert (await s.execute(select(SourceCalendar))).scalars().all() == []
        # Imported events hold no local edits, so leaving them would strand
        # un-deletable rows pointing at an account that no longer exists.
        assert (await s.execute(select(CalendarEvent))).scalars().all() == []


async def test_disconnect_completes_even_if_revocation_fails(client, web, household):
    account_id, _ = await connect_account(client, web)

    def explode(request):
        raise httpx.ConnectError("google unreachable")

    google.transport, _ = responder({"revoke": explode})
    r = await client.delete(f"/api/v1/calendar_accounts/{account_id}", headers=web)
    assert r.status_code == 200
    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(CalendarAccount))).scalars().all() == []


# ---- refresh and reauth -----------------------------------------------------

async def test_an_expired_access_token_is_refreshed_transparently(client, web,
                                                                  household):
    account_id, _ = await connect_account(client, web)
    async with dbmod.sessionmaker()() as s:
        account = await s.get(CalendarAccount, account_id)
        account.token_expires_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)
        await s.commit()

    google.transport, seen = responder({
        "oauth2.googleapis.com/token": token_response(access_token="at-2",
                                                      refresh_token=None),
        "calendarList": httpx.Response(200, json=CAL_LIST),
    })
    r = await client.get(f"/api/v1/calendar_accounts/{account_id}/calendars",
                         headers=web)
    assert r.status_code == 200
    assert any("token" in str(req.url) for req in seen)
    async with dbmod.sessionmaker()() as s:
        account = await s.get(CalendarAccount, account_id)
        assert crypto.decrypt(account.access_token) == "at-2"
        # Google does not reissue a refresh token; the stored one must survive.
        assert crypto.decrypt(account.refresh_token) == "rt-1"


async def test_a_revoked_refresh_token_flips_to_needs_reauth_and_stops(client,
                                                                       web,
                                                                       household):
    account_id, _ = await connect_account(client, web)
    async with dbmod.sessionmaker()() as s:
        account = await s.get(CalendarAccount, account_id)
        account.token_expires_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)
        await s.commit()

    google.transport, seen = responder({
        "oauth2.googleapis.com/token": httpx.Response(
            400, json={"error": "invalid_grant",
                       "error_description": "Token has been expired or revoked."}),
    })
    r = await client.get(f"/api/v1/calendar_accounts/{account_id}/calendars",
                         headers=web)
    assert r.status_code == 409
    async with dbmod.sessionmaker()() as s:
        account = await s.get(CalendarAccount, account_id)
        assert account.status == accounts.STATUS_NEEDS_REAUTH

    # And it does not try again: hammering an auth endpoint with a dead
    # credential is how accounts get locked.
    before = len(seen)
    r = await client.get(f"/api/v1/calendar_accounts/{account_id}/calendars",
                         headers=web)
    assert r.status_code == 409
    assert len(seen) == before


async def test_a_403_is_retryable_and_does_not_mean_reauth(client, web, household):
    """Quota and rate limits arrive as 403 too. Only `invalid_grant` is a dead
    grant, and confusing the two makes people reconnect healthy accounts."""
    account_id, _ = await connect_account(client, web)
    google.transport, _ = responder({
        "calendarList": httpx.Response(403, json={"error": {"message": "rateLimitExceeded"}}),
    })
    r = await client.get(f"/api/v1/calendar_accounts/{account_id}/calendars",
                         headers=web)
    assert r.status_code == 502
    async with dbmod.sessionmaker()() as s:
        account = await s.get(CalendarAccount, account_id)
        assert account.status == accounts.STATUS_ACTIVE


# ---- provider listing -------------------------------------------------------

async def test_providers_report_why_they_are_unavailable(client, web, household):
    before = settings.google_client_id
    settings.google_client_id = ""
    try:
        r = await client.get("/api/v1/calendar_providers", headers=web)
        entry = next(p for p in r.json()["providers"] if p["provider"] == "google")
        assert entry["available"] is False
        assert "SKYLIGHT_GOOGLE_CLIENT_ID" in entry["unavailable_reason"]
    finally:
        settings.google_client_id = before


def test_the_registry_holds_google():
    assert providers.get("google") is google
    assert providers.supports_writeback("google") is True
    assert providers.supports_writeback("ics") is False


# ---- the URL path -----------------------------------------------------------

async def test_a_calendar_can_be_added_by_url(client, web, household):
    """
    The zero-integration path: no OAuth, no console, no credentials at rest.
    Kept prominent rather than filed under "advanced" — for a lot of households
    a published iCal address is simply the right answer.
    """
    r = await client.post("/api/v1/source_calendars", headers=web, json={
        "url": "webcal://example.invalid/family.ics", "name": "School term dates"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["provider"] == "webcal"
    assert body["name"] == "School term dates"
    # Nothing to write back through, so it is never two-way.
    assert body["direction"] == "one_way"


async def test_a_url_source_cannot_be_made_two_way(client, web, household):
    r = await client.post("/api/v1/source_calendars", headers=web,
                          json={"url": "https://example.invalid/f.ics"})
    source_id = r.json()["id"]
    r = await client.patch(f"/api/v1/source_calendars/{source_id}", headers=web,
                           json={"direction": "two_way"})
    assert r.status_code == 422
    assert "cannot write changes back" in r.json()["error"]["message"]


async def test_a_nonsense_address_is_refused_with_the_field(client, web, household):
    r = await client.post("/api/v1/source_calendars", headers=web,
                          json={"url": "my calendar"})
    assert r.status_code == 422
    assert r.json()["error"]["field"] == "url"


async def test_discovery_refreshes_a_renamed_calendar(client, web, household):
    """
    Renaming a calendar in Google is ordinary. Without this the stored label is
    frozen at whatever it was on the day it was linked, and the list keeps
    showing a name that exists nowhere else.
    """
    account_id, _ = await connect_account(client, web)
    google.transport, _ = responder({"calendarList": httpx.Response(200, json=CAL_LIST)})
    await client.post(f"/api/v1/calendar_accounts/{account_id}/calendars",
                      headers=web,
                      json={"calendars": [{"remote_id": "me@example.com"}]})
    r = await client.get("/api/v1/source_calendars", headers=web)
    assert r.json()["source_calendars"][0]["name"] == "Me"

    renamed = {"items": [dict(CAL_LIST["items"][0], summary="Jordan's calendar",
                              backgroundColor="#b99aff")]}
    google.transport, _ = responder({"calendarList": httpx.Response(200, json=renamed)})
    await client.get(f"/api/v1/calendar_accounts/{account_id}/calendars", headers=web)

    r = await client.get("/api/v1/source_calendars", headers=web)
    row = r.json()["source_calendars"][0]
    assert row["name"] == "Jordan's calendar"
    assert row["color"] == "#b99aff"


async def test_the_return_path_keeps_its_own_query_string(client, web, household):
    """
    The UI carries the chosen sync direction home on `return_to`. Appending the
    outcome with a bare `?` would produce a second question mark and a URL that
    parses to nothing useful.
    """
    r = await client.post("/api/v1/calendar_accounts/connect", headers=web,
                          json={"provider": "google",
                                "return_to": "/app/calendars?direction=two_way"})
    state = r.json()["state"]
    google.transport, _ = responder({
        "oauth2.googleapis.com/token": token_response(),
        "calendarList": httpx.Response(200, json=CAL_LIST),
    })
    r = await client.get("/api/v1/calendar_accounts/callback",
                         params={"state": state, "code": "auth-code"})
    location = r.headers["location"]
    assert location.count("?") == 1, location
    assert "direction=two_way" in location and "calendar_connect=ok" in location


async def test_an_absolute_return_path_is_refused(client, web, household):
    """The callback is unauthenticated by necessity, so an absolute `return_to`
    would make it an open redirect anyone could aim."""
    r = await client.post("/api/v1/calendar_accounts/connect", headers=web,
                          json={"provider": "google",
                                "return_to": "https://evil.example/steal"})
    state = r.json()["state"]
    google.transport, _ = responder({
        "oauth2.googleapis.com/token": token_response(),
        "calendarList": httpx.Response(200, json=CAL_LIST),
    })
    r = await client.get("/api/v1/calendar_accounts/callback",
                         params={"state": state, "code": "auth-code"})
    assert r.headers["location"].startswith("/app/calendars")


async def test_an_email_becomes_a_login_hint(client, web, household):
    r = await client.post("/api/v1/calendar_accounts/connect", headers=web,
                          json={"provider": "google",
                                "login_hint": "someone@gmail.com"})
    assert "login_hint=someone%40gmail.com" in r.json()["authorize_url"]


async def test_a_group_calendar_never_renders_as_a_hash(client, web, household):
    """
    A Google group calendar's address is a 64-character opaque id. `display_name`
    is normally set at link time, but a row that predates it must still be
    readable — a list of hashes is not a list.
    """
    from skylight_local.models import SourceCalendar

    async with dbmod.sessionmaker()() as s:
        s.add(SourceCalendar(
            household_id=household.id, provider="google",
            remote_id="0000000000000000000000000000000000000000000000@group.calendar.google.com",
            enabled=True))
        await s.commit()

    r = await client.get("/api/v1/source_calendars", headers=web)
    assert r.json()["source_calendars"][0]["name"] == "Shared calendar"


async def test_removing_a_calendar_takes_its_queued_changes_with_it(client, web,
                                                                    household):
    """
    Otherwise the drain rediscovers a source that is gone and records a failure
    against it, which reads as "syncing is broken" rather than "you removed a
    calendar". The count is reported because these were real local edits that
    never reached the provider.
    """
    from skylight_local.models import CalendarWriteback

    account_id, _ = await connect_account(client, web)
    google.transport, _ = responder({"calendarList": httpx.Response(200, json=CAL_LIST)})
    r = await client.post(f"/api/v1/calendar_accounts/{account_id}/calendars",
                          headers=web, json={"calendars": [
                              {"remote_id": "me@example.com", "direction": "two_way"}]})
    source_id = r.json()["source_calendars"][0]["id"]

    async with dbmod.sessionmaker()() as s:
        event = CalendarEvent(
            household_id=household.id, uid="local-1", summary="Dentist",
            starts_at=dt.datetime(2026, 11, 3, 14, tzinfo=dt.timezone.utc),
            source_calendar_id=source_id)
        s.add(event)
        await s.commit()
        await s.refresh(event)
        from skylight_local.services import calendar_writeback
        await calendar_writeback.enqueue(s, event, "create")
        await s.commit()

    r = await client.delete(f"/api/v1/source_calendars/{source_id}", headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["unsent_changes_dropped"] == 1
    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(CalendarWriteback))).scalars().all() == []
