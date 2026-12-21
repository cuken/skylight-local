"""
The local provider: an Ollama host on the LAN.

Everything here was verified against a real host (RTX 3060, 12 GB, Ollama
0.32.9) rather than read off the API docs, because three of its behaviours are
not documented and each one produces a *plausible wrong answer* rather than an
error:

1. **Reasoning models answer in `thinking`, not `response`.** `qwen3-vl:8b`
   returns `response: ""` with the JSON sitting in `thinking`, and it does this
   even when the request sets `think: false` — the flag is accepted and
   ignored. Read naively you get an empty string, which looks exactly like a
   model that failed, so we fall back and record that we did
   (`Completion.from_reasoning`).

2. **Constrained decoding drops properties that are not `required`.** A schema
   with an optional `location` does not make the model choose null — the key
   never appears at all. This cost a benchmark run its entire `location` column
   and read as "both models ignore locations". `strict_schema()` below closes
   it, and every schema sent from here goes through it.

3. **Some models keep generating after the closing brace.** `muse-glimmer:30b`
   reliably appends a few bytes of trailing text, so `json.loads` raises
   `Extra data` on output that is otherwise perfect. We decode the first
   complete value and ignore the tail.

4. **The context window counts the image, and overflowing it truncates
   silently.** Ollama's default window is small; a photo plus a multi-item
   extraction runs off the end of it and the answer simply stops mid-token —
   `qwen3-vl:8b` produced 6,967 valid characters and then ended inside a
   string. That surfaces as "Unterminated string", which reads as a model that
   cannot produce JSON rather than one that ran out of room, so `num_ctx` is
   set explicitly and `done_reason == "length"` is raised as `Truncated`.

   A bigger window is not always the answer, which is why `Truncated` says so.
   The same model on the same flyer truncated again at 32k, having spent 31,371
   tokens reasoning: a thinking model fills whatever room it is given, so past
   some point the fix is a different model rather than a larger one. This is
   why `services/magic_import.py` is developed against `gemma4:12b`, which
   answers the same prompt in ~36 seconds without a reasoning preamble.

None of the four is a reason to avoid the local provider — measured accuracy
on flyer extraction was 91–100% — but all three are reasons to keep this module
the only place that talks to Ollama's wire format.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from typing import Any, Optional

import httpx

from ..config import settings
from .base import (Completion, Credential, LLMError, LLMModel, ModelUnavailable,
                   Truncated, Unsupported, register)

log = logging.getLogger("skylight_local")

#: Ollama reports capabilities per model; these are the ones we care about.
_VISION_CAPS = {"vision"}
_TOOL_CAPS = {"tools"}


def strict_schema(schema: Any) -> Any:
    """
    Make every declared property `required`, recursively.

    See note 2 in the module docstring. Nullability is expressed by the property
    *type* (`["string", "null"]`), never by absence from `required`, because
    absence means the model may omit the key entirely and it will.

    Pure and total: anything that is not an object schema comes back untouched,
    so this is safe to apply to whatever a caller hands us.
    """
    if isinstance(schema, list):
        return [strict_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema

    out = {k: strict_schema(v) for k, v in schema.items()}
    props = out.get("properties")
    if isinstance(props, dict) and props:
        out["required"] = sorted(props.keys())
    return out


def first_json(text: str) -> Any:
    """
    Decode the first complete JSON value and ignore whatever trails it.

    See note 3. `json.loads` is strict about trailing data, which turns a
    perfectly good extraction into a parse error.
    """
    return json.JSONDecoder().raw_decode(text.lstrip())[0]


class OllamaProvider:
    name = "local"
    label = "Local (Ollama)"
    requires_credential = False
    planned = False

    def base_url(self, credential: Credential) -> str:
        """
        Per-household URL wins over the deployment default.

        The default exists so a fresh install with an Ollama box on the LAN
        works without anybody visiting Settings; the override exists because
        the URL is the one thing about this provider that genuinely varies.
        """
        return (credential.base_url or settings.ollama_url or "").rstrip("/")

    def configured(self) -> Optional[str]:
        if not settings.ollama_url:
            return ("No local model host configured. Set SKYLIGHT_OLLAMA_URL, "
                    "or enter one in Settings.")
        return None

    # -- reading ------------------------------------------------------------

    async def list_models(self, *, credential: Credential) -> list[LLMModel]:
        url = self.base_url(credential)
        if not url:
            raise LLMError("No local model host configured.")
        payload = await self._get(f"{url}/api/tags", timeout=15.0)
        out: list[LLMModel] = []
        for row in payload.get("models") or []:
            name = row.get("model") or row.get("name")
            if not name:
                continue
            caps = set(row.get("capabilities") or [])
            details = row.get("details") or {}
            out.append(LLMModel(
                id=name,
                label=name,
                # `capabilities` is authoritative when present. When it is not,
                # we say False rather than guessing from the name: a wrong True
                # sends images to a model that cannot take them and fails at
                # request time, while a wrong False merely hides a model from
                # one dropdown, and the user can still see it in the list.
                vision=bool(caps & _VISION_CAPS),
                tools=bool(caps & _TOOL_CAPS),
                context=row.get("context_length") or details.get("context_length"),
                size=row.get("size"),
            ))
        return sorted(out, key=lambda m: m.id)

    # -- loading ------------------------------------------------------------

    async def warm(self, *, credential: Credential, model: str,
                   timeout: float = 120.0) -> None:
        """
        Load a model into memory without generating anything.

        Ollama treats a request with an empty prompt as exactly this, which is
        why the trick is a bare `/api/generate` rather than a throwaway
        question: no tokens are produced, so nothing has to be parsed or paid
        for, and the call returns as soon as the weights are resident.

        Callers use it to move the cold load *out* of a per-item budget. See
        `services/kroger.py`: a shopping run has a tight per-item timeout, and
        without this the first items of every run quietly fall back.

        Raises like any other call — the caller decides whether a failure to
        warm matters, and for every current caller it does not.
        """
        url = self.base_url(credential)
        if not url:
            raise LLMError("No local model host configured.")
        await self._post(f"{url}/api/generate",
                         {"model": model, "prompt": "",
                          "keep_alive": settings.llm_keep_alive},
                         timeout=timeout)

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
        url = self.base_url(credential)
        if not url:
            raise LLMError("No local model host configured.")

        # `num_ctx` has to be set explicitly and generously. Ollama's default
        # window is small, and it counts the *image* as well as the prompt and
        # the answer. A photo plus a multi-item extraction goes past it easily,
        # and the failure is silent truncation mid-token rather than an error —
        # observed with `qwen3-vl:8b` producing 6,967 valid characters and then
        # stopping inside a string.
        options: dict[str, Any] = {"temperature": temperature,
                                   "num_ctx": settings.llm_num_ctx}
        if max_tokens:
            options["num_predict"] = max_tokens

        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": options,
            # Keep the weights resident afterwards. Ollama's default is 5
            # minutes, which expires between one use of a feature and the next
            # and makes every run pay a cold load. See `llm_keep_alive`.
            "keep_alive": settings.llm_keep_alive,
            # Asked for, but not relied on — see note 1. The fallback below is
            # what actually makes reasoning models work.
            "think": False,
        }
        # Ollama has a first-class `system` field on /api/generate, so the
        # split survives the wire rather than being flattened into the prompt.
        if system:
            body["system"] = system
        if images:
            body["images"] = [base64.b64encode(b).decode() for b in images]
        if schema:
            body["format"] = strict_schema(schema)

        started = time.monotonic()
        data = await self._post(f"{url}/api/generate", body, timeout=timeout)
        elapsed_ms = int((time.monotonic() - started) * 1000)

        text = (data.get("response") or "").strip()
        from_reasoning = False
        if not text:
            text = (data.get("thinking") or "").strip()
            from_reasoning = bool(text)
            if from_reasoning:
                log.debug("ollama: recovered payload from `thinking` for %s", model)

        if not text:
            raise LLMError(
                f"{model} returned nothing. It may not accept this input — "
                f"check the model still exists on the host.")

        # Truncation is reported here, not left to the JSON parser. A cut-off
        # answer fails with "Unterminated string", which reads as a model that
        # cannot produce JSON — sending whoever debugs it after the wrong
        # problem entirely. The remedy is a bigger window or a smaller task,
        # and neither is guessable from a parse error.
        if data.get("done_reason") == "length":
            raise Truncated(
                f"{model} ran out of room after {data.get('eval_count', 0)} "
                f"tokens and its answer is incomplete. Raising "
                f"SKYLIGHT_LLM_NUM_CTX (currently {settings.llm_num_ctx}) may "
                f"help — but a reasoning model will fill whatever room it is "
                f"given, so if this repeats at a larger window, the fix is a "
                f"different model rather than a bigger one.")

        if schema:
            # Normalise here so callers never see provider-specific slop. A
            # caller that has to know about trailing bytes is a caller coupled
            # to Ollama.
            try:
                text = json.dumps(first_json(text))
            except ValueError as exc:
                raise LLMError(
                    f"{model} did not return usable JSON: {exc}") from exc

        return Completion(
            text=text,
            model=model,
            provider=self.name,
            input_tokens=int(data.get("prompt_eval_count") or 0),
            output_tokens=int(data.get("eval_count") or 0),
            duration_ms=elapsed_ms,
            from_reasoning=from_reasoning,
        )

    # -- transport ----------------------------------------------------------
    #
    # Kept private and tiny so tests can drive the provider by patching these
    # two, rather than standing up an HTTP server or reaching the real host.

    async def _get(self, url: str, *, timeout: float) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return self._unwrap(await client.get(url))

    async def _post(self, url: str, body: dict, *, timeout: float) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as client:
            return self._unwrap(await client.post(url, json=body))

    @staticmethod
    def _unwrap(response: httpx.Response) -> dict:
        if response.status_code == 404:
            # Ollama answers 404 both for "no such model" and "no such route".
            # The message distinguishes them and is worth passing through,
            # because "pull the model" and "wrong URL" are different fixes.
            raise ModelUnavailable(_detail(response) or "Model not found on the local host.")
        if response.status_code == 400:
            raise Unsupported(_detail(response) or "The local host rejected that request.")
        if response.status_code >= 400:
            raise LLMError(f"Local model host answered {response.status_code}: "
                           f"{_detail(response) or response.reason_phrase}")
        try:
            return response.json()
        except ValueError as exc:
            raise LLMError("Local model host returned a non-JSON body.") from exc


def _detail(response: httpx.Response) -> str:
    try:
        return str((response.json() or {}).get("error") or "").strip()
    except ValueError:
        return response.text[:200].strip()


register(OllamaProvider())
