"""
Working out which question the Signal bot was asked (#290).

The bot answers four questions -- what is coming up, what is on a list, what
chores are outstanding, what meals are planned -- and this module decides which
one was asked. It does **not** answer them; `signal_queries` does that, from the
database.

## Why that split is the whole design

A chat bot in front of a household's data is one careless step away from being a
general-purpose model with the calendar in its context window, billed per
message. The split is what stops that:

* The model sees **the message and nothing else**. Not the calendar, not the
  lists, not the chores. It cannot summarise data it was never given, and a
  prompt-injection in somebody's shopping list has nothing to inject into.
* It answers with an **object of three short fields**, capped at 128 output
  tokens (`LLMTask.SIGNAL_INTENT.max_output_tokens`). There is no room for
  prose even if it wanted to write some.
* Everything the household actually reads is rendered by ordinary Python from
  ordinary queries, so the numbers are right by construction rather than by the
  model's good intentions.

Cost per question is therefore a fixed, tiny prompt plus a handful of output
tokens, on the cheapest model available -- and **most questions never reach a
model at all**, because `deterministic` below catches the common phrasings for
free.

## Why not deterministic all the way

It nearly is. The problem is the tail: "what have we got on this week", "anything
left for Sam to do", "what are we eating Thursday". Writing patterns for those
is a losing game, and getting it wrong is worse than it sounds -- an
unrecognised question falls through to Magic Import and gets *extracted as a
document*, so "what's for dinner" becomes a proposed event called "what's for
dinner". A cheap classifier is a better answer than a growing pile of regexes.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from ..llm.base import LLMTask
from . import llm as llm_service

log = logging.getLogger("skylight_local")

#: What the bot can be asked. `none` is load-bearing: it is how the classifier
#: says "this is not a question", which sends the message on to Magic Import.
#:
#: `events` and `next` are deliberately separate. "What's on this weekend" is a
#: *window* -- everything between two dates. "When does swim class start again"
#: is a *search* -- the next thing matching a description, however far out that
#: is. Same table, opposite shapes: one is bounded by time and unbounded in
#: what it returns, the other the reverse.
ACTIONS = ("events", "next", "list", "chores", "meals", "help", "none")

#: Ceiling on a window, whatever anybody asks for. A question is about the near
#: future; "the next 400 days" is a way to make the bot render the whole
#: calendar into a chat message.
MAX_DAYS = 62
DEFAULT_DAYS = 7

#: How far ahead `next` will look. Much further, because that is the point of
#: it -- a class that resumes in September is the question, not an edge case.
#: Bounded all the same: an unmatched search should end, not walk forever.
SEARCH_DAYS = 400


@dataclass(frozen=True)
class Intent:
    action: str
    days: int = DEFAULT_DAYS
    #: Which list, when they named one ("the grocery list", "Target").
    list_name: Optional[str] = None
    #: An explicit window, when they asked for one ("this weekend", "Friday").
    #: Dates rather than a duration: "this weekend" is days 4-6 on a Tuesday
    #: and days 1-2 on a Friday, and a duration cannot say that.
    start: Optional[dt.date] = None
    end: Optional[dt.date] = None
    #: What they are looking for, for `next`. Matched against event summaries
    #: in Python -- the model never sees the calendar.
    match: Optional[str] = None
    #: Whose, when they named somebody. A **soft** filter: applied when it
    #: resolves to one of the household's profiles and ignored when it does
    #: not, because a name we do not recognise should narrow nothing rather
    #: than return nothing.
    who: Optional[str] = None
    #: True when this was matched without spending anything.
    free: bool = False
    #: False when there was no model to classify with. Distinguishes "we asked
    #: and it is not a question" from "we could not ask", which need different
    #: things said about them.
    configured: bool = True
    #: Set when classification was attempted and blew up. Same reasoning: a
    #: household told "I didn't understand" when the truth is "the model errored"
    #: will rephrase the question for ever and never get anywhere.
    error: Optional[str] = None


SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "start": {"type": ["string", "null"]},
        "end": {"type": ["string", "null"]},
        "match": {"type": ["string", "null"]},
        "who": {"type": ["string", "null"]},
        "list_name": {"type": ["string", "null"]},
    },
}

SYSTEM = """Classify one message sent to a family assistant. Answer with JSON only.

action:
  events   what is on between two dates -- the schedule, the calendar, plans.
           Use this when they ask about a PERIOD ("this weekend", "this week"),
           even when they also name a person or an activity: "what days is
           Casey on shift this week" is events, with who and match set.
  next     when is the next particular thing, with no period named ("when is
           swim class", "when does it start up again").
  list     what is on a shopping or to-do list
  chores   what tasks or chores are outstanding
  meals    what is planned to eat
  help     what can you do
  none     ANYTHING ELSE -- a statement, a document, something to add, an
           instruction, a correction. If it is not one of the questions above,
           it is none.

start, end: the dates they asked about, as YYYY-MM-DD. "tonight" is today to
            today. "this weekend" is the coming Saturday to Sunday. "next week"
            is the following Monday to Sunday. Null if they did not say.
match:      the activity in one or two words -- "swim", "dance", "haircut",
            "shift". Leave out possessives and filler. Set it for `next`, and
            for `events` when they named a particular thing.
who:        the person they named, if any. Null otherwise.
list_name:  the list they named, if any. Null otherwise.

Only classify. Never answer the question -- you do not have the data, and
something else does the answering."""

#: Today, given to the model so it can turn "this weekend" into dates. This is
#: the one volatile byte in the prompt. It would break prefix caching if there
#: were any to break -- there is not, at this size, so it costs nothing. See
#: the note on caching in `magic_import.SYSTEM_PROMPT` for the threshold.
TODAY_LINE = "Today is {today}, a {weekday}."


# ---------------------------------------------------------------------------
# the free path
# ---------------------------------------------------------------------------

#: Words that carry no meaning for this decision. Stripped before matching so
#: "what's on the calendar?" and "calendar" take the same path.
_FILLER = frozenset("""
    a an the my our we us i is are s whats what what's on for do does have has
    got any left show me tell get please there this that of to in
""".split())

_SUBJECTS = {
    "events": ("calendar", "schedule", "events", "event", "agenda", "upcoming"),
    "chores": ("chores", "chore", "tasks", "task"),
    "meals": ("meals", "meal", "dinner", "dinners", "menu"),
    "list": ("list", "lists", "groceries", "grocery", "shopping"),
    "help": ("help", "commands"),
}

#: Longest message the free path will consider. A question is short; anything
#: longer is a document, and guessing at it is how "what's for dinner" ends up
#: as a proposed calendar event.
_MAX_WORDS = 6

#: Openers that make a message a question, whatever else is in it.
_INTERROGATIVE = ("what", "whats", "what's", "when", "whens", "when's", "where",
                  "who", "whose", "which", "why", "how", "is", "are", "was",
                  "were", "do", "does", "did", "can", "could", "will", "would",
                  "should", "any", "anything", "have", "has", "am")


def looks_like_a_question(body: str) -> bool:
    """
    Whether this is a question, regardless of whether we understood it.

    Deliberately generous, and used only to decide what to do when
    classification comes back `none`. The alternative to knowing this is bad:
    everything downstream treats the message as a *document*, so an
    unrecognised question does not fail -- it gets extracted. "When is Labor
    Day?" became a proposed calendar event called "Labor Day" (observed
    2026-08-25), and "What time is Riley's haircut this week?" went the same
    way.

    A question mark, or an opening word no statement starts with. Somebody
    dictating a note to add rarely does either.
    """
    text = (body or "").strip()
    if not text:
        return False
    if text.endswith("?"):
        return True
    first = re.findall(r"[a-z']+", text.lower())
    return bool(first) and first[0] in _INTERROGATIVE


def deterministic(body: str) -> Optional[Intent]:
    """
    Match the obvious phrasings without spending anything.

    Anchored on the **whole** message, not a substring. That is the property
    that keeps "add milk to the grocery list" out of here: it contains "list",
    but it also contains words that are neither filler nor a subject, so it
    falls through to the classifier and from there to Magic Import. A substring
    match on "list" would have answered it with the shopping list and thrown
    the milk away.
    """
    words = [w for w in re.findall(r"[a-z']+", (body or "").lower())]
    if not words or len(words) > _MAX_WORDS:
        return None

    found = None
    for word in words:
        for action, subjects in _SUBJECTS.items():
            if word in subjects:
                if found and found != action:
                    return None            # two subjects: let the model decide
                found = action
                break
        else:
            if word not in _FILLER:
                return None                # a word we do not recognise
    if found is None:
        return None
    return Intent(action=found, free=True)


# ---------------------------------------------------------------------------
# the cheap path
# ---------------------------------------------------------------------------

def _text(raw: Any, limit: int = 120) -> Optional[str]:
    return str(raw).strip()[:limit] if isinstance(raw, str) and raw.strip() else None


def _date(raw: Any) -> Optional[dt.date]:
    """A YYYY-MM-DD the model produced, or None. Never raises."""
    try:
        return dt.date.fromisoformat(str(raw).strip()[:10])
    except (TypeError, ValueError):
        return None


def _clean(raw: Any, today: Optional[dt.date] = None) -> Intent:
    """
    Validate whatever came back. Never trusts it; never raises.

    Everything here is a clamp rather than a rejection. The model is answering
    a closed question and the schema already bounds `action`; what is left is
    a date that might be nonsense and a window that might be enormous, and for
    both of those a sensible reading beats an error message.
    """
    if not isinstance(raw, dict):
        return Intent(action="none")
    action = str(raw.get("action") or "none").strip().lower()
    if action not in ACTIONS:
        action = "none"

    today = today or dt.date.today()
    start = _date(raw.get("start"))
    end = _date(raw.get("end"))
    if start and end and end < start:
        start, end = end, start
    if start and not end:
        end = start
    # A window that starts in the past is a question about now: "what's on this
    # week" on a Thursday means the rest of it, not a report on Monday.
    if start and start < today:
        start = today
    if end:
        end = min(end, today + dt.timedelta(days=MAX_DAYS))
        if start and end < start:
            end = start

    days = DEFAULT_DAYS
    if start and end:
        days = max(1, min(MAX_DAYS, (end - start).days + 1))

    return Intent(action=action, days=days, start=start, end=end,
                  list_name=_text(raw.get("list_name")),
                  match=_text(raw.get("match"), 80),
                  who=_text(raw.get("who"), 80))


async def classify(session: AsyncSession, *, household_id: int,
                   body: str) -> Intent:
    """
    Which question this is, free if possible and cheap otherwise.

    Falls back to `none` on absolutely anything going wrong -- no model bound,
    a provider down, a malformed answer. `none` means "not a question", which
    routes the message onward to Magic Import: the behaviour the bot had before
    this existed. A question service that is down should cost the household a
    question, never a document.
    """
    quick = deterministic(body)
    if quick is not None:
        return quick

    bound = await llm_service.resolve(session, household_id=household_id,
                                      task=LLMTask.SIGNAL_INTENT)
    if bound is None:
        return Intent(action="none", configured=False)

    today = dt.date.today()
    try:
        completion = await llm_service.run(
            session, household_id=household_id, task=LLMTask.SIGNAL_INTENT,
            system=SYSTEM,
            prompt=(f"{TODAY_LINE.format(today=today.isoformat(), weekday=today.strftime('%A'))}\n\n"
                    f"{(body or '').strip()[:2000]}"),
            schema=SCHEMA)
        return _clean(json.loads(completion.text), today)
    except Exception as exc:                  # noqa: BLE001 - logged, not fatal
        log.warning("signal: intent classification failed: %s", exc)
        return Intent(action="none", error=type(exc).__name__)
