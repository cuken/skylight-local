"""
`/api/v1/mailbox` — configuring the Magic Import mailbox from Settings (#148).

The login check is stubbed at `_check_blocking`, so nothing here reaches Gmail;
what is under test is that a credential is validated *before* it is stored,
encrypted once it is, and never comes back out.
"""
from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from skylight_local import crypto
from skylight_local.config import settings as cfg
from skylight_local.db import sessionmaker
from skylight_local.models import MailboxConfig
from skylight_local.services import mailbox as mailbox_service
from skylight_local.webapi import mailbox as mailbox_api

GOOD = {"username": "box@example.net", "password": "abcdabcdabcdabcd",
        "address": "import@example.com"}


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    monkeypatch.setattr(cfg, "secret_key", Fernet.generate_key().decode())


@pytest.fixture
def logins(monkeypatch):
    """Stand in for the IMAP+SMTP check. Records what it was asked to verify."""
    seen = {}

    def fake_check(body):
        seen["username"] = body.username
        seen["imap"] = (body.imap_host, body.imap_port)
        seen["smtp"] = (body.smtp_host, body.smtp_port)

    monkeypatch.setattr(mailbox_api, "_check_blocking", fake_check)
    return seen


@pytest.fixture
def no_env(monkeypatch):
    monkeypatch.setattr(cfg, "mail_username", "")
    monkeypatch.setattr(cfg, "mail_password", "")


# ---- reading ----------------------------------------------------------------

async def test_nothing_configured_says_so(client, web, household, no_env):
    body = (await client.get("/api/v1/mailbox", headers=web)).json()
    assert body["configured"] is False and body["source"] == "none"


async def test_an_environment_mailbox_is_reported_as_such(client, web, household,
                                                          monkeypatch):
    """
    The card needs to say where the settings came from, so somebody editing
    knows they are taking over from the environment rather than shadowing it.
    """
    monkeypatch.setattr(cfg, "mail_username", "env@example.net")
    monkeypatch.setattr(cfg, "mail_password", "envpassword")
    body = (await client.get("/api/v1/mailbox", headers=web)).json()
    assert body["source"] == "environment"
    assert body["username"] == "env@example.net"


async def test_reading_requires_auth(client, household):
    assert (await client.get("/api/v1/mailbox")).status_code == 401


# ---- writing ----------------------------------------------------------------

async def test_saving_validates_before_storing(client, web, household, logins,
                                                no_env):
    r = await client.put("/api/v1/mailbox", headers=web, json=GOOD)
    assert r.status_code == 200
    assert logins["username"] == "box@example.net"
    assert r.json()["source"] == "stored"


async def test_both_protocols_are_checked(client, web, household, logins, no_env):
    """
    A credential that reads but cannot send breaks the proposal reply — the
    half nobody tests by hand — and it would fail silently in a background poll.
    """
    await client.put("/api/v1/mailbox", headers=web, json=GOOD)
    assert logins["imap"] == ("imap.gmail.com", 993)
    assert logins["smtp"] == ("smtp.gmail.com", 587)


async def test_a_refused_login_is_not_stored(client, web, household, no_env,
                                             monkeypatch):
    from skylight_local.webauth import WebError

    def refuse(body):
        raise WebError(422, "IMAP refused that: bad credentials.",
                       code="imap_failed")

    monkeypatch.setattr(mailbox_api, "_check_blocking", refuse)
    r = await client.put("/api/v1/mailbox", headers=web, json=GOOD)
    assert r.status_code == 422

    async with sessionmaker()() as session:
        assert (await session.execute(select(MailboxConfig))).scalars().all() == []


async def test_the_password_is_encrypted_at_rest(client, web, household, logins,
                                                  no_env):
    await client.put("/api/v1/mailbox", headers=web, json=GOOD)
    async with sessionmaker()() as session:
        row = (await session.execute(select(MailboxConfig))).scalar_one()
    assert row.password != GOOD["password"]
    assert crypto.decrypt(row.password) == GOOD["password"]


async def test_the_password_never_comes_back(client, web, household, logins,
                                              no_env):
    """Same rule as CalendarAccount: in no form, redacted or otherwise."""
    r = await client.put("/api/v1/mailbox", headers=web, json=GOOD)
    assert "password" not in json_text(r)
    assert GOOD["password"] not in json_text(r)
    listed = await client.get("/api/v1/mailbox", headers=web)
    assert GOOD["password"] not in json_text(listed)


def json_text(response) -> str:
    return response.text


async def test_saving_twice_updates_one_row(client, web, household, logins,
                                             no_env):
    await client.put("/api/v1/mailbox", headers=web, json=GOOD)
    await client.put("/api/v1/mailbox", headers=web,
                     json={**GOOD, "username": "other@example.net"})
    async with sessionmaker()() as session:
        rows = (await session.execute(select(MailboxConfig))).scalars().all()
    assert len(rows) == 1 and rows[0].username == "other@example.net"


async def test_saving_is_refused_without_an_encryption_key(client, web, household,
                                                            logins, no_env,
                                                            monkeypatch):
    """
    Refusing is the feature. A plaintext app password is not stored once — it
    is in every backup snapshot from then on.
    """
    monkeypatch.setattr(cfg, "secret_key", "")
    r = await client.put("/api/v1/mailbox", headers=web, json=GOOD)
    assert r.status_code == 422
    assert "SKYLIGHT_SECRET_KEY" in r.json()["error"]["message"]


async def test_removing_the_mailbox_falls_back_to_the_environment(
        client, web, household, logins, monkeypatch):
    monkeypatch.setattr(cfg, "mail_username", "env@example.net")
    monkeypatch.setattr(cfg, "mail_password", "envpassword")
    await client.put("/api/v1/mailbox", headers=web, json=GOOD)
    r = await client.delete("/api/v1/mailbox", headers=web)
    assert r.status_code == 200
    assert r.json()["source"] == "environment"


# ---- precedence -------------------------------------------------------------

async def test_the_stored_row_wins_over_the_environment(app, household, logins,
                                                        monkeypatch):
    """
    Same arrangement as `llm_accounts.base_url` over `settings.ollama_url`: an
    env-configured deployment keeps working, and somebody who edits Settings
    gets what they typed.
    """
    monkeypatch.setattr(cfg, "mail_username", "env@example.net")
    monkeypatch.setattr(cfg, "mail_password", "envpassword")
    async with sessionmaker()() as session:
        session.add(MailboxConfig(username="stored@example.net",
                                  password=crypto.encrypt("storedpass")))
        await session.commit()
        resolved = await mailbox_service.resolve(session)
    assert resolved.username == "stored@example.net"


async def test_a_disabled_row_falls_back_rather_than_stopping_mail(
        app, household, monkeypatch):
    monkeypatch.setattr(cfg, "mail_username", "env@example.net")
    monkeypatch.setattr(cfg, "mail_password", "envpassword")
    async with sessionmaker()() as session:
        session.add(MailboxConfig(username="stored@example.net",
                                  password=crypto.encrypt("storedpass"),
                                  enabled=False))
        await session.commit()
        resolved = await mailbox_service.resolve(session)
    assert resolved.username == "env@example.net"


async def test_an_undecryptable_password_says_which_failure_it_is(
        app, household, no_env, monkeypatch):
    """
    "Set the env var" and "re-enter the password" are different jobs, so a
    rotated key without the old one must not read as a missing mailbox.
    """
    async with sessionmaker()() as session:
        session.add(MailboxConfig(username="stored@example.net",
                                  password=crypto.encrypt("storedpass")))
        await session.commit()
    monkeypatch.setattr(cfg, "secret_key", Fernet.generate_key().decode())
    async with sessionmaker()() as session:
        with pytest.raises(mailbox_service.MailboxError, match="Re-enter"):
            await mailbox_service.resolve(session)
