"""
OpenCode Zen (#128) — one balance across many vendors.

Shares its request shaping with #130 through `openai_compat.py`, which is what
the issue expected. What the issue did not expect, and what checking the gateway
on 2026-08-12 turned up, is that **Zen is not uniformly OpenAI-compatible**. Its
own pricing table publishes a different endpoint per model family:

| family                       | endpoint                  |
|------------------------------|---------------------------|
| DeepSeek, GLM, MiniMax, Kimi | `/chat/completions`       |
| the free tier, Big Pickle    | `/chat/completions`       |
| Claude, Qwen                 | `/messages`  (Anthropic)  |
| GPT, Grok                    | `/responses` (OpenAI)     |
| Gemini                       | `/models/<id>` (Google)   |

`GET /zen/v1/models` lists all 61 in one flat OpenAI-shaped array and says
nothing about which is which — every entry is `{id, object, created, owned_by}`.
So this connector covers the `/chat/completions` half, and the other families are
**excluded from the dropdown** rather than offered and left to fail at the point
somebody uses them.

That is not a reduction of the issue so much as its actual subject: the reason
#128 exists is the models that are far cheaper than running locally, and those
are exactly the ones on `/chat/completions`. The issue already establishes that
Zen is *not* a cheaper route to Claude — it resells at list price — so reaching
Claude through here would buy nothing that #129 does not buy better. Reaching
Gemini or Grok through Zen would be new, and is not built.

**Excluding by family rather than allowing by family** is deliberate. An allow
list goes stale silently in the expensive direction: Zen adds a cheap model, and
it is invisible here until somebody edits a tuple. The exclusions are four
vendors whose own APIs are the reason they are elsewhere, and that set changes
far more slowly than the catalogue does.

## Vision

Nothing here reports capabilities, and the families that are certainly
vision-capable are the ones on the other endpoints. So `sees()` is False for
everything, which is #128's own note — "several Zen models are text-only, and
#127's capability filter is what stops one being bound to Magic Import" — landing
harder than it was written: through this connector, Magic Import offers nothing,
and shopping match and recipe import get a catalogue of very cheap models. Those
two are what wanted cheap and fast in the first place.
"""
from __future__ import annotations

from .base import register
from .openai_compat import OpenAICompatProvider

#: Families Zen serves on an endpoint this connector does not speak. Prefixes,
#: checked against `GET https://opencode.ai/zen/v1/models` on 2026-08-12.
_ELSEWHERE = ("claude-", "gpt-", "grok-", "gemini-", "qwen")


class OpenCodeZenProvider(OpenAICompatProvider):
    name = "opencode"
    label = "OpenCode Zen"
    default_base_url = "https://opencode.ai/zen/v1"
    #: The backends behind this gateway are not OpenAI's, and take the older
    #: field name. See note 1 in `openai_compat` — and note that `_generate`
    #: recovers anyway if a particular one disagrees.
    token_limit_field = "max_tokens"

    def offers(self, model_id: str) -> bool:
        lowered = model_id.lower()
        return not any(lowered.startswith(prefix) for prefix in _ELSEWHERE)

    def label_for(self, model_id: str) -> str:
        """
        Mark the free tier, because on a gateway that bills one balance it is
        the single fact most likely to change which model somebody picks.
        """
        if model_id.endswith("-free"):
            return f"{model_id} · free"
        return model_id


register(OpenCodeZenProvider())
