"""
The OpenAI chat-completions wire format, shared by #130 and #128.

Two connectors speak it — OpenAI itself and OpenCode Zen, which resells other
vendors behind the same shape — so the request shaping lives here once. Writing
it twice was the alternative and it is the worse one: the two would agree on the
day they were written and then drift, and the drift would show up as one of them
quietly losing structured output while the other kept it.

Subclasses supply the endpoint, the model filter and the capability table.
Everything about *how a request is built and how a failure is classified* is
here, because those are the parts a caller depends on being identical.

## Three things this format gets wrong quietly

1. **`max_tokens` is not the field any more.** The current OpenAI line requires
   `max_completion_tokens` and answers 400 for `max_tokens`; most non-OpenAI
   backends behind a compatible gateway still take the old name. It is a class
   attribute rather than a constant for exactly that reason.

2. **Reasoning models reject `temperature`.** Not "ignore" — 400, on every
   request. Our own default is `temperature=0.0` because extraction wants
   determinism, so binding a current OpenAI model would fail 100% of the time
   with no obvious cause. `_generate` drops a parameter the API names as
   unsupported and retries once, which turns a total failure into a logged
   quirk.

3. **A refusal is a 200.** `message.refusal` is set and `message.content` is
   null, so a naive read produces an empty string — indistinguishable from a
   model that found nothing, which is the failure mode `llm/ollama.py`'s
   docstring is also mostly about. It is raised, with the reason.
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
                   NeedsLink, RateLimited, Truncated, Unsupported,
                   # `strict: true` rejects an open or optional-property schema
                   # outright, so the tightening is the API's precondition and
                   # is shared with the Anthropic connector — see `base`.
                   strict_schema)

log = logging.getLogger("skylight_local")

#: Parameters the API is allowed to reject without it being fatal — see note 2.
#: Order is the order they are dropped in.
_DROPPABLE = ("temperature", "max_completion_tokens", "max_tokens")

#: Leading bytes -> media type. Sniffed rather than trusted from the caller,
#: because the media type on the wire has to match the bytes: a PNG announced as
#: a JPEG is rejected by the API, and `services/pdf.py` renders PNG while an
#: uploaded photo is usually JPEG.
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def media_type(blob: bytes) -> str:
    """The media type of an image, or `Unsupported` naming what we can send."""
    for magic, kind in _MAGIC:
        if blob.startswith(magic):
            return kind
    # WEBP is `RIFF....WEBP`, so the tag is not at offset 0.
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return "image/webp"
    raise Unsupported(
        "That image is in a format the model API does not accept. "
        "PNG, JPEG, GIF and WebP are the ones it takes.")


def data_uri(blob: bytes) -> str:
    return f"data:{media_type(blob)};base64,{base64.b64encode(blob).decode()}"


def _text_of(content: Any) -> str:
    """
    The text of a message, whether it arrived as a string or as parts.

    The specification says string; gateways in front of other vendors sometimes
    answer with the content-part list they got from the backend. Reading only
    the string case turns that into "the model returned nothing", which is the
    one symptom worth never producing.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text") or "" for part in content
                       if isinstance(part, dict))
    return ""


class OpenAICompatProvider:
    """
    One backend speaking chat completions. Stateless; every call takes its
    credential.
    """

    name = ""
    label = ""
    requires_credential = True
    planned = False

    #: Where the API lives when the household has not overridden it. Includes
    #: the version segment, because that is how both vendors publish it.
    default_base_url = ""
    #: See note 1 in the module docstring.
    token_limit_field = "max_completion_tokens"

    # -- configuration ------------------------------------------------------

    def base_url(self, credential: Credential) -> str:
        return (credential.base_url or self.default_base_url).rstrip("/")

    def configured(self) -> Optional[str]:
        """
        Usable when a key could be stored at all.

        The deployment-level precondition for a hosted provider is encryption at
        rest, in the same way the local provider's is a host URL: without
        `SKYLIGHT_SECRET_KEY` there is nowhere to put a key, so offering the
        provider would be offering a control that cannot work. `crypto` is asked
        rather than reimplemented, so the reason carries the command that fixes
        it and an *invalid* key greys the provider out too.
        """
        try:
            crypto.encrypt("")
        except crypto.SecretUnavailable as exc:
            return str(exc)
        return None

    # -- what a subclass decides --------------------------------------------

    def offers(self, model_id: str) -> bool:
        """Whether this model belongs in a dropdown at all."""
        return True

    def sees(self, model_id: str) -> bool:
        """
        Whether this model accepts images.

        Neither backend reports it — `/models` returns id, object, created and
        owned_by and nothing else — so subclasses answer from a curated table.
        Default False, and the asymmetry is deliberate: a wrong False hides one
        model from one dropdown, while a wrong True offers Magic Import a model
        that will fail on every photo it is given.
        """
        return False

    def label_for(self, model_id: str) -> str:
        return model_id

    # -- reading ------------------------------------------------------------

    async def list_models(self, *, credential: Credential) -> list[LLMModel]:
        # Refused here rather than by the API. An unauthenticated request has
        # exactly one possible answer, and asking for it anyway turns rendering
        # Settings into a round trip per unlinked provider — plus it is the
        # difference between "link a key" and "401 Unauthorized" as the reason
        # somebody is shown.
        if not (credential.api_key or "").strip():
            raise NeedsLink(
                f"{self.label} has no API key stored. Link one in Settings.")
        payload = await self._get(f"{self.base_url(credential)}/models",
                                  credential=credential, timeout=20.0)
        out: list[LLMModel] = []
        for row in payload.get("data") or []:
            model_id = (row or {}).get("id")
            if not model_id or not self.offers(model_id):
                continue
            out.append(LLMModel(id=model_id, label=self.label_for(model_id),
                                vision=self.sees(model_id), tools=True))
        return sorted(out, key=lambda m: m.id)

    async def warm(self, *, credential: Credential, model: str,
                   timeout: float = 120.0) -> None:
        """
        Nothing to do: a hosted backend has no cold load to move out of the way.

        Implemented rather than omitted so `services.llm.warm` finds it and
        records a success, which keeps "warming did nothing" and "warming
        failed" distinguishable in the log.
        """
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
        if not (credential.api_key or "").strip():
            raise NeedsLink(
                f"{self.label} has no API key stored. Link one in Settings.")

        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for blob in images or []:
            content.append({"type": "image_url",
                            "image_url": {"url": data_uri(blob)}})

        messages: list[dict[str, Any]] = []
        if system:
            # A `system` role message rather than a prefix on the user turn:
            # the models behind both of these backends weight the two
            # differently, and it is the half a cache breakpoint would go on.
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": content})

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens:
            body[self.token_limit_field] = max_tokens
        if schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "answer", "strict": True,
                                "schema": strict_schema(schema)},
            }

        started = time.monotonic()
        data = await self._generate(body, credential=credential, timeout=timeout)
        elapsed_ms = int((time.monotonic() - started) * 1000)

        choice = (data.get("choices") or [{}])[0] or {}
        message = choice.get("message") or {}

        # A refusal is a 200 with no content — see note 3. Raised rather than
        # returned empty, because an empty draft queue reads as "the model found
        # nothing in your flyer", which sends whoever looks into it after the
        # document rather than after the prompt.
        refusal = message.get("refusal")
        if refusal:
            raise LLMError(f"{model} declined to answer: {refusal}")

        if choice.get("finish_reason") == "length":
            raise Truncated(
                f"{model} hit its output limit and its answer is incomplete. "
                f"A smaller task or a larger limit will fix it; a truncated "
                f"answer will not parse as JSON however many times it is tried.")

        text = _text_of(message.get("content")).strip()
        if not text:
            raise LLMError(
                f"{model} returned an empty answer. If this repeats, the model "
                f"may not accept this kind of input.")

        if schema:
            # `strict: true` guarantees this, so a failure here means the
            # guarantee was not honoured — worth saying plainly rather than
            # letting the caller's `json.loads` blame the caller's schema.
            try:
                text = json.dumps(json.loads(text))
            except ValueError as exc:
                raise LLMError(
                    f"{model} did not return usable JSON: {exc}") from exc

        usage = data.get("usage") or {}
        return Completion(
            text=text,
            model=data.get("model") or model,
            provider=self.name,
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            duration_ms=elapsed_ms,
        )

    async def _generate(self, body: dict, *, credential: Credential,
                        timeout: float) -> dict:
        """
        POST the completion, dropping parameters the API says it will not take.

        See note 2: a current OpenAI model rejects `temperature` outright, and
        our own default sets it on every call. Retrying without the parameter
        the error names is the difference between "this model does not support
        temperature" being a logged quirk and being a feature that never once
        worked. Bounded by the list, so a backend that refuses everything ends
        up raising rather than looping.
        """
        url = f"{self.base_url(credential)}/chat/completions"
        for _ in range(len(_DROPPABLE)):
            try:
                return await self._post(url, body, credential=credential,
                                        timeout=timeout)
            except Unsupported as exc:
                offender = next((p for p in _DROPPABLE
                                 if p in body and p in str(exc)), None)
                if offender is None:
                    raise
                log.info("%s: %s does not accept %s; retrying without it",
                         self.name, body.get("model"), offender)
                body = {k: v for k, v in body.items() if k != offender}
        return await self._post(url, body, credential=credential, timeout=timeout)

    # -- transport ----------------------------------------------------------
    #
    # Private and tiny, so tests drive a provider by patching these two rather
    # than standing up an HTTP server — the same arrangement as `llm/ollama.py`.

    def headers(self, credential: Credential) -> dict[str, str]:
        return {"Authorization": f"Bearer {(credential.api_key or '').strip()}",
                "Content-Type": "application/json"}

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
        """
        Turn a transport failure into an `LLMError` rather than an httpx one.

        Every caller here already handles `LLMError`; a bare `ReadTimeout`
        escaping instead is a 500 out of the link endpoint, which is a wrong
        answer to a mistyped base URL. The type name is included because
        `str(httpx.ReadTimeout())` is empty — the same trap `services.llm.why`
        exists for.
        """
        try:
            return await awaitable
        except httpx.HTTPError as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise LLMError(f"{self.label} could not be reached: {detail}") from exc

    def _unwrap(self, response: httpx.Response) -> dict:
        status = response.status_code
        if status in (401, 403):
            # Terminal. Retrying a dead key is how keys get rate-limited, and
            # `services.llm` flips the account to `needs_link` on this.
            raise NeedsLink(f"{self.label} rejected the API key"
                            f"{_because(response)}")
        if status == 429:
            raise RateLimited(f"{self.label} is rate-limiting us"
                              f"{_because(response)}")
        if status == 404:
            raise ModelUnavailable(
                f"{self.label} is not serving that model any more"
                f"{_because(response)}")
        if status == 400:
            # Also how an unsupported parameter arrives — `_generate` reads the
            # message to decide whether it can retry without it.
            raise Unsupported(f"{self.label} rejected the request"
                              f"{_because(response)}")
        if status >= 400:
            raise LLMError(f"{self.label} answered {status}{_because(response)}")
        try:
            return response.json()
        except ValueError as exc:
            raise LLMError(f"{self.label} returned a non-JSON body.") from exc


def _because(response: httpx.Response) -> str:
    """`: the provider's own words`, or nothing. Never raises."""
    try:
        error = (response.json() or {}).get("error")
    except ValueError:
        error = response.text[:200].strip()
    if isinstance(error, dict):
        error = error.get("message") or error.get("type")
    text = str(error or "").strip()
    return f": {text}" if text else ""
