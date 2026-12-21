"""
The chat-completions connectors: OpenAI (#130) and OpenCode Zen (#128).

Nothing here reaches a network. Both providers are driven by patching `_get` and
`_post`, the same seam `tests/test_llm_providers.py` uses for Ollama, so the
bodies asserted below are the bodies that would go on the wire.

The cases that earn their place are the ones where the API answers *plausibly
wrong* rather than failing: a refusal is a 200 with no content, a truncated
answer is a 200 that will not parse, and the current OpenAI line rejects the
`temperature` we set on every call by default.
"""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from skylight_local.config import settings as cfg
from skylight_local.llm import base
from skylight_local.llm.base import (Credential, LLMError, ModelUnavailable,
                                     NeedsLink, RateLimited, Truncated,
                                     Unsupported)
from skylight_local.llm.openai import OpenAIProvider
from skylight_local.llm.opencode import OpenCodeZenProvider
from skylight_local.llm.openai_compat import (data_uri, media_type,
                                              strict_schema)

KEY = Credential(api_key="sk-test")
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 32


def answer(text: str = '{"ok": true}', *, finish: str = "stop",
           refusal: str | None = None) -> dict:
    """A chat-completions response, shaped the way the API shapes one."""
    message: dict = {"role": "assistant", "content": text}
    if refusal is not None:
        message = {"role": "assistant", "content": None, "refusal": refusal}
    return {
        "id": "chatcmpl-1", "model": "gpt-5.6-luna",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 3},
    }


@pytest.fixture(autouse=True)
def storable(monkeypatch):
    """`configured()` asks whether a key could be stored, so give it a way."""
    from cryptography.fernet import Fernet
    monkeypatch.setattr(cfg, "secret_key", Fernet.generate_key().decode())


@pytest.fixture
def sent(monkeypatch):
    """Records the last body posted, and replies with whatever is set on it."""
    box: dict = {"bodies": [], "reply": answer(), "raise": None}

    async def fake_post(self, url, body, *, credential, timeout):
        box["bodies"].append(body)
        box["url"] = url
        if box["raise"] is not None:
            problem, box["raise"] = box["raise"], box.get("then")
            raise problem
        return box["reply"]

    monkeypatch.setattr("skylight_local.llm.openai_compat."
                        "OpenAICompatProvider._post", fake_post)
    return box


# ---- the registry -----------------------------------------------------------

def test_both_connectors_are_registered_and_no_longer_planned():
    for name in ("openai", "opencode"):
        provider = base.get(name)
        assert provider.planned is False
        assert provider.requires_credential is True


def test_a_provider_is_greyed_out_when_no_key_could_be_stored(monkeypatch):
    """
    Encryption at rest is the deployment-level precondition for a hosted
    provider, the way a host URL is for the local one. The reason carries the
    command that fixes it, because `crypto` is asked rather than reworded.
    """
    monkeypatch.setattr(cfg, "secret_key", "")
    reason = OpenAIProvider().configured()
    assert reason and "SKYLIGHT_SECRET_KEY" in reason
    assert "Fernet.generate_key" in reason


def test_a_provider_is_usable_once_a_key_could_be_stored():
    assert OpenAIProvider().configured() is None
    assert OpenCodeZenProvider().configured() is None


# ---- schemas ----------------------------------------------------------------

def test_strict_schema_closes_every_object_and_requires_every_property():
    """
    `strict: true` rejects a schema that leaves either open, so both are the
    API's precondition rather than our preference.
    """
    tightened = strict_schema({
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "when": {"type": ["string", "null"]},
            "items": {"type": "array", "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}}}},
        },
        "required": ["title"],
    })
    assert tightened["required"] == ["items", "title", "when"]
    assert tightened["additionalProperties"] is False
    nested = tightened["properties"]["items"]["items"]
    assert nested["required"] == ["name"]
    assert nested["additionalProperties"] is False


def test_strict_schema_leaves_alone_what_is_not_an_object():
    assert strict_schema({"type": "string"}) == {"type": "string"}
    assert strict_schema("passthrough") == "passthrough"


# ---- images -----------------------------------------------------------------

def test_an_image_is_sniffed_rather_than_assumed():
    """
    The media type on the wire has to match the bytes, and the two sources we
    get images from differ: `services/pdf.py` renders PNG, a photo is JPEG.
    """
    assert media_type(PNG) == "image/png"
    assert media_type(JPEG) == "image/jpeg"
    assert media_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"


def test_an_unrecognised_image_is_refused_with_what_would_work():
    with pytest.raises(Unsupported, match="PNG, JPEG"):
        media_type(b"%PDF-1.7 not an image at all")


def test_a_data_uri_carries_the_bytes_and_the_type():
    uri = data_uri(PNG)
    assert uri.startswith("data:image/png;base64,")
    assert base64.b64decode(uri.split(",", 1)[1]) == PNG


# ---- the request ------------------------------------------------------------

async def test_a_prompt_becomes_one_user_message(sent):
    await OpenAIProvider().complete(credential=KEY, model="gpt-5.6-luna",
                                    prompt="what is on this flyer")
    body = sent["bodies"][-1]
    assert body["model"] == "gpt-5.6-luna"
    assert body["messages"] == [
        {"role": "user",
         "content": [{"type": "text", "text": "what is on this flyer"}]}]
    assert sent["url"].endswith("/v1/chat/completions")


async def test_images_ride_along_as_content_parts(sent):
    await OpenAIProvider().complete(credential=KEY, model="gpt-5.6-luna",
                                    prompt="read it", images=[PNG, JPEG])
    parts = sent["bodies"][-1]["messages"][0]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url", "image_url"]
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert parts[2]["image_url"]["url"].startswith("data:image/jpeg;base64,")


async def test_a_schema_becomes_a_strict_json_schema_response_format(sent):
    await OpenAIProvider().complete(
        credential=KEY, model="gpt-5.6-luna", prompt="extract",
        schema={"type": "object", "properties": {"title": {"type": "string"}}})
    fmt = sent["bodies"][-1]["response_format"]
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["strict"] is True
    assert fmt["json_schema"]["schema"]["additionalProperties"] is False


async def test_the_two_backends_disagree_about_the_token_limit_field(sent):
    """
    The current OpenAI line answers 400 for `max_tokens`; the backends behind
    Zen still take it. Getting this wrong is a total failure, not a degradation.
    """
    await OpenAIProvider().complete(credential=KEY, model="gpt-5.6-luna",
                                    prompt="hi", max_tokens=256)
    assert sent["bodies"][-1]["max_completion_tokens"] == 256

    await OpenCodeZenProvider().complete(credential=KEY, model="deepseek-v4-flash",
                                         prompt="hi", max_tokens=256)
    assert sent["bodies"][-1]["max_tokens"] == 256


async def test_zen_posts_to_its_own_gateway(sent):
    await OpenCodeZenProvider().complete(credential=KEY, model="glm-5.2",
                                         prompt="hi")
    assert sent["url"] == "https://opencode.ai/zen/v1/chat/completions"


async def test_a_household_base_url_overrides_the_default(sent):
    await OpenAIProvider().complete(
        credential=Credential(api_key="sk-test", base_url="http://gateway.test/v1/"),
        model="gpt-5.6-luna", prompt="hi")
    assert sent["url"] == "http://gateway.test/v1/chat/completions"


async def test_no_key_is_refused_before_a_request_is_made(sent):
    with pytest.raises(NeedsLink, match="Settings"):
        await OpenAIProvider().complete(credential=Credential(),
                                        model="gpt-5.6-luna", prompt="hi")
    assert sent["bodies"] == []


# ---- the parameter the model will not take ----------------------------------

async def test_a_model_that_rejects_temperature_is_retried_without_it(sent):
    """
    Reasoning models answer 400 for `temperature`, and `complete()` defaults it
    to 0 on every call — so without this, binding a current OpenAI model fails
    every single time, with a message about a parameter nobody set by hand.
    """
    sent["raise"] = Unsupported(
        "ChatGPT (OpenAI) rejected the request: Unsupported value: "
        "'temperature' does not support 0.0 with this model")
    await OpenAIProvider().complete(credential=KEY, model="gpt-5.6-luna",
                                    prompt="hi")
    first, second = sent["bodies"]
    assert "temperature" in first and "temperature" not in second


async def test_a_400_that_is_not_about_a_parameter_is_not_retried(sent):
    sent["raise"] = Unsupported("ChatGPT (OpenAI) rejected the request: "
                                "this model does not accept images")
    with pytest.raises(Unsupported, match="images"):
        await OpenAIProvider().complete(credential=KEY, model="gpt-5.6-luna",
                                        prompt="hi", images=[PNG])
    assert len(sent["bodies"]) == 1


# ---- the answer -------------------------------------------------------------

async def test_a_refusal_is_raised_rather_than_read_as_an_empty_answer(sent):
    """
    A refusal is a 200 with `content: null`. Read naively it is an empty string,
    which is indistinguishable from a model that found nothing on the flyer —
    and sends whoever investigates after the document instead of the prompt.
    """
    sent["reply"] = answer(refusal="I can't help with that.")
    with pytest.raises(LLMError, match="declined to answer"):
        await OpenAIProvider().complete(credential=KEY, model="gpt-5.6-luna",
                                        prompt="hi")


async def test_a_truncated_answer_says_so_rather_than_failing_to_parse(sent):
    sent["reply"] = answer('{"title": "half an ev', finish="length")
    with pytest.raises(Truncated, match="output limit"):
        await OpenAIProvider().complete(credential=KEY, model="gpt-5.6-luna",
                                        prompt="hi", schema={"type": "object"})


async def test_content_that_arrives_as_parts_is_still_read(sent):
    """
    The spec says string; gateways in front of other vendors sometimes pass the
    backend's content-part list straight through. Reading only the string case
    turns that into "the model returned nothing".
    """
    sent["reply"] = {
        "choices": [{"message": {"content": [{"type": "text", "text": "hello"}]},
                     "finish_reason": "stop"}],
        "usage": {},
    }
    got = await OpenCodeZenProvider().complete(credential=KEY, model="kimi-k3",
                                               prompt="hi")
    assert got.text == "hello"


async def test_an_empty_answer_is_an_error_not_an_empty_completion(sent):
    sent["reply"] = answer("")
    with pytest.raises(LLMError, match="empty answer"):
        await OpenAIProvider().complete(credential=KEY, model="gpt-5.6-luna",
                                        prompt="hi")


async def test_a_completion_carries_what_it_cost(sent):
    got = await OpenAIProvider().complete(credential=KEY, model="gpt-5.6-luna",
                                          prompt="hi")
    assert (got.input_tokens, got.output_tokens) == (11, 3)
    assert got.provider == "openai"
    assert got.text == '{"ok": true}'


async def test_json_is_normalised_when_a_schema_was_asked_for(sent):
    sent["reply"] = answer('  {"title":  "Sports day"}  ')
    got = await OpenAIProvider().complete(credential=KEY, model="gpt-5.6-luna",
                                          prompt="hi",
                                          schema={"type": "object"})
    assert json.loads(got.text) == {"title": "Sports day"}


# ---- failures ---------------------------------------------------------------

def _response(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, json=body,
                          request=httpx.Request("POST", "http://test"))


@pytest.mark.parametrize("status, expected", [
    (401, NeedsLink), (403, NeedsLink), (429, RateLimited),
    (404, ModelUnavailable), (400, Unsupported), (500, LLMError),
])
def test_statuses_map_to_the_error_that_says_what_to_do(status, expected):
    """
    The distinctions are load-bearing: `NeedsLink` stops retries and flips the
    account, `RateLimited` is retryable later, `ModelUnavailable` means pick
    another model rather than re-enter a working key.
    """
    with pytest.raises(expected):
        OpenAIProvider()._unwrap(
            _response(status, {"error": {"message": "nope"}}))


def test_the_providers_own_words_survive_into_the_error():
    with pytest.raises(NeedsLink, match="Incorrect API key provided"):
        OpenAIProvider()._unwrap(_response(
            401, {"error": {"message": "Incorrect API key provided: sk-***"}}))


async def test_an_unreachable_host_is_an_llm_error_not_an_httpx_one():
    """
    Anything else is a 500 out of the link endpoint, which is the wrong answer
    to a mistyped base URL. The type name is carried because
    `str(httpx.ConnectError(""))` is empty — the same trap `services.llm.why`
    exists for.
    """
    async def boom():
        raise httpx.ConnectError("")

    with pytest.raises(LLMError, match="could not be reached: ConnectError"):
        await OpenAIProvider()._send(boom())


# ---- the catalogue ----------------------------------------------------------

async def _models(provider, ids, monkeypatch):
    async def fake_get(self, url, *, credential, timeout):
        return {"object": "list",
                "data": [{"id": i, "object": "model"} for i in ids]}

    monkeypatch.setattr("skylight_local.llm.openai_compat."
                        "OpenAICompatProvider._get", fake_get)
    return await provider.list_models(credential=KEY)


async def test_openai_hides_the_models_that_cannot_hold_a_conversation(monkeypatch):
    """
    `GET /models` returns everything the account may call. Left unfiltered, the
    dropdown offers Magic Import a model that answers with an audio file.
    """
    got = await _models(OpenAIProvider(), [
        "gpt-5.6-luna", "gpt-5.4-mini",
        "text-embedding-4", "gpt-4o-mini-tts", "gpt-realtime-2.1",
        "gpt-transcribe", "gpt-image-2", "omni-moderation-latest",
        "davinci-002", "gpt-5.6-cyber",
    ], monkeypatch)
    assert [m.id for m in got] == ["gpt-5.4-mini", "gpt-5.6-luna"]


async def test_openai_reports_vision_from_a_table_and_defaults_to_no(monkeypatch):
    """
    The API reports no capabilities at all, so this is curated. A wrong False
    hides one model; a wrong True offers Magic Import one that fails on every
    photo it is given.
    """
    got = {m.id: m.vision for m in await _models(OpenAIProvider(), [
        "gpt-5.6-luna", "gpt-4o", "gpt-5.3-codex", "o4-mini",
    ], monkeypatch)}
    assert got == {"gpt-5.6-luna": True, "gpt-4o": True,
                   "gpt-5.3-codex": False, "o4-mini": False}


async def test_zen_hides_the_families_it_serves_on_another_endpoint(monkeypatch):
    """
    Zen is not uniformly OpenAI-compatible: Claude and Qwen are on `/messages`,
    GPT and Grok on `/responses`, Gemini on `/models/<id>`. Offering them here
    would be offering a control that fails at the point somebody uses it.
    """
    got = await _models(OpenCodeZenProvider(), [
        "deepseek-v4-flash", "glm-5.2", "kimi-k3", "minimax-m3",
        "deepseek-v4-flash-free",
        "claude-opus-5", "gpt-5.6-sol", "grok-4.6", "gemini-3.6-flash",
        "qwen3.6-plus",
    ], monkeypatch)
    assert [m.id for m in got] == [
        "deepseek-v4-flash", "deepseek-v4-flash-free", "glm-5.2", "kimi-k3",
        "minimax-m3"]


async def test_zen_offers_nothing_to_magic_import(monkeypatch):
    """
    #128's own note, landing harder than it was written: the vision-capable
    families on Zen are precisely the ones on the other endpoints, so through
    this connector Magic Import has nothing to bind and the cheap text models go
    to the two tasks that wanted cheap and fast.
    """
    got = await _models(OpenCodeZenProvider(),
                        ["deepseek-v4-flash", "glm-5.2"], monkeypatch)
    assert [m.vision for m in got] == [False, False]


async def test_zen_marks_the_free_tier(monkeypatch):
    got = await _models(OpenCodeZenProvider(),
                        ["big-pickle", "mimo-v2.5-free"], monkeypatch)
    assert {m.id: m.label for m in got} == {
        "big-pickle": "big-pickle", "mimo-v2.5-free": "mimo-v2.5-free · free"}


async def test_listing_models_without_a_key_asks_for_one_instead_of_a_401(
        monkeypatch):
    """
    Settings renders every provider. A doomed round trip per unlinked one is
    both slow and a worse message than "link a key".
    """
    called = []

    async def fake_get(self, url, *, credential, timeout):
        called.append(url)
        return {"data": []}

    monkeypatch.setattr("skylight_local.llm.openai_compat."
                        "OpenAICompatProvider._get", fake_get)
    with pytest.raises(NeedsLink, match="Settings"):
        await OpenAIProvider().list_models(credential=Credential())
    assert called == []
