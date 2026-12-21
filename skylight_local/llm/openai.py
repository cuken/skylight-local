"""
OpenAI (#130).

Everything about the request shaping is in `openai_compat.py`, which #128 shares.
What is here is the part that is specific to this vendor: where the API lives,
which of its models belong in a dropdown, and which of them can see.

## Why the model list is filtered

`GET /models` returns everything the account may call, which includes
embeddings, transcription, text-to-speech, image generation and moderation
models. None of them can hold a conversation, so every one of them in the
Settings dropdown is a way for somebody to bind Magic Import to a model that
answers with an audio file. Filtering is by *family prefix* rather than a
hard-coded allow list, so a new `gpt-5.7` shows up the day it exists without a
release here.

## Why capabilities are a table

The API reports none. A model entry is `{id, object, created, owned_by}` — no
modalities, no context length, nothing. So `sees()` answers from a curated list,
checked 2026-08-12 against developers.openai.com/api/docs/models, and defaults
to False: a wrong False hides one model from one dropdown, a wrong True offers
Magic Import a model that fails on every photo it is ever given.
"""
from __future__ import annotations

from .base import register
from .openai_compat import OpenAICompatProvider

#: Families that are not chat models. Matched as substrings of the id, because
#: the vendor puts the qualifier in the middle as often as at the front
#: (`gpt-4o-mini-tts`, `gpt-realtime-2.1`, `omni-moderation-latest`).
_NOT_CHAT = (
    "embedding",
    "-tts", "-audio", "realtime", "transcribe", "whisper",
    "image", "dall-e",
    "moderation",
    # The pre-chat completions line, still listed on long-lived accounts.
    "davinci", "babbage", "curie", "instruct",
    # Specialised security models; not general-purpose and not cheap to
    # discover by accident.
    "cyber", "daybreak",
)

#: Families that accept image input. See the module docstring for why this is a
#: list rather than something read off the API.
_SEES = ("gpt-5", "gpt-4o", "gpt-4.1", "chatgpt-4o")


class OpenAIProvider(OpenAICompatProvider):
    name = "openai"
    label = "ChatGPT (OpenAI)"
    default_base_url = "https://api.openai.com/v1"
    #: The current line answers 400 for `max_tokens`. See note 1 in
    #: `openai_compat`.
    token_limit_field = "max_completion_tokens"

    def offers(self, model_id: str) -> bool:
        lowered = model_id.lower()
        return not any(mark in lowered for mark in _NOT_CHAT)

    def sees(self, model_id: str) -> bool:
        lowered = model_id.lower()
        # `codex` models are excluded deliberately: they are the one part of the
        # `gpt-5` line whose image support this has not been able to confirm,
        # and the conservative answer costs a dropdown entry rather than a
        # feature that fails in front of a user.
        if "codex" in lowered:
            return False
        return any(lowered.startswith(prefix) for prefix in _SEES)


register(OpenAIProvider())
