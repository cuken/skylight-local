"""
Claude, direct from Anthropic (#129).

Its own module rather than a variant of `openai_compat.py`, because the
Messages API differs in every place that matters here: images are content
blocks with a sniffed media type rather than data URIs, structured output is a
forced tool call rather than a response format, the system instruction is a
top-level field rather than a message, and there is a distinct overload signal
that must not be treated as a failure.

## Why this is worth holding alongside #128

Zen resells Claude at Anthropic's exact list price, so the gateway is not a
cheaper route to these models — the saving there is in choosing a cheaper
model, not a cheaper vendor. What a direct account buys is **prompt caching**
on the instruction half of the extraction prompt, which is identical across
every import and reads at a tenth of input price; and the vision models at all,
since the half of Zen this codebase can reach is text-only (see
`llm/opencode.py`).

## The Batch API is deliberately not here

#129 asked for it, at half price for "a draft queue — nobody waiting on a
spinner". Checked against the code, that premise holds for one of the two ways
a document arrives and not the other: `services/inbound_mail.py` extracts from
an emailed attachment with nobody watching, but `webapi/magic_import.py` is
reached from an upload screen that renders "Reading it…" while the request is
in flight. Batch turnaround is usually under an hour and allowed to be
twenty-four, so on that path it is not a discount, it is the feature not
working.

The arithmetic settled it for the other path. A four-page flyer is roughly 9k
input and 1.2k output — seven or eight cents on Opus, under two on Haiku — so a
busy household saves on the order of a dollar a month, against a permanent
state machine: a stored batch id, a status the review and commit guards have to
learn, a poller, and failure modes that surface hours after the request. The
mailbox flow would also go from "forward a flyer, get a reply" to "…get a reply
sometime today", which is a regression in the thing that makes it good.

It becomes the right mechanism the moment a *bulk* path exists — an archive
import, where a hundred documents arrive at once and nobody could be waiting by
construction. Not before.

## Capabilities are reported, not guessed

Unlike the two OpenAI-compatible backends, `GET /v1/models` here answers with
`capabilities` per model — `image_input.supported` among them. So `list_models`
maps vision from the API and needs no curated table, which is the arrangement
`LLMModel` asks for and the only one of the three connectors that can honour it.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any, Optional

import httpx

from .. import crypto
from .base import (Completion, Credential, LLMError, LLMModel, ModelUnavailable,
                   NeedsLink, RateLimited, Truncated, Unsupported, register,
                   strict_schema)

log = logging.getLogger("skylight_local")

#: Pinned rather than tracking latest: this is a wire contract, and a version
#: bump is a thing to read release notes for, not to receive silently.
API_VERSION = "2023-06-01"

#: The tool a schema is expressed as. See `complete()`.
ANSWER_TOOL = "record_answer"

#: `(base url, model) -> output ceiling`, as the API reported it.
#:
#: Process-wide and never invalidated, which is safe because it holds a
#: published property of a model rather than anything of a household's: the
#: number is the same for every caller, and a model whose ceiling changes gets
#: a new id. A restart re-reads it. Nothing secret goes in here — see the note
#: on `LLMProvider` about not caching credentials.
_CEILINGS: dict[tuple[str, str], int] = {}

#: What the API accepts as an image block, by leading bytes.
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def media_type(blob: bytes) -> str:
    """
    The media type of an image, or `Unsupported` naming what we can send.

    Sniffed, not taken from the caller: the declared type has to match the
    bytes or the API rejects the block, and the two sources images arrive from
    differ — `services/pdf.py` renders PNG, an uploaded photo is usually JPEG.
    """
    for magic, kind in _MAGIC:
        if blob.startswith(magic):
            return kind
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return "image/webp"
    raise Unsupported(
        "That image is in a format Claude does not accept. PNG, JPEG, GIF and "
        "WebP are the ones it takes.")


class AnthropicProvider:
    name = "anthropic"
    label = "Claude (Anthropic)"
    requires_credential = True
    planned = False

    default_base_url = "https://api.anthropic.com/v1"
    #: What to ask for when the caller names no limit, and — because it is the
    #: ceiling of the *smallest* model in the line — the value below which
    #: `_ceiling` need not ask the API anything.
    #:
    #: The Messages API requires the field, and unlike the other two backends
    #: there is no sensible default: a request without it is rejected rather
    #: than answered with whatever the model felt like. Callers that can
    #: produce a long answer say so — see `LLMTask.max_output_tokens` — rather
    #: than this number being raised for everything, because it is also what
    #: keeps a runaway answer on a short-answer task from running for minutes.
    default_max_tokens = 8192

    def base_url(self, credential: Credential) -> str:
        return (credential.base_url or self.default_base_url).rstrip("/")

    def configured(self) -> Optional[str]:
        """
        Usable once a key can be stored at all — same deployment-level
        precondition as the other hosted providers, asked of `crypto` rather
        than reimplemented so the reason carries the command that fixes it.
        """
        try:
            crypto.encrypt("")
        except crypto.SecretUnavailable as exc:
            return str(exc)
        return None

    # -- reading ------------------------------------------------------------

    async def list_models(self, *, credential: Credential) -> list[LLMModel]:
        if not (credential.api_key or "").strip():
            raise NeedsLink(
                f"{self.label} has no API key stored. Link one in Settings.")

        payload = await self._get(f"{self.base_url(credential)}/models",
                                  credential=credential, timeout=20.0)
        out: list[LLMModel] = []
        for row in payload.get("data") or []:
            model_id = (row or {}).get("id")
            if not model_id:
                continue
            caps = row.get("capabilities") or {}
            out.append(LLMModel(
                id=model_id,
                label=row.get("display_name") or model_id,
                # Reported, not inferred from the name — the one connector of
                # the three that gets to say this. A model whose entry omits
                # the capability reads as False for the same reason as
                # everywhere else: a wrong True fails on every photo.
                vision=bool(_supported(caps, "image_input")),
                tools=True,
                context=row.get("max_input_tokens"),
                # `max_tokens` here is the *output* ceiling, not the context
                # window — the models API names the two `max_tokens` and
                # `max_input_tokens`, which is the wrong way round from how the
                # request body reads.
                max_output=_positive(row.get("max_tokens")),
            ))
        for model in out:
            if model.max_output:
                # Free: Settings lists models far more often than an import
                # runs, so `complete()` usually finds the ceiling already here
                # and asks nobody.
                _CEILINGS[(self.base_url(credential), model.id)] = model.max_output
        return sorted(out, key=lambda m: m.id)

    async def warm(self, *, credential: Credential, model: str,
                   timeout: float = 120.0) -> None:
        """Nothing to load — a hosted model has no cold start to move."""
        return None

    # -- generating ---------------------------------------------------------

    async def complete(
        self,
        *,
        credential: Credential,
        model: str,
        prompt: str,
        system: Optional[str] = None,
        images: Optional[list[bytes]] = None,
        schema: Optional[dict] = None,
        temperature: float = 0.0,
        max_tokens: Optional[int] = None,
        timeout: float = 600.0,
    ) -> Completion:
        """
        One turn, synchronously.

        **Structured output is a forced tool call**, not a response format. The
        schema becomes a single tool with `strict: true`, and `tool_choice`
        names it, so the model's only way to answer is to fill the schema in —
        and the arguments come back already parsed, which removes the whole
        class of "the JSON was wrapped in prose" failure the local provider has
        to defend against. It is also the option that works on every model in
        the line rather than the current few, which matters when the binding
        outlives the model that satisfied it.

        **`temperature` is accepted and deliberately not sent.** It is not
        usable on this vendor's current line: Opus 4.7, 4.8, Opus 5 and Fable 5
        removed sampling parameters outright and answer 400 for any of them,
        and Sonnet 5 accepts only its own default — so our 0.0 is a 400 there
        too. Haiku 4.5 and older still take it, which is the trap: sending it
        unconditionally works on the cheapest model and fails 100% of the time
        on the capable ones, so the failure looks like "Claude is broken" rather
        than "one parameter is". Nothing is lost by dropping it, because the
        determinism it was buying comes from the forced tool call and its
        schema, and Anthropic's own guidance is to steer with the prompt.

        Kept in the signature because it is part of the protocol every provider
        implements — `llm/ollama.py` and the OpenAI-compatible pair all honour
        it. If a caller ever needs sampling control here, the way to add it is a
        per-model capability check (this API reports capabilities — see
        `list_models`), not an unconditional field.

        Synchronous is the only mode here on purpose — see the module docstring
        on why the Batch API was declined rather than deferred.
        """
        if not (credential.api_key or "").strip():
            raise NeedsLink(
                f"{self.label} has no API key stored. Link one in Settings.")

        content: list[dict[str, Any]] = []
        for blob in images or []:
            # Images before text, which is what the API's own guidance asks
            # for and measurably what the models answer best on.
            content.append({"type": "image",
                            "source": {"type": "base64",
                                       "media_type": media_type(blob),
                                       "data": base64.b64encode(blob).decode()}})
        content.append({"type": "text", "text": prompt})

        limit = await self._ceiling(credential, model,
                                    max_tokens or self.default_max_tokens)

        # No `temperature`, on purpose — see the docstring. Sending it is a 400
        # on every model in the current line except the oldest.
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": limit,
            "messages": [{"role": "user", "content": content}],
        }
        if system:
            body["system"] = self._system_blocks(system)
        if schema:
            body["tools"] = [{
                "name": ANSWER_TOOL,
                "description": "Record the answer in the required shape.",
                "strict": True,
                "input_schema": strict_schema(schema),
            }]
            body["tool_choice"] = {"type": "tool", "name": ANSWER_TOOL}

        started = time.monotonic()
        data = await self._post(f"{self.base_url(credential)}/messages", body,
                                credential=credential, timeout=timeout)
        elapsed_ms = int((time.monotonic() - started) * 1000)

        text = self._answer(data, model=model, schema=schema, limit=limit)

        usage = data.get("usage") or {}
        return Completion(
            text=text,
            model=data.get("model") or model,
            provider=self.name,
            # Cache reads and writes are input tokens too, and leaving them out
            # would make a cached import look like it read almost nothing.
            input_tokens=(int(usage.get("input_tokens") or 0)
                          + int(usage.get("cache_read_input_tokens") or 0)
                          + int(usage.get("cache_creation_input_tokens") or 0)),
            output_tokens=int(usage.get("output_tokens") or 0),
            duration_ms=elapsed_ms,
        )

    async def _ceiling(self, credential: Credential, model: str,
                       want: int) -> int:
        """
        `want`, or the model's own limit if it is lower.

        Needed because the ceiling varies by an order of magnitude *within* one
        vendor's line — 8k on the older models, 128k on the current ones — and
        the API answers 400 for a `max_tokens` above the model's own, rather
        than clamping it. Without this, raising Magic Import's budget would fix
        the households on a current model by breaking the ones on an older one,
        which is a worse trade than the bug.

        Asked of the API rather than kept in a table here, for the same reason
        `list_models` reads `image_input` rather than guessing from the name:
        the table would be wrong the week a model ships.

        Costs a request only when somebody asks for more than the floor every
        model in the line allows, so the two short-answer tasks never pay it,
        and Magic Import pays it once per model per process — a model that
        reports no ceiling is asked again next time rather than remembered as
        having none, which is the cheap way round: the answer is a number the
        API is expected to grow, not one it is expected to withhold. A lookup
        that fails is not fatal: the request goes out with what was asked for, and
        if that is genuinely too large the 400 says so in the model's own
        words — louder and more accurate than anything guessed here.
        """
        if want <= self.default_max_tokens:
            return want
        key = (self.base_url(credential), model)
        cap = _CEILINGS.get(key)
        if cap is None:
            try:
                row = await self._get(f"{self.base_url(credential)}/models/{model}",
                                      credential=credential, timeout=20.0)
            except LLMError as exc:
                log.info("anthropic: no output ceiling for %s (%s)", model, exc)
                return want
            cap = _positive(row.get("max_tokens"))
            if cap:
                _CEILINGS[key] = cap
        return min(want, cap) if cap else want

    def _system_blocks(self, system: str) -> list[dict[str, Any]]:
        """
        The system instruction, marked cacheable.

        Caching is a **prefix match**, which is the whole reason `complete()`
        takes `system` separately rather than letting callers concatenate: the
        stable half has to physically precede the volatile half, and nothing
        downstream can recover that split once the two are one string. With the
        breakpoint here, every import after the first reads the instructions at
        a tenth of input price instead of paying for them again.

        **It does not pay below the model's minimum cacheable prefix** — around
        1k tokens on most of the line — and today's extraction instructions are
        shorter than that, so this is currently a no-op that costs nothing and
        starts working the moment the prompt grows past it or a longer one is
        bound. The failure mode is silent either way (`cache_creation_input_
        tokens` simply stays 0), which is why it is written down here rather
        than left to be rediscovered from a bill.
        """
        return [{"type": "text", "text": system,
                 "cache_control": {"type": "ephemeral"}}]

    def _answer(self, data: dict, *, model: str, schema: Optional[dict],
                limit: Optional[int] = None) -> str:
        """The payload, or the error that explains why there is not one."""
        stop = data.get("stop_reason")
        blocks = data.get("content") or []

        if stop == "refusal":
            raise LLMError(
                f"{model} declined to answer. If this repeats on ordinary "
                f"household documents, the prompt is worth a look.")

        if stop == "max_tokens":
            # Raised rather than left to the JSON parser: a cut-off answer
            # fails as a parse error, which reads as a model that cannot
            # produce JSON rather than one that ran out of room.
            raise Truncated(
                f"{model} hit its output limit"
                f"{f' of {limit} tokens' if limit else ''} and its answer is "
                f"incomplete. A smaller document will fix it; retrying the "
                f"same request will not.")

        if schema:
            for block in blocks:
                if block.get("type") == "tool_use" and block.get("name") == ANSWER_TOOL:
                    # Already parsed by the API, so this is a re-serialise
                    # rather than a parse — the caller's contract is text.
                    return json.dumps(block.get("input") or {})
            raise LLMError(
                f"{model} did not call {ANSWER_TOOL}, so there is no answer in "
                f"the required shape. Its reply was: "
                f"{_text_of(blocks)[:200] or '(nothing)'}")

        text = _text_of(blocks).strip()
        if not text:
            raise LLMError(
                f"{model} returned an empty answer. If this repeats, the model "
                f"may not accept this kind of input.")
        return text

    # -- transport ----------------------------------------------------------

    def headers(self, credential: Credential) -> dict[str, str]:
        return {"x-api-key": (credential.api_key or "").strip(),
                "anthropic-version": API_VERSION,
                "content-type": "application/json"}

    async def _get(self, url: str, *, credential: Credential,
                   timeout: float) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return self._unwrap(await self._send(
                client.get(url, headers=self.headers(credential))))

    async def _post(self, url: str, body: dict, *, credential: Credential,
                    timeout: float) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return self._unwrap(await self._send(
                client.post(url, json=body, headers=self.headers(credential))))

    async def _send(self, awaitable) -> httpx.Response:
        try:
            return await awaitable
        except httpx.HTTPError as exc:
            # The type name matters: `str(httpx.ReadTimeout())` is empty, and a
            # message built from it says nothing at all.
            detail = str(exc).strip() or type(exc).__name__
            raise LLMError(f"{self.label} could not be reached: {detail}") from exc

    def _unwrap(self, response: httpx.Response) -> dict:
        status = response.status_code
        kind, detail = _error(response)

        # 529 `overloaded_error` is Anthropic saying "not right now", not "no".
        # Treated as a hard failure it would fail an import that a retry a
        # minute later completes — and it arrives during exactly the traffic
        # peaks when a household is most likely to be using the feature.
        if kind == "overloaded_error" or status == 529:
            raise RateLimited(f"{self.label} is overloaded{_suffix(detail)}")
        if status == 429:
            raise RateLimited(f"{self.label} is rate-limiting us{_suffix(detail)}")
        if status in (401, 403):
            raise NeedsLink(f"{self.label} rejected the API key{_suffix(detail)}")
        if status == 404:
            raise ModelUnavailable(
                f"{self.label} is not serving that model any more{_suffix(detail)}")
        if status == 400:
            raise Unsupported(f"{self.label} rejected the request{_suffix(detail)}")
        if status >= 400:
            raise LLMError(f"{self.label} answered {status}{_suffix(detail)}")

        try:
            return response.json()
        except ValueError as exc:
            raise LLMError(f"{self.label} returned a non-JSON body.") from exc


def _positive(value: Any) -> Optional[int]:
    """A usable token count, or None for anything that is not one."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _supported(capabilities: Any, name: str) -> bool:
    """
    `capabilities[name].supported`, tolerating every shape it is not.

    The tree is untyped and grows new branches over time, so a capability that
    is absent, null or shaped unexpectedly reads as unsupported rather than
    taking Settings down with a `TypeError`.
    """
    entry = (capabilities or {}).get(name) if isinstance(capabilities, dict) else None
    return bool(entry.get("supported")) if isinstance(entry, dict) else False


def _text_of(blocks: Any) -> str:
    if not isinstance(blocks, list):
        return ""
    return "".join(b.get("text") or "" for b in blocks
                   if isinstance(b, dict) and b.get("type") == "text")


def _error(response: httpx.Response) -> tuple[str, str]:
    """`(error type, message)` from the envelope. Never raises."""
    try:
        error = (response.json() or {}).get("error")
    except ValueError:
        return "", response.text[:200].strip()
    if not isinstance(error, dict):
        return "", str(error or "").strip()
    return str(error.get("type") or ""), str(error.get("message") or "").strip()


def _suffix(detail: str) -> str:
    return f": {detail}" if detail else ""


register(AnthropicProvider())
