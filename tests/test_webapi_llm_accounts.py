"""
`/api/v1/llm_accounts` — storing a key that spends money (#127).

Every test here drives a **fake provider** registered into `llm.base.REGISTRY`
for the duration, rather than one of the real connectors. That is deliberate:
this file is about the credential workflow, and the workflow has to hold for a
provider written later by somebody who has not read it. Using #128's connector
here would tie the framework's tests to one implementation of it and quietly
stop testing the contract.

Nothing reaches a network. `list_models` is the validation step, so it is also
the seam every failure mode is injected at.
"""
from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from skylight_local import crypto
from skylight_local.config import settings as cfg
from skylight_local.llm import base
from skylight_local.llm.base import (Credential, LLMError, LLMModel, LLMTask,
                                     NeedsLink)
from skylight_local.models import LLMAccount, LLMBinding
from skylight_local.services import llm as llm_service
from skylight_local.webauth import (CAP_MANAGE_HOUSEHOLD, MEMBER_CAPABILITIES,
                                    WebError, WebPrincipal, requires)

KEY = "sk-test-0123456789"


class FakeProvider:
    """
    A hosted provider, as far as #127 is concerned: needs a key, and proves one
    works by listing models.
    """

    name = "demo"
    label = "Demo"
    requires_credential = True
    planned = False

    def __init__(self):
        self.calls: list[Credential] = []
        #: Set to an exception to make validation fail that way.
        self.refuse: BaseException | None = None
        #: Set to a string to make the provider report itself unusable.
        self.problem: str | None = None

    def configured(self):
        return self.problem

    async def list_models(self, *, credential: Credential) -> list[LLMModel]:
        self.calls.append(credential)
        if self.refuse is not None:
            raise self.refuse
        return [LLMModel(id="demo-1", label="Demo 1", vision=True)]

    async def complete(self, *, credential, model, prompt, **kwargs):
        raise AssertionError("no test here should generate anything")


@pytest.fixture
def demo(monkeypatch):
    """A credentialled provider in the registry, removed again afterwards."""
    provider = FakeProvider()
    monkeypatch.setitem(base.REGISTRY, "demo", provider)
    return provider


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    """Credentials can be stored. `test_a_key_is_refused_...` takes it away."""
    monkeypatch.setattr(cfg, "secret_key", Fernet.generate_key().decode())


async def _session():
    from skylight_local.db import sessionmaker
    return sessionmaker()()


async def _account(provider: str = "demo") -> LLMAccount | None:
    from sqlalchemy import select
    async with await _session() as session:
        return (await session.execute(
            select(LLMAccount).where(LLMAccount.provider == provider)
        )).scalar_one_or_none()


# ---- linking ----------------------------------------------------------------

async def test_linking_stores_the_key_encrypted_and_never_returns_it(
        client, web, demo):
    r = await client.post("/api/v1/llm_accounts", headers=web,
                          json={"provider": "demo", "api_key": KEY})
    assert r.status_code == 201
    body = r.json()
    assert body["provider"] == "demo" and body["status"] == "ok"
    # Not raw, not redacted, not a prefix — the key appears nowhere in the
    # response, so no screenshot or log line of it can leak one.
    assert KEY not in r.text

    row = await _account()
    assert row.api_key and row.api_key != KEY
    assert crypto.decrypt(row.api_key) == KEY


async def test_the_key_is_checked_against_the_provider_before_it_is_stored(
        client, web, demo):
    """
    The point of #127's validation step: a typo fails while somebody is still
    looking at the box they typed it into.
    """
    await client.post("/api/v1/llm_accounts", headers=web,
                      json={"provider": "demo", "api_key": KEY})
    assert [c.api_key for c in demo.calls] == [KEY]


async def test_a_rejected_key_is_a_422_and_nothing_is_stored(client, web, demo):
    demo.refuse = NeedsLink("invalid x-api-key")
    r = await client.post("/api/v1/llm_accounts", headers=web,
                          json={"provider": "demo", "api_key": "sk-typo"})
    assert r.status_code == 422
    assert "invalid x-api-key" in r.json()["error"]["message"]
    assert await _account() is None


async def test_a_provider_we_could_not_reach_does_not_read_as_a_bad_key(
        client, web, demo):
    """
    Different fixes. Telling somebody their key is bad when the gateway is down
    sends them off to reissue a key that was fine.
    """
    demo.refuse = LLMError("Connection refused")
    r = await client.post("/api/v1/llm_accounts", headers=web,
                          json={"provider": "demo", "api_key": KEY})
    assert r.status_code == 422
    message = r.json()["error"]["message"]
    assert "Could not check that key" in message and "Connection refused" in message
    assert await _account() is None


async def test_a_key_is_refused_when_there_is_nowhere_safe_to_put_it(
        client, web, demo, monkeypatch):
    """
    No `SKYLIGHT_SECRET_KEY` means no encryption at rest, and this database is
    backed up regularly. The 422 carries the fix, and the
    key is never sent upstream — a key we cannot keep is one the user would
    have to go and revoke.
    """
    monkeypatch.setattr(cfg, "secret_key", "")
    r = await client.post("/api/v1/llm_accounts", headers=web,
                          json={"provider": "demo", "api_key": KEY})
    assert r.status_code == 422
    assert "SKYLIGHT_SECRET_KEY" in r.json()["error"]["message"]
    assert demo.calls == []
    assert await _account() is None


async def test_a_provider_that_needs_a_key_will_not_take_an_empty_one(
        client, web, demo):
    r = await client.post("/api/v1/llm_accounts", headers=web,
                          json={"provider": "demo", "api_key": "   "})
    assert r.status_code == 422
    assert "needs an API key" in r.json()["error"]["message"]
    assert demo.calls == []


async def test_a_provider_that_reports_itself_unusable_is_refused_with_why(
        client, web, demo):
    """
    Whatever `configured()` says — not built yet, no encryption key, a missing
    deployment setting — is the reason the user gets, and nothing is sent
    upstream on the strength of a key we already know we cannot use.
    """
    demo.problem = "Not built yet — see #999."
    r = await client.post("/api/v1/llm_accounts", headers=web,
                          json={"provider": "demo", "api_key": KEY})
    assert r.status_code == 422
    assert "#999" in r.json()["error"]["message"]
    assert demo.calls == []


async def test_an_unknown_provider_is_refused(client, web):
    r = await client.post("/api/v1/llm_accounts", headers=web,
                          json={"provider": "hal9000", "api_key": KEY})
    assert r.status_code == 422


async def test_relinking_replaces_the_key_and_clears_needs_link(
        client, web, demo):
    """The recovery path from a revoked key is the same call that created it."""
    await client.post("/api/v1/llm_accounts", headers=web,
                      json={"provider": "demo", "api_key": KEY})
    async with await _session() as session:
        row = await llm_service.get_account(session, household_id=1,
                                            provider="demo")
        row.status, row.last_error = llm_service.STATUS_NEEDS_LINK, "revoked"
        await session.commit()

    r = await client.post("/api/v1/llm_accounts", headers=web,
                          json={"provider": "demo", "api_key": "sk-new-key"})
    assert r.status_code == 201
    assert r.json()["status"] == "ok" and r.json()["last_error"] is None

    row = await _account()
    assert crypto.decrypt(row.api_key) == "sk-new-key"


async def test_linking_reports_the_account_id_the_settings_screen_needs(
        client, web, demo):
    created = (await client.post("/api/v1/llm_accounts", headers=web,
                                 json={"provider": "demo", "api_key": KEY})).json()
    body = (await client.get("/api/v1/llm_settings", headers=web)).json()
    entry = next(p for p in body["providers"] if p["provider"] == "demo")
    assert entry["linked"] is True
    assert entry["account_id"] == created["id"]
    assert KEY not in (await client.get("/api/v1/llm_settings", headers=web)).text


# ---- unlinking --------------------------------------------------------------

async def test_unlinking_unbinds_the_tasks_that_pointed_at_it(client, web, demo):
    """
    #127's rule: a binding that outlives its credential must *fall back*, not
    break. Left in place it would resolve, make the call, and fail with
    `NeedsLink` every time somebody used a feature they never touched.
    """
    created = (await client.post("/api/v1/llm_accounts", headers=web,
                                 json={"provider": "demo", "api_key": KEY})).json()
    await client.put("/api/v1/llm_settings/magic_import", headers=web,
                     json={"provider": "demo", "model": "demo-1"})

    r = await client.delete(f"/api/v1/llm_accounts/{created['id']}", headers=web)
    assert r.status_code == 200
    assert r.json() == {"deleted": True, "unbound_tasks": ["magic_import"]}

    body = (await client.get("/api/v1/llm_settings", headers=web)).json()
    task = next(t for t in body["tasks"] if t["task"] == "magic_import")
    assert task["enabled"] is False and task["model"] is None


async def test_a_feature_degrades_rather_than_raising_once_the_key_is_gone(
        client, web, demo, household):
    created = (await client.post("/api/v1/llm_accounts", headers=web,
                                 json={"provider": "demo", "api_key": KEY})).json()
    await client.put("/api/v1/llm_settings/magic_import", headers=web,
                     json={"provider": "demo", "model": "demo-1"})
    await client.delete(f"/api/v1/llm_accounts/{created['id']}", headers=web)

    async with await _session() as session:
        assert await llm_service.resolve(
            session, household_id=household.id,
            task=LLMTask.MAGIC_IMPORT) is None


async def test_a_hosted_binding_with_no_account_at_all_resolves_to_none(
        app, household, demo):
    """
    The same protection, one layer down: the account row can go without the
    delete endpoint being what removed it.
    """
    async with await _session() as session:
        session.add(LLMBinding(household_id=household.id, task="shopping_match",
                               provider="demo", model="demo-1"))
        await session.commit()
        assert await llm_service.resolve(
            session, household_id=household.id,
            task=LLMTask.SHOPPING_MATCH) is None


async def test_another_households_account_is_a_404_not_a_403(
        client, web, demo, household):
    """A 403 would confirm the id exists. Same rule as everywhere else here."""
    async with await _session() as session:
        session.add(LLMAccount(household_id=household.id + 999, provider="demo",
                               api_key=crypto.encrypt(KEY)))
        await session.commit()
    theirs = await _account()

    r = await client.delete(f"/api/v1/llm_accounts/{theirs.id}", headers=web)
    assert r.status_code == 404
    assert await _account() is not None


async def test_unlinking_something_that_never_existed_is_a_404(client, web):
    assert (await client.delete("/api/v1/llm_accounts/4242",
                                headers=web)).status_code == 404


# ---- who may do it ----------------------------------------------------------

async def test_linking_requires_auth(client):
    r = await client.post("/api/v1/llm_accounts",
                          json={"provider": "demo", "api_key": KEY})
    assert r.status_code == 401


async def test_unlinking_requires_auth(client):
    assert (await client.delete("/api/v1/llm_accounts/1")).status_code == 401


async def test_managing_keys_is_parent_only():
    """
    A standing grant to spend the household's money, and a key that outlives
    whoever pasted it.
    """
    dependency = requires(CAP_MANAGE_HOUSEHOLD)
    member = WebPrincipal(household_id=1, subject="kid",
                          capabilities=MEMBER_CAPABILITIES)
    with pytest.raises(WebError) as caught:
        await dependency(principal=member)
    assert caught.value.status_code == 403
