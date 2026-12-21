"""
`/api/v1/llm_settings` — the Settings screen, and the binding rules behind it.

No test here reaches a model host: the local provider's `list_models` is
patched, which is also how the suite stays honest about the case that matters
most in practice — a host that is configured but down.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from skylight_local.config import settings as cfg
from skylight_local.llm import base
from skylight_local.llm.base import Credential, LLMError, LLMModel, LLMTask
from skylight_local.llm.ollama import OllamaProvider
from skylight_local.models import LLMBinding
from skylight_local.services import llm as llm_service
from skylight_local.webauth import (CAP_MANAGE_HOUSEHOLD, MEMBER_CAPABILITIES,
                                    WebError, WebPrincipal, requires)

SEEING = LLMModel(id="gemma4:12b", label="gemma4:12b", vision=True, tools=True)
BLIND = LLMModel(id="gemma2:9b", label="gemma2:9b", vision=False)


@pytest.fixture(autouse=True)
def local_host(monkeypatch):
    """A configured local provider serving one vision and one text model."""
    monkeypatch.setattr(cfg, "ollama_url", "http://ollama.test:11434")

    async def fake_list(self, *, credential):
        return [SEEING, BLIND]

    monkeypatch.setattr(OllamaProvider, "list_models", fake_list)


# ---- the screen -------------------------------------------------------------

async def test_settings_lists_every_provider_and_every_task(client, web):
    r = await client.get("/api/v1/llm_settings", headers=web)
    assert r.status_code == 200
    body = r.json()
    assert {p["provider"] for p in body["providers"]} == {
        "local", "opencode", "anthropic", "openai"}
    assert {t["task"] for t in body["tasks"]} == {
        "magic_import", "shopping_match", "recipe_import",
        "signal_intent"}


async def test_unusable_providers_are_offered_with_a_reason_not_hidden(
        client, web, monkeypatch):
    """
    A greyed-out Claude with the reason beside it is a better answer than
    Claude silently not existing — and the reason names the env var to set,
    because that string is the whole answer to "why is this greyed out".
    """
    monkeypatch.setattr(cfg, "secret_key", "")
    body = (await client.get("/api/v1/llm_settings", headers=web)).json()
    claude = next(p for p in body["providers"] if p["provider"] == "anthropic")
    assert claude["available"] is False
    assert "SKYLIGHT_SECRET_KEY" in claude["unavailable_reason"]
    assert claude["models"] == []


async def test_a_hosted_provider_that_is_linkable_is_offered_without_models(
        client, web):
    """
    Usable, but nothing is linked yet — so Settings shows the key field rather
    than a dropdown, and no doomed round trip is made to fetch a catalogue the
    provider would refuse to give us.
    """
    body = (await client.get("/api/v1/llm_settings", headers=web)).json()
    claude = next(p for p in body["providers"] if p["provider"] == "anthropic")
    assert claude["available"] is True
    assert claude["requires_credential"] is True
    assert claude["linked"] is False and claude["models"] == []
    assert claude["error"] is None


async def test_the_local_provider_reports_its_models_and_their_capabilities(client, web):
    body = (await client.get("/api/v1/llm_settings", headers=web)).json()
    local = next(p for p in body["providers"] if p["provider"] == "local")
    assert local["available"] is True
    assert local["requires_credential"] is False
    assert {m["id"]: m["vision"] for m in local["models"]} == {
        "gemma4:12b": True, "gemma2:9b": False}


async def test_tasks_declare_whether_they_need_vision(client, web):
    """
    The client filters its dropdown on this, so the rule lives in one place
    rather than being reimplemented in the SPA.
    """
    body = (await client.get("/api/v1/llm_settings", headers=web)).json()
    needs = {t["task"]: t["needs_vision"] for t in body["tasks"]}
    assert needs == {"magic_import": True, "shopping_match": False,
                     "recipe_import": False, "signal_intent": False}


async def test_a_host_that_is_down_does_not_take_settings_with_it(client, web,
                                                                 monkeypatch):
    """
    The whole screen must still render: the other providers are unaffected, and
    a user needs to reach Settings *especially* when their host is broken.
    """
    async def boom(self, *, credential):
        raise LLMError("Connection refused")

    monkeypatch.setattr(OllamaProvider, "list_models", boom)
    r = await client.get("/api/v1/llm_settings", headers=web)
    assert r.status_code == 200
    local = next(p for p in r.json()["providers"] if p["provider"] == "local")
    assert local["available"] is False
    assert "Connection refused" in local["error"]


async def test_settings_requires_auth(client):
    assert (await client.get("/api/v1/llm_settings")).status_code == 401


# ---- binding ----------------------------------------------------------------

async def test_binding_a_model_round_trips(client, web):
    r = await client.put("/api/v1/llm_settings/magic_import", headers=web,
                         json={"provider": "local", "model": "gemma4:12b"})
    assert r.status_code == 200
    assert r.json()["model"] == "gemma4:12b"
    assert r.json()["enabled"] is True

    body = (await client.get("/api/v1/llm_settings", headers=web)).json()
    task = next(t for t in body["tasks"] if t["task"] == "magic_import")
    assert (task["provider"], task["model"]) == ("local", "gemma4:12b")


async def test_a_blind_model_is_refused_for_magic_import(client, web):
    """
    The UI should never offer this, but a binding can outlive the model that
    satisfied it, so the rule is enforced server-side too.
    """
    r = await client.put("/api/v1/llm_settings/magic_import", headers=web,
                         json={"provider": "local", "model": "gemma2:9b"})
    assert r.status_code == 422
    assert "cannot read images" in r.json()["error"]["message"]


async def test_a_blind_model_is_fine_for_a_task_that_does_not_look(client, web):
    r = await client.put("/api/v1/llm_settings/shopping_match", headers=web,
                         json={"provider": "local", "model": "gemma2:9b"})
    assert r.status_code == 200


async def test_binding_an_unusable_provider_is_refused_with_its_reason(
        client, web, monkeypatch):
    """The UI greys it out; the server refuses it anyway, with the same words."""
    monkeypatch.setattr(cfg, "secret_key", "")
    r = await client.put("/api/v1/llm_settings/shopping_match", headers=web,
                         json={"provider": "anthropic", "model": "claude-opus-5"})
    assert r.status_code == 422
    assert "SKYLIGHT_SECRET_KEY" in r.json()["error"]["message"]


async def test_binding_an_unknown_provider_is_refused(client, web):
    r = await client.put("/api/v1/llm_settings/shopping_match", headers=web,
                         json={"provider": "hal9000", "model": "x"})
    assert r.status_code == 422


async def test_an_unknown_task_is_a_404_that_names_the_real_ones(client, web):
    r = await client.put("/api/v1/llm_settings/telepathy", headers=web,
                         json={"provider": "local", "model": "gemma4:12b"})
    assert r.status_code == 404
    assert "magic_import" in r.json()["error"]["message"]


async def test_rebinding_updates_rather_than_duplicating(client, web, app):
    for model in ("gemma2:9b", "gemma4:12b"):
        r = await client.put("/api/v1/llm_settings/shopping_match", headers=web,
                             json={"provider": "local", "model": model})
        assert r.status_code == 200

    from skylight_local.db import sessionmaker
    async with sessionmaker()() as session:
        rows = (await session.execute(
            select(LLMBinding).where(LLMBinding.task == "shopping_match")
        )).scalars().all()
    assert len(rows) == 1 and rows[0].model == "gemma4:12b"


async def test_unbinding_turns_the_feature_off(client, web):
    await client.put("/api/v1/llm_settings/recipe_import", headers=web,
                     json={"provider": "local", "model": "gemma2:9b"})
    r = await client.delete("/api/v1/llm_settings/recipe_import", headers=web)
    assert r.status_code == 200
    assert r.json()["enabled"] is False and r.json()["model"] is None


async def test_unbinding_something_never_bound_is_not_an_error(client, web):
    """Idempotent: the UI should not have to know whether a row exists."""
    r = await client.delete("/api/v1/llm_settings/recipe_import", headers=web)
    assert r.status_code == 200


async def test_binding_requires_auth(client):
    r = await client.put("/api/v1/llm_settings/magic_import",
                         json={"provider": "local", "model": "gemma4:12b"})
    assert r.status_code == 401


async def test_binding_is_parent_only():
    """
    Which model the household's photos are sent to is a household-level
    decision, not a personal one.
    """
    dependency = requires(CAP_MANAGE_HOUSEHOLD)
    member = WebPrincipal(household_id=1, subject="kid",
                          capabilities=MEMBER_CAPABILITIES)
    with pytest.raises(WebError) as caught:
        await dependency(principal=member)
    assert caught.value.status_code == 403


# ---- the service ------------------------------------------------------------

async def _session():
    from skylight_local.db import sessionmaker
    return sessionmaker()()


async def test_bindings_are_scoped_to_their_household(app, household):
    async with await _session() as session:
        await llm_service.set_binding(session, household_id=household.id,
                                      task=LLMTask.SHOPPING_MATCH,
                                      provider="local", model="gemma2:9b")
        await llm_service.set_binding(session, household_id=household.id + 999,
                                      task=LLMTask.SHOPPING_MATCH,
                                      provider="local", model="gemma4:12b")
        await session.commit()

        mine = await llm_service.list_bindings(session, household_id=household.id)
        assert mine["shopping_match"].model == "gemma2:9b"


async def test_no_binding_resolves_to_none_rather_than_raising(app, household):
    """
    A household that has not chosen a model has turned the feature off, which
    every caller must be able to degrade around.
    """
    async with await _session() as session:
        assert await llm_service.resolve(
            session, household_id=household.id, task=LLMTask.RECIPE_IMPORT) is None


async def test_a_disabled_binding_resolves_to_none(app, household):
    async with await _session() as session:
        row = await llm_service.set_binding(
            session, household_id=household.id, task=LLMTask.SHOPPING_MATCH,
            provider="local", model="gemma2:9b")
        row.enabled = False
        await session.commit()
        assert await llm_service.resolve(
            session, household_id=household.id,
            task=LLMTask.SHOPPING_MATCH) is None


async def test_a_binding_to_a_now_unconfigured_provider_resolves_to_none(
        app, household, monkeypatch):
    """
    Someone unsets `SKYLIGHT_OLLAMA_URL`. The stored binding is still there and
    still valid; it just cannot run, and that is a degrade, not a crash.
    """
    async with await _session() as session:
        await llm_service.set_binding(
            session, household_id=household.id, task=LLMTask.SHOPPING_MATCH,
            provider="local", model="gemma2:9b")
        await session.commit()
        monkeypatch.setattr(cfg, "ollama_url", "")
        assert await llm_service.resolve(
            session, household_id=household.id,
            task=LLMTask.SHOPPING_MATCH) is None


async def test_running_an_unbound_task_says_what_to_turn_on(app, household):
    async with await _session() as session:
        with pytest.raises(llm_service.NotBound, match="Settings"):
            await llm_service.run(session, household_id=household.id,
                                  task=LLMTask.MAGIC_IMPORT, prompt="go")


async def test_run_reaches_the_bound_provider(app, household, monkeypatch):
    seen = {}

    async def fake_complete(self, *, credential, model, prompt, **kwargs):
        seen.update(model=model, prompt=prompt)
        return base.Completion(text='{"ok": true}', model=model, provider="local")

    monkeypatch.setattr(OllamaProvider, "complete", fake_complete)
    async with await _session() as session:
        await llm_service.set_binding(
            session, household_id=household.id, task=LLMTask.SHOPPING_MATCH,
            provider="local", model="gemma2:9b")
        await session.commit()
        got = await llm_service.run(session, household_id=household.id,
                                    task=LLMTask.SHOPPING_MATCH, prompt="pick one")
    assert seen == {"model": "gemma2:9b", "prompt": "pick one"}
    assert got.text == '{"ok": true}'


async def test_credential_works_with_no_account_row(app, household):
    """
    What makes the local provider usable out of the box: `SKYLIGHT_OLLAMA_URL`
    set, nothing in the database, and it still resolves.
    """
    credential = llm_service.credential_for(None, "local")
    assert credential.api_key is None and credential.base_url is None
