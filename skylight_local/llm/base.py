"""
The LLM-provider interface, and the registry the rest of the code talks to.

This is deliberately the same shape as `providers/base.py`: one Protocol, one
`REGISTRY`, implementations that register themselves on import, and a
`configured()` that returns *why not* rather than just *no*. That last one is
what lets Settings grey out a provider with a reason instead of offering a
control that fails once the user commits to it.

## Why an abstraction at all, when only one provider is implemented

Because three features want different things from a model, and they arrive at
different times:

* **Magic Import** (#14) — a photo of a school flyer becomes draft events. Needs
  vision, tolerates latency completely (it is a draft queue; nobody waits).
* **Shopping match** (#76) — `"pack of 10 colored markers"` becomes an ASIN out
  of a page of search results. Needs speed and cheapness far more than depth,
  and no vision at all.
* **Recipe import** (#64) — the JSON-LD path is deterministic and stays that
  way; a model is only the *fallback* for sites without it.

One global "which model" setting cannot serve those three, so the binding is
per task — see `LLMTask`. A household can run Magic Import on a local vision
model and shopping match on something small and fast, which is the arrangement
the numbers actually favour.

## Capability filtering, not a free-text model box

Every task declares what it needs (`LLMTask.needs_vision`), every model declares
what it has (`LLMModel.vision`), and the Settings dropdown only offers models
that satisfy the task. Binding a text-only model to Magic Import is then not a
runtime error somebody discovers from an empty draft queue three weeks later; it
is a choice the UI never offered.

## Credentials

`requires_credential` is False for the local provider and True for everything
hosted, and the link workflow has to tolerate both — a provider with no secret
still has a *base URL* that has to be stored and reachable. Secrets go through
`crypto.py` for the same reason calendar refresh tokens do: this database is
backed up regularly, so a plaintext key is not stored once,
it is stored in every snapshot from now on.
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol, runtime_checkable


# ---- errors -----------------------------------------------------------------

class LLMError(RuntimeError):
    """Anything the provider refused or could not answer. Retryable by default."""


class NeedsLink(LLMError):
    """
    No usable credential for this provider — never linked, or the key was
    revoked.

    **Not retryable**, and the parallel to `providers.base.NeedsReauth` is
    exact: the fix is a person re-linking in Settings, so retrying only burns
    quota and can get a key rate-limited. Callers flip the account to
    `needs_link` and stop.
    """


class ModelUnavailable(LLMError):
    """
    The bound model is not served any more — pulled from the local host, or
    retired upstream.

    Distinct from `NeedsLink` because the remedy is different and the UI should
    say which: "pick another model" versus "re-link the provider". A household
    whose `gemma4:12b` was deleted off the Ollama box should not be told their
    credentials are bad.
    """


class RateLimited(LLMError):
    """Provider said slow down. Retryable, but not immediately."""


class Truncated(LLMError):
    """
    The answer was cut off because the model ran out of context.

    Its own error class because the remedy is specific — a bigger window, or a
    smaller task — and because the symptom otherwise arrives as a JSON parse
    failure, which sends whoever debugs it after a model that "cannot produce
    JSON" rather than one that ran out of room.
    """


class Unsupported(LLMError):
    """
    The provider cannot do what the task requires — images to a text-only model,
    most often.

    Should be unreachable from the UI because of capability filtering, but a
    binding can outlive the model that satisfied it, so it is a real error and
    not an assertion.
    """


# ---- what a task needs ------------------------------------------------------

class LLMTask(enum.Enum):
    """
    A place a model gets used, and what it must be able to do there.

    The value is the stable key stored in `llm_bindings.task` and sent over the
    web API, so these strings are load-bearing — renaming one orphans every
    household's setting for that feature.
    """

    MAGIC_IMPORT = "magic_import"
    SHOPPING_MATCH = "shopping_match"
    RECIPE_IMPORT = "recipe_import"
    SIGNAL_INTENT = "signal_intent"

    @property
    def label(self) -> str:
        return {
            LLMTask.MAGIC_IMPORT: "Magic Import",
            LLMTask.SHOPPING_MATCH: "Shopping match",
            LLMTask.RECIPE_IMPORT: "Recipe import",
            LLMTask.SIGNAL_INTENT: "Signal questions",
        }[self]

    @property
    def needs_vision(self) -> bool:
        """Whether a bound model must accept images."""
        return self is LLMTask.MAGIC_IMPORT

    @property
    def max_output_tokens(self) -> Optional[int]:
        """
        How much room the answer needs, or None to leave it to the provider.

        A ceiling, not a target: nothing is billed for headroom that goes
        unused, and the only cost of asking for more is that a model which
        genuinely runs that long takes longer to answer. So this is set by what
        the *longest legitimate* answer looks like, not by the typical one.

        Magic Import is the only task where that number is large. A flyer is a
        page and answers in a thousand tokens, but a term calendar or a season
        schedule is forty to a hundred proposals, each carrying a summary, a
        quote and a dozen fields — and the connector default (8k on Anthropic,
        whatever a gateway feels like elsewhere) cuts that off mid-item. The
        household hit exactly that on a photographed school calendar: a
        `Truncated` batch with zero drafts on a document nothing was wrong
        with. A truncated answer is unrecoverable by construction — the JSON
        stops mid-string, and re-running the same request produces the same
        length — so the ceiling has to be right the first time.

        16k rather than the 128k the current line allows, because
        `llm/anthropic.py` is synchronous by design (see its module docstring
        on the Batch API): an answer that long has to stream to stay inside an
        HTTP timeout, and nothing here streams. 16k is roughly a hundred
        proposals — past any document a household photographs — and comfortably
        inside `settings.llm_timeout`. The moment a real document needs more
        than this, the fix is streaming, not a bigger number.

        The other tasks answer in a line and a paragraph. They stay None so
        the provider's own default applies, rather than inventing a limit for
        answers that were never near one.

        `SIGNAL_INTENT` answers with one small object, so it does not need much
        -- but "not much" is not the same as "the size of the answer", and the
        first version of this got that wrong. It was set to 128 on the
        reasoning that the JSON is about forty tokens, and **every question
        failed**: Anthropic expresses a schema as a tool call whose properties
        are all required, so the model has six fields and the call's own
        overhead to emit, and it ran out of room mid-answer. `Truncated` then
        surfaced as "I could not understand that" (2026-08-25).

        Which is the whole point of the paragraph above: this is a ceiling, not
        a target, and headroom is free. 1024 is far past any legitimate answer
        and far under anything that could run away.
        """
        if self is LLMTask.MAGIC_IMPORT:
            return 16384
        if self is LLMTask.SIGNAL_INTENT:
            return 1024
        return None

    @property
    def description(self) -> str:
        return {
            LLMTask.MAGIC_IMPORT:
                "Reads a photo, email or page and proposes draft events for "
                "review. Needs a model that accepts images.",
            LLMTask.SHOPPING_MATCH:
                "Picks the best matching product for a list item. Favours a "
                "small, fast model over a deep one.",
            LLMTask.RECIPE_IMPORT:
                "Fallback for recipe pages that publish no schema.org data. "
                "Sites with JSON-LD never reach a model.",
            LLMTask.SIGNAL_INTENT:
                "Works out which question the Signal bot was asked. Sees only "
                "the message — never the household's data — and answers with a "
                "few words of JSON. The smallest, cheapest model will do.",
        }[self]


def task_from(value: str) -> Optional[LLMTask]:
    """Parse a wire value into a task, or None. Never raises on user input."""
    try:
        return LLMTask((value or "").strip().lower())
    except ValueError:
        return None


# ---- value objects ----------------------------------------------------------

@dataclass(frozen=True)
class LLMModel:
    """
    One model a provider is offering right now.

    Capabilities are reported by the provider rather than inferred from the
    name. `qwen3-vl` reads as a vision model to a human and `muse-glimmer` does
    not, yet both accept images — pattern-matching on names would have got that
    backwards, and the Settings dropdown would have hidden a model that works.
    """
    id: str
    label: str
    vision: bool = False
    tools: bool = False
    context: Optional[int] = None
    #: The model's own ceiling on one answer, when the provider reports it.
    #: Read rather than assumed for the same reason `vision` is: the number
    #: differs by an order of magnitude across a single vendor's line, and
    #: asking for more than a model allows is a 400 rather than a clamp.
    max_output: Optional[int] = None
    #: Bytes on disk / parameter count, when the provider volunteers it. Shown
    #: in the dropdown because on a 12 GB card the size *is* the deciding fact.
    size: Optional[int] = None

    def satisfies(self, task: LLMTask) -> bool:
        return self.vision or not task.needs_vision


@dataclass
class Completion:
    """One answer, plus what it cost."""
    text: str
    model: str
    provider: str
    input_tokens: int = 0
    output_tokens: int = 0
    duration_ms: int = 0
    #: True when the payload was recovered from a reasoning channel rather than
    #: the ordinary one. Not an error — see the note in `llm/ollama.py` — but
    #: worth surfacing, because a provider that starts doing this silently is
    #: how an integration breaks without any exception being raised.
    from_reasoning: bool = False


@dataclass
class Credential:
    """
    What a provider needs to talk to its backend.

    Both halves are optional and that is the point: the local provider has a
    `base_url` and no `api_key`, hosted providers are usually the reverse, and
    a self-hosted gateway is both. A shape that assumed a key would have made
    the local provider a special case in every call site.
    """
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)


# ---- the interface ----------------------------------------------------------

@runtime_checkable
class LLMProvider(Protocol):
    """
    One model backend.

    Implementations are stateless singletons in `REGISTRY`; every method takes
    the credential it needs rather than holding one, so nothing here caches a
    household's key across requests.
    """

    name: str
    label: str
    #: False only for backends reachable without a secret — i.e. the local one.
    requires_credential: bool
    #: Designed but not built. Every current provider is built, so this is
    #: False everywhere today — it is kept because the UI still renders on it,
    #: and a provider that is *announced* before it works (greyed out, with
    #: `configured()` as the reason) is how the multi-provider path stayed
    #: exercised while exactly one provider was real. The next one will want
    #: the same; `git log skylight_local/llm/stubs.py` is the pattern.
    planned: bool

    def configured(self) -> Optional[str]:
        """None when usable; otherwise why not, phrased for whoever fixes it."""

    async def list_models(self, *, credential: Credential) -> list[LLMModel]:
        """
        What this backend is serving, for the Settings dropdown.

        Queried live rather than hard-coded: the whole point of the local
        provider is that the household controls which models exist, and a
        baked-in list would go stale the first time somebody runs `ollama pull`.
        """

    async def warm(self, *, credential: Credential, model: str,
                   timeout: float = 120.0) -> None:
        """
        Make the next `complete` fast, if this backend has a slow first call.

        Optional: a hosted provider has no cold start and implements this as a
        no-op, which is why callers reach it through `services.llm.warm` rather
        than requiring it here. Never required for correctness — a backend that
        does nothing at all still answers.
        """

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
        One turn. `schema` is a JSON Schema the answer must conform to.

        Providers enforce the schema however they can — grammar-constrained
        decoding locally, a response-format parameter upstream, a forced tool
        call — and callers get the same guarantee either way: `Completion.text`
        parses as JSON matching `schema`, or an `LLMError` was raised.

        `system` is the part of the instruction that does **not** vary between
        calls, separated from `prompt` rather than concatenated into it. Two
        things need that split and neither can reconstruct it afterwards:
        caching, which is a prefix match and so only pays when the stable half
        comes first (#129), and the models that weight a system instruction
        differently from the same words in a user turn. A provider with no
        notion of a system role is free to prepend it — the caller's contract
        is that both halves are read, not that they arrive separately.
        """


# ---- schemas ----------------------------------------------------------------

def strict_schema(schema: Any) -> Any:
    """
    A schema a strict-mode API will accept: every property required, and no
    object left open.

    Lives here because two connectors need exactly this and for exactly the
    same reason — OpenAI's `strict: true` and Anthropic's `strict: true` both
    *reject* a schema with optional properties or an unclosed object, so it is
    one API precondition rather than two workarounds.

    Not to be confused with `llm/ollama.py`'s function of the same name, which
    does only the `required` half. That one exists because constrained decoding
    silently *drops* optional keys — a workaround for a decoder, not a
    precondition of a wire format — and closing the object there would be
    inventing a rule the local host never asked for.

    Pure and total: anything that is not an object schema comes back untouched,
    so it is safe to apply to whatever a caller hands us.
    """
    if isinstance(schema, list):
        return [strict_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema

    out = {k: strict_schema(v) for k, v in schema.items()}
    props = out.get("properties")
    if isinstance(props, dict) and props:
        out["required"] = sorted(props.keys())
        out["additionalProperties"] = False
    return out


#: provider name -> implementation. Populated at import of each provider module;
#: `get()` is the only supported way in, so a typo is an error rather than a
#: silently absent integration.
REGISTRY: dict[str, LLMProvider] = {}


def register(provider: LLMProvider) -> LLMProvider:
    REGISTRY[provider.name] = provider
    return provider


def get(name: Optional[str]) -> Optional[LLMProvider]:
    return REGISTRY.get((name or "").strip().lower())


def available() -> list[str]:
    """Names of providers that could actually be used right now."""
    return sorted(n for n, p in REGISTRY.items() if p.configured() is None)
