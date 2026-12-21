"""
The Claude connector (#129).

Driven by patching `_get`/`_post`, the same seam the other two use, so nothing
here reaches Anthropic. The responses are shaped the way the Messages API
shapes one, because the three behaviours worth pinning are all *shapes*: a
schema answer arrives as a forced tool call rather than text, an overload is a
529 that must not be terminal, and a truncated answer is a 200 whose payload
will not parse.
"""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from skylight_local.config import settings as cfg
from skylight_local.llm import base
from skylight_local.llm.anthropic import (_CEILINGS, ANSWER_TOOL, API_VERSION,
                                          AnthropicProvider, media_type)
from skylight_local.llm.base import (Credential, LLMError, LLMModel,
                                     ModelUnavailable, NeedsLink, RateLimited,
                                     Truncated, Unsupported, strict_schema)

KEY = Credential(api_key="sk-ant-test")
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 32

SCHEMA = {"type": "object",
          "properties": {"items": {"type": "array", "items": {"type": "string"}},
                         "note": {"type": ["string", "null"]}}}


def said(text: str = "hello", *, stop: str = "end_turn") -> dict:
    return {"id": "msg_1", "model": "claude-opus-5", "stop_reason": stop,
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 9, "output_tokens": 4}}


def called(payload: dict, *, name: str = ANSWER_TOOL) -> dict:
    return {"id": "msg_1", "model": "claude-opus-5", "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "id": "toolu_1", "name": name,
                         "input": payload}],
            "usage": {"input_tokens": 9, "output_tokens": 4}}


@pytest.fixture(autouse=True)
def storable(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setattr(cfg, "secret_key", Fernet.generate_key().decode())


@pytest.fixture(autouse=True)
def unremembered():
    """The ceiling cache outlives a request on purpose — not a test."""
    _CEILINGS.clear()
    yield
    _CEILINGS.clear()


@pytest.fixture
def sent(monkeypatch):
    box: dict = {"bodies": [], "reply": said(), "headers": None}

    async def fake_post(self, url, body, *, credential, timeout):
        box["bodies"].append(body)
        box["url"] = url
        box["headers"] = self.headers(credential)
        return box["reply"]

    monkeypatch.setattr(AnthropicProvider, "_post", fake_post)
    return box


def _ceiling(monkeypatch, cap):
    """Answer `GET /v1/models/{id}` with an output ceiling. Records the asks."""
    asked: list[str] = []

    async def fake_get(self, url, *, credential, timeout):
        asked.append(url)
        return {"id": url.rsplit("/", 1)[-1], "max_tokens": cap}

    monkeypatch.setattr(AnthropicProvider, "_get", fake_get)
    return asked


# ---- the registry -----------------------------------------------------------

def test_claude_is_registered_and_built():
    provider = base.get("anthropic")
    assert isinstance(provider, AnthropicProvider)
    assert provider.planned is False and provider.requires_credential is True


def test_claude_is_greyed_out_when_no_key_could_be_stored(monkeypatch):
    monkeypatch.setattr(cfg, "secret_key", "")
    reason = AnthropicProvider().configured()
    assert reason and "SKYLIGHT_SECRET_KEY" in reason


# ---- the request ------------------------------------------------------------

def test_the_api_version_is_pinned_and_the_key_is_a_header_not_a_bearer(sent):
    """
    Anthropic authenticates with `x-api-key`, not `Authorization: Bearer` — the
    one place this differs from the other two connectors in a way that is
    silent if you get it wrong (a bearer token is simply ignored, and the call
    reads as an unlinked account).
    """
    headers = AnthropicProvider().headers(KEY)
    assert headers["x-api-key"] == "sk-ant-test"
    assert headers["anthropic-version"] == API_VERSION
    assert "Authorization" not in headers


async def test_a_prompt_becomes_one_user_message(sent):
    await AnthropicProvider().complete(credential=KEY, model="claude-opus-5",
                                       prompt="what is on this flyer")
    body = sent["bodies"][-1]
    assert body["model"] == "claude-opus-5"
    assert body["messages"] == [
        {"role": "user",
         "content": [{"type": "text", "text": "what is on this flyer"}]}]
    assert sent["url"].endswith("/v1/messages")


async def test_max_tokens_is_always_sent(sent):
    """The Messages API rejects a request without it — there is no default."""
    await AnthropicProvider().complete(credential=KEY, model="claude-opus-5",
                                       prompt="hi")
    assert sent["bodies"][-1]["max_tokens"] > 0


async def test_a_task_that_needs_room_gets_it(sent, monkeypatch):
    """
    A caller asking for more than the default is not quietly held to the
    default. This is the whole fix for the school-calendar import that came
    back `Truncated` with zero drafts (#129): the document was fine, 8k of
    answer was not enough to hold it.
    """
    _ceiling(monkeypatch, 64000)
    await AnthropicProvider().complete(credential=KEY, model="claude-sonnet-4-6",
                                       prompt="hi", max_tokens=16384)
    assert sent["bodies"][-1]["max_tokens"] == 16384


async def test_a_request_is_never_larger_than_the_model_allows(sent, monkeypatch):
    """
    The ceiling differs by an order of magnitude across one vendor's line, and
    asking above it is a 400 rather than a clamp — so raising the budget for
    the households on a current model must not break the ones on an older one.
    """
    _ceiling(monkeypatch, 8192)
    await AnthropicProvider().complete(credential=KEY, model="claude-3-5-haiku",
                                       prompt="hi", max_tokens=16384)
    assert sent["bodies"][-1]["max_tokens"] == 8192


async def test_the_ceiling_is_asked_for_once_per_model_not_once_per_import(
        sent, monkeypatch):
    asked = _ceiling(monkeypatch, 64000)
    for _ in range(3):
        await AnthropicProvider().complete(
            credential=KEY, model="claude-sonnet-4-6", prompt="hi",
            max_tokens=16384)
    assert len(asked) == 1


async def test_a_short_answer_task_never_asks_what_the_ceiling_is(sent,
                                                                  monkeypatch):
    """
    Every model in the line allows at least the default, so a request at or
    below it needs no lookup — shopping match does not pay for Magic Import's
    problem.
    """
    asked = _ceiling(monkeypatch, 64000)
    await AnthropicProvider().complete(credential=KEY, model="claude-sonnet-4-6",
                                       prompt="hi", max_tokens=2000)
    assert asked == [] and sent["bodies"][-1]["max_tokens"] == 2000


async def test_an_unanswerable_ceiling_sends_what_was_asked_for(sent,
                                                                monkeypatch):
    """
    A failed lookup must not silently reinstate the small default. If the ask
    really is too large the API says so in the model's own words, which is
    louder and more accurate than anything guessed here.
    """
    async def boom(self, url, *, credential, timeout):
        raise LLMError("Claude (Anthropic) could not be reached: ConnectError")

    monkeypatch.setattr(AnthropicProvider, "_get", boom)
    await AnthropicProvider().complete(credential=KEY, model="claude-sonnet-4-6",
                                       prompt="hi", max_tokens=16384)
    assert sent["bodies"][-1]["max_tokens"] == 16384


async def test_no_sampling_parameters_are_ever_sent(sent):
    """
    Regression, and it was a bad one: `temperature` was sent unconditionally,
    which Haiku accepts and Opus 4.7/4.8/5 and Fable 5 answer 400 for — so the
    cheapest model worked, the capable ones failed on every single request, and
    it read as "Claude is broken" rather than "one parameter is". Sonnet 5
    takes only its own default, so our 0.0 failed there too.

    Asserted even when a caller passes one explicitly: honouring it would put
    the 400 back.
    """
    await AnthropicProvider().complete(credential=KEY, model="claude-opus-5",
                                       prompt="hi", temperature=0.7)
    body = sent["bodies"][-1]
    assert "temperature" not in body
    assert "top_p" not in body and "top_k" not in body


async def test_images_are_base64_blocks_and_come_before_the_text(sent):
    """
    Images first is what the API's own guidance asks for, and the order is not
    cosmetic — it measurably changes what the model attends to.
    """
    await AnthropicProvider().complete(credential=KEY, model="claude-opus-5",
                                       prompt="read it", images=[PNG, JPEG])
    parts = sent["bodies"][-1]["messages"][0]["content"]
    assert [p["type"] for p in parts] == ["image", "image", "text"]
    assert parts[0]["source"]["media_type"] == "image/png"
    assert parts[1]["source"]["media_type"] == "image/jpeg"
    assert base64.b64decode(parts[0]["source"]["data"]) == PNG


def test_an_image_type_is_sniffed_from_the_bytes():
    assert media_type(PNG) == "image/png"
    assert media_type(JPEG) == "image/jpeg"
    assert media_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    with pytest.raises(Unsupported, match="PNG, JPEG"):
        media_type(b"%PDF-1.7 not an image")


# ---- structured output ------------------------------------------------------

async def test_a_schema_becomes_a_forced_tool_call(sent):
    """
    #129's shape: the model's only way to answer is to fill the schema in, so
    "the JSON came wrapped in prose" is not a failure that can happen here.
    """
    sent["reply"] = called({"items": ["a"], "note": None})
    await AnthropicProvider().complete(credential=KEY, model="claude-opus-5",
                                       prompt="extract", schema=SCHEMA)
    body = sent["bodies"][-1]
    assert body["tool_choice"] == {"type": "tool", "name": ANSWER_TOOL}
    tool = body["tools"][0]
    assert tool["name"] == ANSWER_TOOL and tool["strict"] is True
    # `strict: true` rejects an open or optional-property schema outright.
    assert tool["input_schema"]["additionalProperties"] is False
    assert tool["input_schema"]["required"] == ["items", "note"]


async def test_the_tool_arguments_come_back_as_the_completion_text(sent):
    sent["reply"] = called({"items": ["sports day"], "note": None})
    got = await AnthropicProvider().complete(
        credential=KEY, model="claude-opus-5", prompt="extract", schema=SCHEMA)
    assert json.loads(got.text) == {"items": ["sports day"], "note": None}


async def test_a_schema_answered_in_prose_is_an_error_not_an_empty_result(sent):
    """
    Should be impossible with `tool_choice` forcing the call — but a caller
    receiving prose where it expected JSON must fail loudly, not hand an empty
    draft queue to somebody who will read it as "nothing on the flyer".
    """
    sent["reply"] = said("I'm not sure what you want extracted.")
    with pytest.raises(LLMError, match=ANSWER_TOOL):
        await AnthropicProvider().complete(
            credential=KEY, model="claude-opus-5", prompt="extract",
            schema=SCHEMA)


def test_the_shared_schema_tightening_is_the_one_from_base():
    """Both strict-mode APIs demand the same thing; it is written once."""
    tightened = strict_schema(SCHEMA)
    assert tightened["required"] == ["items", "note"]
    assert tightened["additionalProperties"] is False


# ---- the system prompt and caching -----------------------------------------

async def test_the_system_prompt_is_sent_separately_and_marked_cacheable(sent):
    """
    Caching is a prefix match, so the stable half has to arrive as its own
    field — concatenated into the prompt behind a date, there is no prefix to
    cache and nothing downstream can recover the split.
    """
    await AnthropicProvider().complete(
        credential=KEY, model="claude-opus-5", prompt="Today is Tuesday.",
        system="You extract events from household documents.")
    body = sent["bodies"][-1]
    assert body["system"] == [{
        "type": "text",
        "text": "You extract events from household documents.",
        "cache_control": {"type": "ephemeral"}}]
    # And it is *not* also glued onto the user turn.
    assert body["messages"][0]["content"][0]["text"] == "Today is Tuesday."


async def test_no_system_prompt_sends_no_system_field(sent):
    await AnthropicProvider().complete(credential=KEY, model="claude-opus-5",
                                       prompt="hi")
    assert "system" not in sent["bodies"][-1]


async def test_cache_tokens_count_as_input_tokens(sent):
    """
    Otherwise a cached import reads as having consumed almost nothing, and the
    one number that shows caching is working looks like a bug instead.
    """
    sent["reply"] = {
        "model": "claude-opus-5", "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 12, "cache_read_input_tokens": 900,
                  "cache_creation_input_tokens": 100, "output_tokens": 5},
    }
    got = await AnthropicProvider().complete(credential=KEY,
                                             model="claude-opus-5", prompt="hi")
    assert got.input_tokens == 1012 and got.output_tokens == 5


# ---- the answer -------------------------------------------------------------

async def test_a_truncated_answer_says_so_rather_than_failing_to_parse(sent):
    sent["reply"] = said('{"items": ["half an ev', stop="max_tokens")
    with pytest.raises(Truncated, match="output limit"):
        await AnthropicProvider().complete(
            credential=KEY, model="claude-opus-5", prompt="hi", schema=SCHEMA)


async def test_a_truncated_answer_names_the_limit_it_hit(sent):
    """
    "It ran out of room" is only actionable with the number attached — it is
    the difference between a limit that needs raising and a document that needs
    splitting, and the batch shows this sentence to whoever submitted it.
    """
    sent["reply"] = said("{", stop="max_tokens")
    with pytest.raises(Truncated, match="8192 tokens"):
        await AnthropicProvider().complete(
            credential=KEY, model="claude-opus-5", prompt="hi", schema=SCHEMA)


async def test_a_refusal_is_raised_rather_than_returned_empty(sent):
    sent["reply"] = {"model": "claude-opus-5", "stop_reason": "refusal",
                     "content": [], "usage": {}}
    with pytest.raises(LLMError, match="declined"):
        await AnthropicProvider().complete(credential=KEY,
                                           model="claude-opus-5", prompt="hi")


async def test_an_empty_answer_is_an_error(sent):
    sent["reply"] = said("")
    with pytest.raises(LLMError, match="empty answer"):
        await AnthropicProvider().complete(credential=KEY,
                                           model="claude-opus-5", prompt="hi")


async def test_a_completion_carries_what_it_cost(sent):
    got = await AnthropicProvider().complete(credential=KEY,
                                             model="claude-opus-5", prompt="hi")
    assert (got.input_tokens, got.output_tokens) == (9, 4)
    assert got.provider == "anthropic" and got.text == "hello"


async def test_no_key_is_refused_before_a_request_is_made(sent):
    with pytest.raises(NeedsLink, match="Settings"):
        await AnthropicProvider().complete(credential=Credential(),
                                           model="claude-opus-5", prompt="hi")
    assert sent["bodies"] == []


# ---- failures ---------------------------------------------------------------

def _response(status: int, body: dict) -> httpx.Response:
    return httpx.Response(status, json=body,
                          request=httpx.Request("POST", "http://test"))


def test_an_overload_is_retryable_not_a_hard_failure():
    """
    #129 calls this out specifically. `overloaded_error` arrives during exactly
    the traffic peaks when a household is most likely to be importing, and
    treated as terminal it fails an import that a retry a minute later
    completes.
    """
    with pytest.raises(RateLimited, match="overloaded"):
        AnthropicProvider()._unwrap(_response(
            529, {"type": "error", "error": {"type": "overloaded_error",
                                             "message": "Overloaded"}}))


def test_an_overload_is_recognised_by_its_type_even_on_another_status():
    """The envelope is the authority; the status has moved before."""
    with pytest.raises(RateLimited):
        AnthropicProvider()._unwrap(_response(
            500, {"error": {"type": "overloaded_error", "message": "busy"}}))


@pytest.mark.parametrize("status, expected", [
    (429, RateLimited), (401, NeedsLink), (403, NeedsLink),
    (404, ModelUnavailable), (400, Unsupported), (500, LLMError),
])
def test_statuses_map_to_the_error_that_says_what_to_do(status, expected):
    with pytest.raises(expected):
        AnthropicProvider()._unwrap(_response(
            status, {"error": {"type": "invalid_request_error",
                               "message": "nope"}}))


def test_the_providers_own_words_survive_into_the_error():
    with pytest.raises(NeedsLink, match="invalid x-api-key"):
        AnthropicProvider()._unwrap(_response(
            401, {"error": {"type": "authentication_error",
                            "message": "invalid x-api-key"}}))


async def test_an_unreachable_host_is_an_llm_error_not_an_httpx_one():
    async def boom():
        raise httpx.ConnectError("")

    with pytest.raises(LLMError, match="could not be reached: ConnectError"):
        await AnthropicProvider()._send(boom())


# ---- the catalogue ----------------------------------------------------------

async def _models(rows, monkeypatch):
    async def fake_get(self, url, *, credential, timeout):
        return {"data": rows}

    monkeypatch.setattr(AnthropicProvider, "_get", fake_get)
    return await AnthropicProvider().list_models(credential=KEY)


async def test_vision_is_read_from_the_api_not_a_curated_table(monkeypatch):
    """
    The one connector of the three that can do this honestly: Anthropic reports
    `capabilities` per model, so nothing here has to guess from a name or go
    stale in a tuple.
    """
    got = await _models([
        {"id": "claude-opus-5", "display_name": "Claude Opus 5",
         "max_input_tokens": 1000000,
         "capabilities": {"image_input": {"supported": True}}},
        {"id": "claude-text-only", "display_name": "Text Only",
         "capabilities": {"image_input": {"supported": False}}},
    ], monkeypatch)
    assert {m.id: m.vision for m in got} == {
        "claude-opus-5": True, "claude-text-only": False}
    assert got[0].label == "Claude Opus 5" and got[0].context == 1000000


async def test_the_output_ceiling_is_read_from_the_catalogue_too(monkeypatch):
    """
    `max_tokens` in the models API is the *output* ceiling — the context window
    is `max_input_tokens`, which is the opposite of how the request body reads.
    Listing also warms the cache, so an import usually asks nobody.
    """
    got = await _models([{"id": "claude-sonnet-4-6", "max_input_tokens": 1000000,
                          "max_tokens": 64000},
                         {"id": "claude-mystery"}], monkeypatch)
    assert [m.max_output for m in got] == [None, 64000]
    assert _CEILINGS[("https://api.anthropic.com/v1", "claude-sonnet-4-6")] == 64000


async def test_a_capability_tree_we_do_not_recognise_does_not_take_settings_down(
        monkeypatch):
    """
    The tree is untyped and grows branches. Absent, null, or a shape we did not
    expect all read as "no vision" rather than as a `TypeError` that takes the
    whole Settings screen with it.
    """
    got = await _models([
        {"id": "a"},
        {"id": "b", "capabilities": None},
        {"id": "c", "capabilities": {"image_input": "yes please"}},
        {"id": "d", "capabilities": {"image_input": {}}},
    ], monkeypatch)
    assert [m.vision for m in got] == [False, False, False, False]


async def test_listing_models_without_a_key_asks_for_one(monkeypatch):
    called = []

    async def fake_get(self, url, *, credential, timeout):
        called.append(url)
        return {"data": []}

    monkeypatch.setattr(AnthropicProvider, "_get", fake_get)
    with pytest.raises(NeedsLink, match="Settings"):
        await AnthropicProvider().list_models(credential=Credential())
    assert called == []
