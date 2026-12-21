from __future__ import annotations

import base64
import datetime as dt
import os
import shutil
import tempfile
from typing import Optional

import pytest
import pytest_asyncio

# Isolate every test run: temp DB, no upstream passthrough, Plus on.
_TMPDIR = tempfile.mkdtemp(prefix="skylight-test-")
os.environ["SKYLIGHT_DB"] = f"sqlite+aiosqlite:///{_TMPDIR}/test.db"
os.environ["SKYLIGHT_PASSTHROUGH"] = "0"
os.environ["SKYLIGHT_PLUS"] = "1"
# No background sync in tests: an asyncio task that talks to the network has no
# business running inside a test process, and the scheduler's own tests drive it
# a round at a time rather than by wall clock.
os.environ["SKYLIGHT_SYNC_ENABLED"] = "0"
# And no test reads the *developer's* photo folder. `media_dir` defaults to
# `~/skylight-photos`, and several endpoints scan it on read — so without this a
# suite run on a machine with real photos in it ingests them into the test
# database, and an assertion about "the messages" silently means something
# different on every machine. Found when the phone app's messages endpoint
# started ingesting too. `test_photos` still points it at its own tmp_path.
os.environ["SKYLIGHT_MEDIA_DIR"] = f"{_TMPDIR}/media"
# A throwaway key, so credential storage is exercised rather than skipped. The
# ciphertext never leaves the temp database.
os.environ.setdefault("SKYLIGHT_SECRET_KEY",
                      "c2t5bGlnaHQtbG9jYWwtdGVzdC1rZXktMzJieXRlcyE=")

import httpx  # noqa: E402
from httpx import ASGITransport  # noqa: E402

from skylight_local import db as dbmod  # noqa: E402
from skylight_local.config import settings  # noqa: E402
from skylight_local.main import create_app  # noqa: E402
from skylight_local.models import ActivationCode, Household  # noqa: E402

settings.database_url = os.environ["SKYLIGHT_DB"]
settings.passthrough = False
settings.plus_enabled = True
settings.media_dir = os.environ["SKYLIGHT_MEDIA_DIR"]

# The web API is closed unless a test opens it — see the `web` fixture. Left
# empty here so a test that forgets to ask for the fixture gets a 401 rather
# than silently inheriting another test's credentials.
settings.web_auth = "static"
settings.web_static_token = ""

WEB_TOKEN = "test-web-token"


#: A database with the schema already built, copied for each test instead of
#: rebuilt. Measured on 2026-08-12: `init_db()` costs ~43 ms per test because it
#: runs `create_all` over 29 tables, which is **half the suite's runtime** —
#: 47 s of 97 s. Copying the finished file costs 0.2 ms.
#:
#: Isolation is unchanged: every test still gets its own file, in its own
#: `tmp_path`. This only changes how that file comes to have tables in it.
#:
#: Built lazily rather than in a session fixture so it needs no event-loop
#: scoping, and once per xdist worker, which is what we want anyway.
_SCHEMA_TEMPLATE: Optional[str] = None


async def _schema_template() -> str:
    """Build the schema once, and hand back a file to copy."""
    global _SCHEMA_TEMPLATE
    if _SCHEMA_TEMPLATE is None:
        holder = tempfile.mkdtemp(prefix="skylight-schema-")
        path = os.path.join(holder, "template.db")
        url = f"sqlite+aiosqlite:///{path}"
        os.environ["SKYLIGHT_DB"] = url
        settings.database_url = url
        await dbmod.reset_engine()
        await dbmod.init_db()
        # Close it before anything copies the file, or the copy can catch a
        # journal that has not been checkpointed.
        await dbmod.reset_engine()
        _SCHEMA_TEMPLATE = path
    return _SCHEMA_TEMPLATE


@pytest_asyncio.fixture
async def app(tmp_path):
    """Fresh database per test — no cross-test bleed."""
    template = await _schema_template()
    path = f"{tmp_path}/test.db"
    shutil.copyfile(template, path)

    url = f"sqlite+aiosqlite:///{path}"
    os.environ["SKYLIGHT_DB"] = url
    settings.database_url = url
    await dbmod.reset_engine()
    return create_app()


@pytest_asyncio.fixture
async def client(app):
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


@pytest_asyncio.fixture
async def household(app):
    async with dbmod.sessionmaker()() as s:
        hh = Household(name="Test House", timezone="America/New_York")
        s.add(hh)
        await s.commit()
        await s.refresh(hh)
        return hh


@pytest_asyncio.fixture
async def activation_code(app, household):
    async with dbmod.sessionmaker()() as s:
        ac = ActivationCode(
            code="123456",
            household_id=household.id,
            expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1),
        )
        s.add(ac)
        await s.commit()
        return "123456"


@pytest_asyncio.fixture
async def web(app, household):
    """
    An authenticated web-API caller: returns headers for the `static` provider.

    The `/api/v1` counterpart of `bound`. Restores the setting afterwards so a
    test that asserts the closed-by-default behaviour is not polluted by
    whichever test ran before it.
    """
    previous_auth, previous_token = settings.web_auth, settings.web_static_token
    settings.web_auth = "static"
    settings.web_static_token = WEB_TOKEN
    try:
        yield {"Authorization": f"Bearer {WEB_TOKEN}"}
    finally:
        settings.web_auth = previous_auth
        settings.web_static_token = previous_token


@pytest_asyncio.fixture
async def bound(client, activation_code):
    """A bound frame: returns (name, token, auth_headers)."""
    r = await client.post(
        "/hq/frames/bind",
        data={"code": activation_code, "role": "calendar_or_photo_frame"},
    )
    assert r.status_code == 200, r.text
    attrs = r.json()["data"]["attributes"]
    token = attrs["token"]
    hdr = {"Authorization": "Basic " + base64.b64encode(f"x:{token}".encode()).decode()}
    return attrs["name"], token, hdr


@pytest.fixture(autouse=True)
def _no_price_list(monkeypatch):
    """
    No test fetches the published price table (#170).

    `services.llm_usage.summary` refreshes rates behind the page load, which
    would make every usage test depend on GitHub being reachable — a suite that
    fails on a train. Blocked here rather than in each test, so a *new* caller
    of `refresh` cannot quietly reintroduce the dependency; the rates tests
    substitute their own payload on top of this.
    """
    async def offline():
        raise RuntimeError("the price list is not fetched in tests")

    monkeypatch.setattr("skylight_local.services.llm_rates._download", offline)


@pytest.fixture(autouse=True)
def _forget_chosen_products():
    """
    The shopping-match cache is module-level and shared by both shops (#131).

    Deliberate in production — two households shopping the same store pay for a
    judgement once between them — and poison in a suite, where it lets one
    test's answer stand in for another's model call. Cleared around every test
    rather than remembered in each one.
    """
    from skylight_local.services import shopping_match

    shopping_match._cache.clear()
    yield
    shopping_match._cache.clear()


@pytest_asyncio.fixture
async def phone(client, household, bound):
    """
    A signed-in **phone app**: returns `(headers, frame_id)`.

    Drives the real thing rather than inserting a token row — the whole
    authorization-code + PKCE flow, through the `static` login page, exactly as
    the app does it. That is what makes this fixture worth having: every test
    that uses it is also a test that sign-in still works end to end.

    Depends on `bound` so there is a frame to address, since `/api` is addressed
    by frame id rather than by the credential.
    """
    import base64
    import hashlib
    import secrets as _secrets

    previous_auth, previous_token = settings.web_auth, settings.web_static_token
    settings.web_auth = "static"
    settings.web_static_token = WEB_TOKEN
    try:
        verifier = base64.urlsafe_b64encode(_secrets.token_bytes(48)).decode().rstrip("=")
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")

        r = await client.get("/oauth/authorize", params={
            "client_id": "skylight-mobile",
            "redirect_uri": "skylight-family://welcome",
            "scope": "everything",
            "response_type": "code",
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        })
        assert r.status_code == 302, r.text
        state = r.headers["location"].split("state=")[1]

        r = await client.post("/auth/session", data={
            "authenticity_token": state, "email": "phone@example.com",
            "password": WEB_TOKEN})
        assert r.status_code == 302, r.text
        code = r.headers["location"].split("code=")[1].split("&")[0]

        r = await client.post("/oauth/token", data={
            "grant_type": "authorization_code", "client_id": "skylight-mobile",
            "code": code, "code_verifier": verifier,
            "redirect_uri": "skylight-family://welcome",
            "skylight_api_client_device_platform": "android"})
        assert r.status_code == 200, r.text
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

        frames = await client.get("/api/frames", headers=headers)
        assert frames.status_code == 200, frames.text
        frame_id = int(frames.json()["data"][0]["id"])
        yield headers, frame_id
    finally:
        settings.web_auth = previous_auth
        settings.web_static_token = previous_token
