"""
Keeping model prices current without anybody remembering to (#170).

The first version of the usage page carried a hand-written price table, and it
was already wrong: `claude-opus-4-5` costs $5/$25, and a `claude-opus-4` prefix
rule was charging it the older family's $15/$75 — threefold, silently, from a
rule that had been correct when it was written. That is not a mistake to fix
once; it is the shape of the problem. A vendor changes a price, or ships a
cheaper model into an existing family, and a table in the repository keeps
reporting yesterday's number with total confidence.

So rates are **refreshed from a published table** and stored per exact model id.

## Why this source

`model_prices_and_context_window.json` is what LiteLLM maintains for its own
cost tracking: one machine-readable file, ~3,000 models, keyed by the same ids
the vendors' APIs return — `claude-haiku-4-5-20251001` is a key, not something
to be pattern-matched into one. Checked against Anthropic's published pricing
on 2026-08-13 and correct for every model bound here.

The alternative was scraping vendors' pricing pages, which are HTML written for
people, or asking the providers — none of `/v1/models`, Zen's model list or
OpenAI's expose a price at all. That was checked before this was built.

## Why it still falls back to code

A third party's file, fetched over the network, cannot be the only thing
standing between usage and a number. `BUILTIN` seeds a fresh install and
answers when the fetch fails, and a refresh only ever *adds* to what is known.
Rates carry where they came from, so a suspicious figure can be traced to
either the file or the fallback rather than argued about.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import LLMRate, _now

log = logging.getLogger("skylight_local")

SOURCE_URL = ("https://raw.githubusercontent.com/BerriAI/litellm/main/"
              "model_prices_and_context_window.json")
SOURCE_NAME = "litellm"

#: Refreshed when the newest rate is older than this. Prices change rarely and
#: a day late costs a rounding error, so this is deliberately unhurried.
MAX_AGE = dt.timedelta(days=1)

FETCH_TIMEOUT = 30.0
#: The file is ~1.7 MB and grows slowly. Well clear, and not unbounded.
MAX_BYTES = 16 * 1024 * 1024

#: Their provider names -> ours. Anything else in the file is skipped, which is
#: most of it: this is a household's usage page, not a price comparison site.
PROVIDERS = {"anthropic": "anthropic", "openai": "openai"}

#: Enough to cost the models this app can actually bind, when the network is
#: not available — a fresh install, or an outage. USD per million tokens,
#: `(input, output)`, verified against the source 2026-08-13.
BUILTIN: dict[tuple[str, str], tuple[float, float]] = {
    ("anthropic", "claude-haiku-4-5"): (1.0, 5.0),
    ("anthropic", "claude-sonnet-4-6"): (3.0, 15.0),
    ("anthropic", "claude-sonnet-4-5"): (3.0, 15.0),
    ("anthropic", "claude-opus-4-5"): (5.0, 25.0),
    ("anthropic", "claude-opus-4-1"): (15.0, 75.0),
    ("openai", "gpt-5"): (1.25, 10.0),
    ("openai", "gpt-4o"): (2.50, 10.0),
    ("openai", "gpt-4o-mini"): (0.15, 0.60),
}

#: The household's own hardware. Zero is the honest number for a *bill*, and
#: the reason time is reported beside cost everywhere on the usage page.
FREE_PROVIDERS = frozenset({"local"})

#: Zen resells Claude at Anthropic's list price (see `llm/opencode.py`), so its
#: Claude models are priced from Anthropic's rows rather than duplicated.
ALIASES = {"opencode": "anthropic"}


async def known(session: AsyncSession) -> dict[tuple[str, str], LLMRate]:
    rows = (await session.execute(select(LLMRate))).scalars()
    return {(row.provider, row.model): row for row in rows}


def _match(rates: dict[tuple[str, str], LLMRate], provider: str,
           model: str) -> Optional[LLMRate]:
    """
    Exact id first, then the longest prefix that is a known model.

    Longest wins because that is exactly what the bug was: `claude-opus-4-5`
    must not be answered by `claude-opus-4`. A dated id still finds its family,
    which is the case this is for.
    """
    provider = ALIASES.get(provider, provider)
    exact = rates.get((provider, model))
    if exact is not None:
        return exact

    best: Optional[LLMRate] = None
    for (known_provider, known_model), row in rates.items():
        if known_provider != provider or not model.startswith(known_model):
            continue
        if best is None or len(known_model) > len(best.model):
            best = row
    return best


def cost_of(rates: dict[tuple[str, str], LLMRate], provider: str, model: str,
            input_tokens: int, output_tokens: int) -> Optional[float]:
    """Estimated USD, or None when nothing here can price this model."""
    if provider in FREE_PROVIDERS:
        return 0.0
    row = _match(rates, provider, model)
    if row is None:
        return None
    return (input_tokens * row.input_per_million
            + output_tokens * row.output_per_million) / 1_000_000


def as_of(rates: dict[tuple[str, str], LLMRate]) -> Optional[dt.datetime]:
    """When the rates were last refreshed, so the page can admit to being old."""
    stamps = [row.fetched_at for row in rates.values() if row.fetched_at]
    return max(stamps) if stamps else None


async def seed(session: AsyncSession) -> int:
    """Put the built-in rates in, for anything not already known."""
    rates = await known(session)
    added = 0
    for (provider, model), (into, out) in BUILTIN.items():
        if (provider, model) in rates:
            continue
        session.add(LLMRate(provider=provider, model=model,
                            input_per_million=into, output_per_million=out,
                            source="builtin"))
        added += 1
    return added


async def refresh(session: AsyncSession, *, force: bool = False) -> dict:
    """
    Pull the published table, if it has been a while.

    Returns what happened rather than raising: this runs behind a page load,
    and a page that fails because a price list was unreachable would be a worse
    page than one showing slightly old prices and saying so.
    """
    await seed(session)
    rates = await known(session)

    # Freshness counts only rows that came from the *source*. Seeding writes
    # built-in rows stamped now, and treating those as fresh would mean a new
    # install never fetched at all for its first day — the fallback suppressing
    # the thing it is a fallback for.
    fetched = {key: row for key, row in rates.items()
               if row.source == SOURCE_NAME}
    newest = as_of(fetched)
    fresh = newest is not None and _aware(newest) > _now() - MAX_AGE
    if fresh and not force:
        return {"fetched": False, "reason": "still fresh", "as_of": newest}

    try:
        payload = await _download()
    except Exception as exc:                       # noqa: BLE001 — reported
        log.info("llm rates: could not refresh from %s: %s", SOURCE_NAME, exc)
        return {"fetched": False, "reason": str(exc)[:200], "as_of": newest}

    changed = 0
    for model, entry in payload.items():
        if not isinstance(entry, dict):
            continue
        provider = PROVIDERS.get(entry.get("litellm_provider") or "")
        into, out = (entry.get("input_cost_per_token"),
                     entry.get("output_cost_per_token"))
        if provider is None or into is None or out is None:
            continue
        # Their ids are sometimes qualified (`vertex_ai/claude-...`); ours never
        # are, and a qualified row would only ever match a prefix we do not use.
        if "/" in model:
            continue

        row = rates.get((provider, model))
        into, out = round(into * 1_000_000, 6), round(out * 1_000_000, 6)
        if row is None:
            session.add(LLMRate(provider=provider, model=model,
                                input_per_million=into, output_per_million=out,
                                source=SOURCE_NAME))
            changed += 1
        elif (row.input_per_million, row.output_per_million) != (into, out) \
                or row.source != SOURCE_NAME:
            row.input_per_million, row.output_per_million = into, out
            row.source, row.fetched_at = SOURCE_NAME, _now()
            changed += 1
        else:
            row.fetched_at = _now()                # still current, still checked

    return {"fetched": True, "changed": changed, "as_of": _now()}


async def _download() -> dict:
    import httpx

    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT,
                                 follow_redirects=True) as client:
        response = await client.get(SOURCE_URL)
        response.raise_for_status()
        if len(response.content) > MAX_BYTES:
            raise ValueError("price list is implausibly large")
        return response.json()


def _aware(value: dt.datetime) -> dt.datetime:
    """SQLite hands back naive datetimes; `_now()` is aware."""
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
