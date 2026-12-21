"""
Which of these products did they mean? (#131)

Two shops ask the same question. Harris Teeter searches a catalogue and gets
UPCs; Amazon scrapes a search page and gets ASINs. Everything after that —
deciding which candidate satisfies what the label actually said, asking a model
to break the remaining tie, refusing an answer that was not on the menu, and not
paying for the same judgement twice — is identical, and was written once for
Kroger before Amazon needed it.

So it lives here, and both shops are callers. The alternative was a second
implementation that would drift, and the interesting parts of this are the ones
learned by getting them wrong in production:

* **`1% Milk 1gal` returned a 2% gallon.** The model was shown every candidate
  and picked one the label rejects. It now judges between the candidates that
  *satisfy* the label, when any do.
* **A menu of one is not a choice**, and costs a round trip to be told what we
  already knew.
* **The cache key includes the model.** It did not, and switching a household
  from a local model to Claude changed nothing at all: every label already
  seen kept replaying the old model's pick, and the new model was never called.
* **`satisfies` is generous on purpose.** Sizes are written a dozen ways
  (`1 gal`, `128 fl oz`, `1/2 gallon`) and a comparison that cannot read one
  must not turn a good match into a miss. The cost of a false negative is a
  household told their milk does not exist.

An option is a plain dict: `id`, `title`, and optionally `size`, `price` and
`note`. That is deliberately the intersection of what a catalogue row and a
scraped search result can both supply.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from ..llm.base import LLMTask
from . import llm

log = logging.getLogger("skylight_local")

#: Below this we keep the search's own answer. A model that is unsure is not
#: more informative than the ranking it would be overriding.
MIN_CONFIDENCE = 0.6

#: A per-item ceiling. The hand-off is a foreground request and a slow model
#: must not make it feel broken; the fallback is already correct.
CHOICE_TIMEOUT = 20.0

#: How many products the model is shown. Searching wide and judging wide are
#: different questions: a longer menu is a longer prompt, a slower answer and
#: more rope for a model that is not a careful reader.
MODEL_OPTIONS = 10

CHOICE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "confidence": {"type": "number"},
        "why": {"type": "string"},
    },
    "required": ["id", "confidence"],
}

#: `(scope, label, provider, model) -> id`. In-process and deliberately simple:
#: it is a cache, a deploy may drop it, and the only cost of a miss is one more
#: model call.
#:
#: **Not keyed by household**, on purpose: "which jar is `alfredo sauce
#: (bertoli brand)`" has the same answer for everyone shopping the same scope,
#: and the prompt carries nothing household-specific. Two families pay for that
#: judgement once between them.
_cache: dict[tuple[str, str, str, str], str] = {}
MAX_CACHE = 500

#: `1gal`, `12 ct`, `16oz`, `2 lb`, `1/2 gal`. Deliberately requires a unit: a
#: bare number is as likely to be part of the name ("7 Up") as a size.
_SIZE = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?(?:\s*/\s*\d+)?)\s*"
    r"(gal|gallons?|qt|quarts?|pt|pints?|l|liters?|ml|"
    r"oz|ounces?|lb|lbs|pounds?|g|kg|ct|count|pk|packs?)(?![\w])",
    re.IGNORECASE)

#: `1%`, `2 %`. The attribute most likely to be silently wrong: skim, 1% and 2%
#: milk are the same words in a different order as far as a search is concerned.
_PERCENT = re.compile(r"(?<![\w.])(\d{1,2}(?:\.\d)?)\s*%")

_UNIT_ALIAS = {
    "gallon": "gal", "gallons": "gal", "quart": "qt", "quarts": "qt",
    "pint": "pt", "pints": "pt", "liter": "l", "liters": "l",
    "ounce": "oz", "ounces": "oz", "pound": "lb", "pounds": "lb", "lbs": "lb",
    "count": "ct", "pack": "pk", "packs": "pk",
}


def measure(text: str) -> Optional[tuple[float, str]]:
    """The first size in a string, as a number and a canonical unit."""
    found = _SIZE.search(text or "")
    if not found:
        return None
    raw = found.group(1).replace(" ", "")
    try:
        amount = (float(raw.split("/")[0]) / float(raw.split("/")[1])
                  if "/" in raw else float(raw))
    except (ValueError, ZeroDivisionError):
        return None
    unit = found.group(2).lower()
    return amount, _UNIT_ALIAS.get(unit, unit)


def satisfies(label: str, option: dict) -> bool:
    """
    Whether an option has what the label actually asked for.

    Only *stated* attributes are checked, and only ones a shopper would call
    wrong rather than different: a percentage, and a size. A label naming
    neither is satisfied by anything, which is the common case and stays cheap.

    Unknown is satisfied, never refused — see the module docstring.
    """
    text = f"{option.get('title') or ''} {option.get('size') or ''}"

    wanted = _PERCENT.search(label or "")
    if wanted and wanted.group(1) not in {p.group(1)
                                          for p in _PERCENT.finditer(text)}:
        return False

    asked = measure(label or "")
    if asked is None:
        return True
    got = measure(option.get("size") or "") or measure(text)
    if got is None or got[1] != asked[1]:      # unreadable, or different units
        return True
    return abs(got[0] - asked[0]) < 0.01


def cache_key(label: str, scope: str, provider: str,
              model: str) -> tuple[str, str, str, str]:
    """
    Which judgement this is. **The model is part of the question** — see the
    module docstring on what happened when it was not.
    """
    return (scope, " ".join((label or "").lower().split()), provider, model)


def prompt_for(label: str, options: list[dict], what: str = "product") -> str:
    lines = [
        "A household wrote this on their shopping list:",
        f"    {label}",
        "",
        f"Choose the {what} they meant. Options:",
    ]
    for option in options:
        bits = "".join(f", {option[key]}" for key in ("size", "price", "note")
                       if option.get(key))
        lines.append(f"  id={option['id']}  {option['title']}{bits}")
    lines += [
        "",
        "Answer with the id of the best match, a confidence between 0 and 1, "
        "and a short reason.",
        "Prefer the brand, size or variety they named. If none of the options "
        "is plausibly what they meant, give your best guess a low confidence "
        "rather than inventing an id.",
    ]
    return "\n".join(lines)


async def choose(session: AsyncSession, household_id: int, label: str,
                 options: list[dict], *, scope: str,
                 what: str = "product") -> Optional[dict]:
    """
    Ask the bound model which candidate the household meant.

    Returns the chosen option annotated with `confidence`, `why` and
    `chosen_by`, or `None` to mean "no opinion — keep the search's answer".
    **Never raises**: every failure here is a fallback, not an error, because
    the caller already has an answer that works.
    """
    bound = await llm.resolve(session, household_id=household_id,
                              task=LLMTask.SHOPPING_MATCH)
    if bound is None:
        return None

    good = [o for o in options if satisfies(label, o)]
    menu = (good or options)[:MODEL_OPTIONS]
    if len(menu) < 2:
        # Nothing to judge. Saying so is cheaper than a round trip that can
        # only agree — but if the one thing left is the one thing that fits,
        # that is worth saying out loud.
        return ({**menu[0], "confidence": 1.0, "chosen_by": "catalogue",
                 "why": "the only one that fits"} if good and menu else None)

    key = cache_key(label, scope, bound.provider_name, bound.model)
    cached = _cache.get(key)
    if cached:
        for option in menu:
            # Checked against `menu`, not `options`: a choice cached before the
            # search improved could be one this label now rejects, and a cache
            # is not a reason to keep being wrong.
            if option.get("id") == cached:
                return {**option, "confidence": 1.0, "why": "seen before",
                        "chosen_by": "model"}

    try:
        completion = await llm.run(
            session, household_id=household_id, task=LLMTask.SHOPPING_MATCH,
            prompt=prompt_for(label, menu, what), schema=CHOICE_SCHEMA,
            timeout=CHOICE_TIMEOUT)
    except llm.LLMConfigError:
        return None
    except Exception as exc:                      # noqa: BLE001 — see the rules
        log.info("shopping match: model declined for %r: %s", label,
                 llm.why(exc))
        return None

    try:
        answer = json.loads(completion.text)
        chosen = str(answer["id"]).strip()
        confidence = float(answer.get("confidence") or 0)
    except (TypeError, ValueError, KeyError) as exc:
        log.info("shopping match: unreadable answer for %r: %s", label, exc)
        return None

    if confidence < MIN_CONFIDENCE:
        return None
    picked = next((o for o in menu if o.get("id") == chosen), None)
    if picked is None:
        # An id that was not on the menu. Treated as no opinion rather than
        # trusted: it is the one answer that could put something in the cart
        # that nobody offered.
        log.info("shopping match: model chose an unlisted id for %r", label)
        return None

    if len(_cache) < MAX_CACHE:
        _cache[key] = chosen
    return {**picked, "confidence": round(confidence, 2),
            "why": str(answer.get("why") or "")[:160], "chosen_by": "model"}
