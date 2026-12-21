"""
The model-provider layer: the registry, the local connector's wire handling,
and the three behaviours that produce a plausible wrong answer rather than an
error.

Every Ollama test drives the provider by patching `_get`/`_post`, so the suite
never reaches a model host. That is not only about speed — the responses below
are *recorded* shapes from a real host (Ollama 0.32.9, RTX 3060), and pinning
them is the point: if the fallback in `llm/ollama.py` is ever removed as
redundant, these fail.
"""
from __future__ import annotations

import json

import pytest

from skylight_local.llm import base
from skylight_local.llm.base import Credential, LLMModel, LLMTask, NeedsLink
from skylight_local.llm.ollama import (ModelUnavailable, OllamaProvider,
                                       first_json, strict_schema)


# ---- the registry -----------------------------------------------------------

def test_registry_holds_every_provider():
    """
    Settings renders from the registry, so a provider absent from it cannot be
    offered at all — and the multi-provider code path would stop being
    exercised the moment the registry held one entry.
    """
    assert set(base.REGISTRY) == {"local", "opencode", "anthropic", "openai"}


def test_nothing_is_marked_planned_any_more():
    """
    All four are built (#128/#129/#130). The flag stays because the UI renders
    on it and the next unbuilt provider will want it — see `LLMProvider`.
    """
    assert all(p.planned is False for p in base.REGISTRY.values())


def test_get_is_forgiving_about_case_and_space_but_not_typos():
    assert base.get("  LOCAL ") is base.get("local")
    assert base.get("locel") is None
    assert base.get(None) is None


async def test_a_hosted_provider_refuses_loudly_rather_than_returning_nothing():
    """
    An empty completion would show up as an empty draft queue, which looks like
    a model that found no events — so an unlinked provider raises instead.
    """
    for name in ("anthropic", "openai", "opencode"):
        with pytest.raises(NeedsLink):
            await base.get(name).complete(
                credential=Credential(), model="whatever", prompt="hi")


# ---- capability filtering ---------------------------------------------------

def test_only_magic_import_requires_vision():
    assert LLMTask.MAGIC_IMPORT.needs_vision is True
    assert LLMTask.SHOPPING_MATCH.needs_vision is False
    assert LLMTask.RECIPE_IMPORT.needs_vision is False


def test_a_text_model_does_not_satisfy_a_vision_task():
    text = LLMModel(id="t", label="t", vision=False)
    seeing = LLMModel(id="v", label="v", vision=True)
    assert text.satisfies(LLMTask.SHOPPING_MATCH)
    assert not text.satisfies(LLMTask.MAGIC_IMPORT)
    assert seeing.satisfies(LLMTask.MAGIC_IMPORT)


def test_task_keys_are_stable():
    """
    These strings are stored in `llm_bindings.task`. Renaming one silently
    orphans every household's setting for that feature, so the values are
    pinned here rather than only implied by the enum.
    """
    assert {t.value for t in LLMTask} == {
        "magic_import", "shopping_match", "recipe_import",
        "signal_intent"}
    assert base.task_from("MAGIC_IMPORT ") is LLMTask.MAGIC_IMPORT
    assert base.task_from("nonsense") is None


# ---- gotcha 1: optional properties are silently dropped ---------------------

def test_strict_schema_requires_every_declared_property():
    """
    The one that cost a benchmark its entire `location` column.

    Ollama's constrained decoding does not make the model *choose* null for an
    optional property — the key never appears. Both models under test looked
    like they were ignoring locations; they were being prevented from emitting
    them.
    """
    got = strict_schema({
        "type": "object",
        "properties": {"summary": {"type": "string"},
                       "location": {"type": ["string", "null"]}},
        "required": ["summary"],
    })
    assert got["required"] == ["location", "summary"]


def test_strict_schema_recurses_into_arrays_and_nested_objects():
    got = strict_schema({
        "type": "object",
        "properties": {
            "events": {
                "type": "array",
                "items": {"type": "object",
                          "properties": {"a": {"type": "string"},
                                         "b": {"type": "string"}}},
            },
        },
    })
    assert got["properties"]["events"]["items"]["required"] == ["a", "b"]
    assert got["required"] == ["events"]


def test_strict_schema_leaves_non_objects_alone():
    assert strict_schema({"type": "string"}) == {"type": "string"}
    assert strict_schema("nope") == "nope"
    assert strict_schema({"type": "object", "properties": {}}) == {
        "type": "object", "properties": {}}


# ---- gotcha 2: output after the closing brace -------------------------------

def test_first_json_ignores_trailing_output():
    """`muse-glimmer:30b` reliably appends a few bytes after the JSON."""
    assert first_json('{"events": []}\n\nDone!') == {"events": []}
    assert first_json('  {"a": 1}') == {"a": 1}


def test_first_json_still_raises_on_genuine_rubbish():
    with pytest.raises(ValueError):
        first_json("not json at all")


# ---- gotcha 3: reasoning models answer in the wrong field -------------------

def _provider(monkeypatch, response: dict) -> OllamaProvider:
    provider = OllamaProvider()

    async def fake_post(url, body, *, timeout):
        fake_post.body = body
        return response

    async def fake_get(url, *, timeout):
        return response

    monkeypatch.setattr(provider, "_post", fake_post)
    monkeypatch.setattr(provider, "_get", fake_get)
    provider.last = fake_post
    return provider


async def test_payload_is_recovered_from_the_thinking_field(monkeypatch):
    """
    `qwen3-vl:8b` returns `response: ""` with the answer in `thinking`, and does
    it even though the request sets `think: false`. Read naively that is an
    empty string, which is indistinguishable from a model that failed.
    """
    provider = _provider(monkeypatch, {
        "response": "",
        "thinking": '{"events": []}',
        "eval_count": 33, "prompt_eval_count": 1352,
    })
    got = await provider.complete(
        credential=Credential(base_url="http://host:11434"),
        model="qwen3-vl:8b", prompt="go", schema={"type": "object"})
    assert json.loads(got.text) == {"events": []}
    assert got.from_reasoning is True


async def test_ordinary_response_is_not_flagged_as_reasoning(monkeypatch):
    provider = _provider(monkeypatch, {
        "response": '{"events": []}', "thinking": "", "eval_count": 10})
    got = await provider.complete(
        credential=Credential(base_url="http://h"), model="gemma4:12b",
        prompt="go", schema={"type": "object"})
    assert got.from_reasoning is False


async def test_completely_empty_answer_is_an_error_not_an_empty_string(monkeypatch):
    provider = _provider(monkeypatch, {"response": "", "thinking": ""})
    with pytest.raises(base.LLMError):
        await provider.complete(credential=Credential(base_url="http://h"),
                                model="m", prompt="go")


async def test_schema_is_hardened_before_it_is_sent(monkeypatch):
    """The provider is the only place that knows Ollama needs this."""
    provider = _provider(monkeypatch, {"response": '{"a": 1}'})
    await provider.complete(
        credential=Credential(base_url="http://h"), model="m", prompt="go",
        schema={"type": "object",
                "properties": {"a": {"type": "string"},
                               "b": {"type": ["string", "null"]}}})
    assert provider.last.body["format"]["required"] == ["a", "b"]


async def test_trailing_junk_is_normalised_away_for_the_caller(monkeypatch):
    """
    Callers get clean JSON regardless of provider quirks — a caller that had to
    know about trailing bytes would be coupled to Ollama.
    """
    provider = _provider(monkeypatch, {"response": '{"ok": true}\n\nsure thing'})
    got = await provider.complete(credential=Credential(base_url="http://h"),
                                  model="m", prompt="go",
                                  schema={"type": "object"})
    assert json.loads(got.text) == {"ok": True}


# ---- gotcha 4: silent truncation --------------------------------------------

async def test_a_truncated_answer_says_so_instead_of_failing_to_parse(monkeypatch):
    """
    Observed with `qwen3-vl:8b` on a union schema: 6,967 valid characters, then
    the answer ends inside a string. Reported as a parse error it reads as a
    model that cannot produce JSON, and whoever debugs it goes after the wrong
    problem — the remedy is a bigger window, which is not guessable from
    "Unterminated string".
    """
    provider = _provider(monkeypatch, {
        "response": '{"items": [{"summary": "Pic',
        "done_reason": "length", "eval_count": 2048})
    with pytest.raises(base.Truncated, match="ran out of room") as caught:
        await provider.complete(credential=Credential(base_url="http://h"),
                                model="qwen3-vl:8b", prompt="go",
                                schema={"type": "object"})
    # A bigger window is not always the remedy: the same model on the same
    # flyer truncated again at 32k after 31,371 tokens of reasoning. Saying
    # only "raise num_ctx" would send somebody round that loop twice.
    assert "different model" in str(caught.value)


async def test_the_context_window_is_set_explicitly(monkeypatch):
    """Left to Ollama's default, a photo plus an extraction overflows it."""
    from skylight_local.config import settings as cfg
    provider = _provider(monkeypatch, {"response": '{"a": 1}'})
    await provider.complete(credential=Credential(base_url="http://h"),
                            model="m", prompt="go")
    assert provider.last.body["options"]["num_ctx"] == cfg.llm_num_ctx


# ---- listing models ---------------------------------------------------------

async def test_list_models_reads_capabilities_rather_than_guessing(monkeypatch):
    """
    Capability comes from the host, never from the name. `muse-glimmer` does not
    read as a vision model and is one; `gemma2` reads like its vision-capable
    siblings and is not.
    """
    provider = _provider(monkeypatch, {"models": [
        {"model": "gemma4:12b", "capabilities": ["vision", "tools"], "size": 7600},
        {"model": "muse-glimmer:30b", "capabilities": ["vision", "tools"]},
        {"model": "gemma2:9b", "capabilities": ["completion"]},
    ]})
    got = {m.id: m for m in await provider.list_models(
        credential=Credential(base_url="http://h"))}
    assert got["gemma4:12b"].vision and got["gemma4:12b"].tools
    assert got["muse-glimmer:30b"].vision
    assert not got["gemma2:9b"].vision


async def test_a_model_without_capabilities_is_reported_as_text_only(monkeypatch):
    """
    A wrong True sends images to a model that cannot take them and fails the
    request; a wrong False only hides it from one dropdown. Fail toward the
    recoverable one.
    """
    provider = _provider(monkeypatch, {"models": [{"model": "mystery:7b"}]})
    got = await provider.list_models(credential=Credential(base_url="http://h"))
    assert got[0].vision is False


async def test_models_without_a_name_are_skipped(monkeypatch):
    provider = _provider(monkeypatch, {"models": [{"size": 1}, {"model": "a:1"}]})
    got = await provider.list_models(credential=Credential(base_url="http://h"))
    assert [m.id for m in got] == ["a:1"]


# ---- credential resolution --------------------------------------------------

def test_household_base_url_beats_the_deployment_default(monkeypatch):
    from skylight_local.config import settings as cfg
    monkeypatch.setattr(cfg, "ollama_url", "http://default:11434")
    provider = OllamaProvider()
    assert provider.base_url(Credential()) == "http://default:11434"
    assert provider.base_url(
        Credential(base_url="http://mine:11434/")) == "http://mine:11434"


def test_local_provider_is_unavailable_with_a_reason_when_unconfigured(monkeypatch):
    from skylight_local.config import settings as cfg
    monkeypatch.setattr(cfg, "ollama_url", "")
    reason = OllamaProvider().configured()
    assert reason and "SKYLIGHT_OLLAMA_URL" in reason


def test_local_provider_needs_no_credential():
    """The asymmetry the schema had to accommodate: a provider with no secret."""
    assert base.get("local").requires_credential is False
    assert base.get("anthropic").requires_credential is True


# ---- error translation ------------------------------------------------------

async def test_a_missing_model_is_distinguishable_from_a_bad_credential(monkeypatch):
    """
    "Pull the model" and "re-link the provider" are different jobs, so they are
    different exceptions — a household whose model was deleted off the host must
    not be told their credentials are bad.
    """
    import httpx

    provider = OllamaProvider()

    async def fake_post(url, body, *, timeout):
        return OllamaProvider._unwrap(httpx.Response(
            404, json={"error": 'model "ghost:1b" not found, try pulling it'}))

    monkeypatch.setattr(provider, "_post", fake_post)
    with pytest.raises(ModelUnavailable, match="ghost:1b"):
        await provider.complete(credential=Credential(base_url="http://h"),
                                model="ghost:1b", prompt="go")


# ---- gotcha 4: a cold model loads slower than any answer is worth waiting for -

async def test_warm_loads_the_model_without_asking_it_anything(monkeypatch):
    """
    An empty prompt is Ollama's own idiom for "load this and stop". It matters
    that no question is asked: a throwaway question costs tokens and has to be
    parsed, and its answer would be discarded anyway.
    """
    provider = _provider(monkeypatch, {"done": True})
    await provider.warm(credential=Credential(base_url="http://h"),
                        model="gemma3:4b")

    body = provider.last.body
    assert body["model"] == "gemma3:4b"
    assert body["prompt"] == ""
    assert "format" not in body            # nothing to constrain; nothing said
    assert body["keep_alive"]


async def test_warming_an_unconfigured_host_is_an_error_not_a_silent_pass(
        monkeypatch):
    """
    Callers treat a failed warm as harmless, so this must still *raise* rather
    than return — a provider that quietly does nothing would make a missing host
    look like a warm one, and the real call afterwards would be the first to say
    so.
    """
    provider = _provider(monkeypatch, {})
    monkeypatch.setattr("skylight_local.llm.ollama.settings.ollama_url", "")
    with pytest.raises(base.LLMError):
        await provider.warm(credential=Credential(), model="m")


async def test_a_completion_asks_the_host_to_keep_the_model(monkeypatch):
    """
    Ollama unloads after 5 minutes by default, which is shorter than the gap
    between two uses of any feature here — so without this every run pays a
    cold load and the warm above buys only the run it happened in.
    """
    from skylight_local.config import settings as cfg

    provider = _provider(monkeypatch, {"response": '{"a": 1}'})
    await provider.complete(credential=Credential(base_url="http://h"),
                            model="m", prompt="go")
    assert provider.last.body["keep_alive"] == cfg.llm_keep_alive


def test_why_names_an_exception_that_has_nothing_to_say():
    """
    `str(httpx.ReadTimeout())` is `''`, which turned a log line into
    "model declined for 'ground beef': " — the message that hid a timeout on
    2026-08-12. The type name is the minimum that identifies the failure.
    """
    import httpx

    from skylight_local.services.llm import why

    assert why(httpx.ReadTimeout("")) == "ReadTimeout"
    assert why(ValueError("no upc")) == "ValueError: no upc"


async def test_warm_never_raises_however_badly_the_host_behaves(monkeypatch):
    """
    Callers depend on this: `services/kroger.py` warms without a `try`, because
    a failure to *speed up* a hand-off must never be the thing that fails it.
    Keeping the contract in one place is what makes that call site safe.
    """
    from skylight_local.services import llm as llm_svc

    class Unreachable:
        async def warm(self, *, credential, model, timeout=120.0):
            raise RuntimeError("host is down")

    async def fake_resolve(session, *, household_id, task):
        return llm_svc.Bound(task=task, provider_name="local", model="m",
                             provider=Unreachable(), credential=Credential())

    monkeypatch.setattr(llm_svc, "resolve", fake_resolve)
    assert await llm_svc.warm(None, household_id=1,
                              task=LLMTask.SHOPPING_MATCH) is False


async def test_warm_is_a_no_op_for_a_provider_that_has_no_cold_start(monkeypatch):
    """A hosted provider implements nothing; that is not a failure to report."""
    from skylight_local.services import llm as llm_svc

    async def fake_resolve(session, *, household_id, task):
        return llm_svc.Bound(task=task, provider_name="hosted", model="m",
                             provider=object(), credential=Credential())

    monkeypatch.setattr(llm_svc, "resolve", fake_resolve)
    assert await llm_svc.warm(None, household_id=1,
                              task=LLMTask.SHOPPING_MATCH) is False
