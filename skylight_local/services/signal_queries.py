"""
Answering the Signal bot's four questions, from the database (#290).

**No model runs in this module.** `signal_intent` decides *which* question was
asked, from the message alone; this reads the answer out of the household's own
tables and renders it. So the numbers a household sees are the numbers in the
database, not a model's recollection of them, and asking a question costs a
classification and nothing else.

Everything here is read-only. The bot cannot be talked into changing anything
through a question -- writes only happen through Magic Import, which proposes
first and waits for a thumbs up.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import (CalendarEvent, Category, Chore, EventCategory,
                      Household, ListItem, ListModel, Recipe, Sitting)
from . import calendar as calendar_svc
from .signal_intent import SEARCH_DAYS

#: Most items any answer will list. A chat message is not a screen: past this
#: nobody reads it, and the frame and the web app both show the whole thing.
LIMIT = 12

#: Items are bulleted rather than indented.
#:
#: Signal draws messages in a proportional font, so leading spaces do not
#: align anything -- they are just a small ragged gap, and padded columns
#: collapse entirely. A bullet is a character, so it survives whatever font
#: the client picks.
BULLET = "•"


#: Words that mean "the list we buy food with", whatever it is called.
#:
#: A household's grocery list is very often not named "Groceries" -- this one
#: calls it "Shopping" -- and `default_grocery_list` already records which one
#: it is. Asking for "the grocery list" and being told no such list exists,
#: while looking at one, is the kind of answer that retires a bot.
_GROCERY_WORDS = frozenset(
    "grocery groceries shopping food supermarket market".split())


def _all_day_date(stamp: dt.datetime) -> dt.date:
    """
    The date an all-day item means.

    All-day events are stored at midnight **UTC**, so converting them into the
    household's zone lands at 8pm the evening before and the answer is a day
    early -- a multi-day "Climbing, 28-31 Aug" came back as "Thu 27 Aug".
    The date is the payload of an all-day event, so it is read off the stored
    instant rather than shifted into a local clock it never had.
    """
    return stamp.astimezone(dt.timezone.utc).date()


def _singular(word: str) -> str:
    """
    Crude singular form, for matching what people say to what things are called.

    Not linguistics -- just enough that "groceries" and "grocery" meet in the
    middle, and "lists" finds "List". Anything cleverer would be a dependency
    for four words.
    """
    w = (word or "").strip().lower()
    for suffix, replacement in (("ies", "y"), ("es", ""), ("s", "")):
        if len(w) > len(suffix) + 1 and w.endswith(suffix):
            return w[:-len(suffix)] + replacement
    return w


def _zone(household: Optional[Household]) -> dt.tzinfo:
    return calendar_svc.zone_for(household.timezone if household else None)


def _day(stamp: dt.datetime, zone: dt.tzinfo, today: dt.date) -> str:
    """`Today 3:30pm`, `Tue 3:30pm`, `12 Sep` — whichever is shortest and clear."""
    local = stamp.astimezone(zone)
    delta = (local.date() - today).days
    if delta == 0:
        head = "Today"
    elif delta == 1:
        head = "Tomorrow"
    elif 0 < delta < 7:
        head = local.strftime("%a")
    else:
        head = local.strftime("%-d %b")
    clock = local.strftime("%-I:%M%p").lower().replace(":00", "")
    return f"{head} {clock}"


# ---------------------------------------------------------------------------

async def _profile_filter(session: AsyncSession, household_id: int,
                          who: Optional[str]) -> Optional[set[int]]:
    """
    Event ids belonging to a named person, or None to filter nothing.

    **Soft on purpose.** The model never sees the household's profiles -- that
    is the whole cost model -- so it hands back whatever name it read out of
    the message. A name we cannot resolve narrows nothing rather than returning
    nothing: "Riley's dance class" in a house with no Riley should still find
    the dance class.
    """
    if not who:
        return None
    wanted = who.strip().lower()
    cats = (await session.execute(
        select(Category).where(Category.household_id == household_id)
    )).scalars().all()
    hit = next((c for c in cats if (c.label or "").lower() == wanted), None)
    if hit is None:
        hit = next((c for c in cats
                    if wanted in (c.label or "").lower()
                    or (c.label or "").lower() in wanted), None)
    if hit is None:
        # Not one of the household's people. `who` is a guess a model made from
        # one sentence, so an unrecognised name narrows **nothing** rather than
        # returning nothing -- "Riley's dance class" in a house with no Riley
        # should still find the dance class.
        return None
    # Only the *linked* ids. Whether an event is somebody's is a broader
    # question than the join -- see `_belongs_to`.
    links = (await session.execute(
        select(EventCategory.event_id)
        .where(EventCategory.category_id == hit.id))).scalars().all()
    return set(links)


def _belongs_to(ev: CalendarEvent, who: str,
                linked: Optional[set[int]]) -> bool:
    """
    Whether this event is one of `who`'s -- by profile **or** by name.

    The profile link alone is not enough, and assuming it was is what made
    "What time is Riley's haircut this week?" answer "nothing found" while
    `Riley, Casey, Quinn haircuts` sat on the calendar that Friday. It was
    filed under the household's **Family** profile with the people named in the
    title, which is how a household actually records a shared errand.

    So a name in the text counts too. That is more forgiving than a join, and
    forgiving is the right direction here: `who` is a guess a model made from
    one sentence, and the cost of being too strict is losing the answer the
    household was looking straight at.
    """
    if linked is not None and ev.id in linked:
        return True
    needle = (who or "").strip().lower()
    if not needle:
        return False
    hay = f"{ev.summary or ''} {ev.description or ''} {ev.location or ''}".lower()
    return needle in hay


def _matches(ev: CalendarEvent, needle: str) -> bool:
    """Word-ish containment against what the household called the thing."""
    hay = f"{ev.summary or ''} {ev.location or ''} {ev.description or ''}".lower()
    return all(part in hay for part in needle.lower().split())


async def next_occurrence(session: AsyncSession, *, household_id: int,
                          match: Optional[str], who: Optional[str] = None,
                          limit: int = 3) -> str:
    """
    The next few occurrences of whatever they described.

    This is what answers "when does swim class start up again", and the part
    that makes it work costs nothing: a class that pauses over the summer is a
    *recurring event*, so expanding its occurrences forward and taking the
    first one after now is already the answer. No knowledge of terms or
    seasons is needed, and none is invented.

    Searches `SEARCH_DAYS` ahead rather than a normal window -- a question
    about something resuming is a question about months, not this week.
    """
    if not match:
        return "What should I look for?"

    household = await session.get(Household, household_id)
    zone = _zone(household)
    now = dt.datetime.now(dt.timezone.utc)
    end = now + dt.timedelta(days=SEARCH_DAYS)
    today = now.astimezone(zone).date()

    allowed = await _profile_filter(session, household_id, who)
    rows = (await session.execute(
        select(CalendarEvent).where(CalendarEvent.household_id == household_id)
    )).scalars().all()

    found: list[tuple[dt.datetime, CalendarEvent]] = []
    for ev in rows:
        if not ev.starts_at or not _matches(ev, match):
            continue
        if allowed is not None and not _belongs_to(ev, who, allowed):
            continue
        for occ in calendar_svc.occurrences(
                ev, now, end, household.timezone if household else None):
            found.append((occ, ev))
            break                      # the *next* one; not the whole series
    found.sort(key=lambda pair: pair[0])

    if not found:
        whose = f" for {who}" if who and allowed is not None else ""
        return (f"Nothing on the calendar matching {match!r}{whose} in the "
                f"next {SEARCH_DAYS // 30} months.")

    lines = []
    for occ, ev in found[:limit]:
        local = occ.astimezone(zone)
        on = _all_day_date(occ) if ev.all_day else local.date()
        away = (on - today).days
        when = on.strftime("%a %-d %b") if ev.all_day else (
            f"{local.strftime('%a %-d %b')} at "
            f"{local.strftime('%-I:%M%p').lower().replace(':00', '')}")
        gap = ("today" if away == 0 else "tomorrow" if away == 1
               else f"in {away} days" if away < 21
               else f"in {away // 7} weeks")
        lines.append(f"• {ev.summary or 'Untitled'} — {when} ({gap})")
    return "\n".join(["Next up:"] + lines)


async def events(session: AsyncSession, *, household_id: int, days: int,
                 start: Optional[dt.date] = None,
                 end_date: Optional[dt.date] = None,
                 match: Optional[str] = None,
                 who: Optional[str] = None) -> str:
    household = await session.get(Household, household_id)
    zone = _zone(household)
    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(zone).date()

    # An explicit window when they asked for one. "This weekend" on a Tuesday
    # is Saturday to Sunday, which no number of days-from-now can express.
    if start and end_date:
        begin = dt.datetime.combine(start, dt.time.min, tzinfo=zone)
        end = dt.datetime.combine(end_date, dt.time.max, tzinfo=zone)
        begin = max(begin.astimezone(dt.timezone.utc), now)
        end = end.astimezone(dt.timezone.utc)
        label = ("today" if start == end_date == today
                 else f"{start.strftime('%a %-d %b')} – {end_date.strftime('%a %-d %b')}")
    else:
        begin, end = now, now + dt.timedelta(days=days)
        label = f"the next {days} day(s)"

    # A window can be narrowed too. "What days is Casey on shift this week" is
    # this question with both filters on -- a window, a person and a word --
    # and without them it answered with the whole household's week.
    allowed = await _profile_filter(session, household_id, who)
    rows = (await session.execute(
        select(CalendarEvent).where(CalendarEvent.household_id == household_id)
    )).scalars().all()

    # Expanded rather than read straight off `starts_at`: a weekly soccer
    # practice is one row, and a household asking what is on this week means
    # the occurrences, not the series.
    # The window as *dates*, for all-day events.
    #
    # An all-day event is stored at midnight UTC, so comparing it against a
    # window's instants puts it either side of the boundary for the wrong
    # reason: a Saturday-to-Sunday window ends at 04:00Z on the Monday, which
    # is exactly when a Monday all-day event begins, so Monday's events came
    # back as weekend plans. A day is a date, and dates are what it has to be
    # compared on.
    first_day = begin.astimezone(zone).date()
    last_day = end.astimezone(zone).date()
    if not (start and end_date):
        last_day = (end - dt.timedelta(seconds=1)).astimezone(zone).date()
    else:
        first_day, last_day = start, end_date

    found: list[tuple[dt.datetime, CalendarEvent, Optional[dt.date]]] = []
    for ev in rows:
        if not ev.starts_at:
            continue
        if match and not _matches(ev, match):
            continue
        if allowed is not None and not _belongs_to(ev, who, allowed):
            continue

        if ev.all_day:
            on = _all_day_date(calendar_svc.aware(ev.starts_at))
            # `ends_at` on an all-day span is exclusive in every calendar that
            # writes one, so a 28-31 event covers the 28th, 29th and 30th.
            until = (_all_day_date(calendar_svc.aware(ev.ends_at))
                     - dt.timedelta(days=1)) if ev.ends_at else on
            if until < on:
                until = on
            if on > last_day or until < first_day:
                continue
            # Shown on the day it is relevant, not the day it began. A holiday
            # that started on Friday is a Saturday plan when you ask about
            # Saturday.
            shown = max(on, first_day)
            found.append((dt.datetime.combine(shown, dt.time.min,
                                              tzinfo=dt.timezone.utc), ev, shown))
            continue

        for occ in calendar_svc.occurrences(ev, begin, end, household.timezone
                                            if household else None):
            found.append((occ, ev, None))
    found.sort(key=lambda triple: triple[0])

    if not found:
        narrowed = "".join([f" matching {match!r}" if match else "",
                            f" for {who}" if who and allowed is not None
                            else ""])
        return f"Nothing on the calendar{narrowed} for {label}."

    lines = [f"{label[0].upper()}{label[1:]}:"]
    for occ, ev, shown in found[:LIMIT]:
        when = (shown.strftime("%a %-d %b") if shown is not None
                else _day(occ, zone, today))
        lines.append(f"• {when} — {ev.summary or 'Untitled'}")
    if len(found) > LIMIT:
        lines.append(f"…and {len(found) - LIMIT} more")
    return "\n".join(lines)


async def lists(session: AsyncSession, *, household_id: int,
                name: Optional[str] = None) -> str:
    rows = (await session.execute(
        select(ListModel).where(ListModel.household_id == household_id)
        .order_by(ListModel.position, ListModel.id)
    )).scalars().all()
    if not rows:
        return "There are no lists yet."

    chosen = None
    if name:
        wanted = _singular(name)
        # Singularised on both sides. People say "the grocery list" and the
        # list is called "Groceries"; a plain substring test misses that, and
        # answering "no list called 'grocery'" to somebody looking at a list
        # called Groceries is the kind of wrong that makes a bot useless.
        chosen = next((l for l in rows if _singular(l.label or "") == wanted),
                      None)
        if chosen is None:
            chosen = next((l for l in rows
                           if wanted in _singular(l.label or "")
                           or _singular(l.label or "") in wanted), None)
        if chosen is None and _singular(name) in {_singular(w)
                                                  for w in _GROCERY_WORDS}:
            # They asked for the grocery list by one of its many names. The
            # household already told us which one that is.
            chosen = next((l for l in rows if l.default_grocery_list), None)
        if chosen is None:
            known = ", ".join(l.label or "?" for l in rows)
            return f"No list called {name!r}. There is: {known}."
    if chosen is None:
        # The grocery list is what "the list" means in a house that has one.
        chosen = next((l for l in rows if l.default_grocery_list), rows[0])

    items = (await session.execute(
        select(ListItem).where(ListItem.list_id == chosen.id,
                               ListItem.status != "completed")
        .order_by(ListItem.position, ListItem.id)
    )).scalars().all()

    label = chosen.label or "List"
    if not items:
        return f"{label} is empty."
    lines = [f"{label} ({len(items)}):"]
    lines += [f"• {i.label}" for i in items[:LIMIT]]
    if len(items) > LIMIT:
        lines.append(f"…and {len(items) - LIMIT} more")
    return "\n".join(lines)


async def chores(session: AsyncSession, *, household_id: int,
                 days: int = 7) -> str:
    household = await session.get(Household, household_id)
    zone = _zone(household)
    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(zone).date()

    rows = (await session.execute(
        select(Chore).where(Chore.household_id == household_id,
                            Chore.status == "pending")
        .order_by(Chore.start, Chore.id)
    )).scalars().all()
    # Anything already due, plus the window asked about. A chore that was due
    # last Tuesday and never done is exactly what "what's outstanding" means.
    horizon = now + dt.timedelta(days=days)
    rows = [c for c in rows
            if c.start is None or calendar_svc.aware(c.start) <= horizon]
    if not rows:
        return "No chores outstanding."

    owners = {c.id: None for c in rows}
    ids = {c.category_id for c in rows if c.category_id}
    if ids:
        cats = (await session.execute(
            select(Category).where(Category.id.in_(ids)))).scalars().all()
        by_id = {c.id: c.label for c in cats}
        owners = {c.id: by_id.get(c.category_id) for c in rows}

    lines = [f"Outstanding ({len(rows)}):"]
    for c in rows[:LIMIT]:
        who = owners.get(c.id)
        when = ""
        if c.start:
            local = calendar_svc.aware(c.start).astimezone(zone).date()
            if local < today:
                when = " (overdue)"
            elif local == today:
                when = " (today)"
        lines.append(f"• {c.summary}{f' — {who}' if who else ''}{when}")
    if len(rows) > LIMIT:
        lines.append(f"…and {len(rows) - LIMIT} more")
    return "\n".join(lines)


async def meals(session: AsyncSession, *, household_id: int,
                days: int = 7) -> str:
    household = await session.get(Household, household_id)
    zone = _zone(household)
    now = dt.datetime.now(dt.timezone.utc)
    end = now + dt.timedelta(days=days)
    today = now.astimezone(zone).date()

    # From today, not from twelve hours ago. "What's for dinner" listing
    # yesterday's above today's reads as though the plan has not moved on.
    midnight = dt.datetime.combine(today, dt.time.min, tzinfo=zone) \
                 .astimezone(dt.timezone.utc)
    rows = (await session.execute(
        select(Sitting).where(Sitting.household_id == household_id,
                              Sitting.date >= midnight,
                              Sitting.date <= end)
        .order_by(Sitting.date, Sitting.id)
    )).scalars().all()
    if not rows:
        return f"Nothing planned to eat in the next {days} day(s)."

    titles = {}
    ids = {s.recipe_id for s in rows if s.recipe_id}
    if ids:
        recipes = (await session.execute(
            select(Recipe).where(Recipe.id.in_(ids)))).scalars().all()
        titles = {r.id: r.summary for r in recipes}

    lines = [f"Next {days} day(s):"]
    for s in rows[:LIMIT]:
        local = _all_day_date(calendar_svc.aware(s.date))
        delta = (local - today).days
        head = ("Today" if delta == 0 else "Tomorrow" if delta == 1
                else local.strftime("%a") if 0 < delta < 7
                else local.strftime("%-d %b"))
        what = s.summary or titles.get(s.recipe_id) or "Something"
        lines.append(f"• {head} — {what}")
    if len(rows) > LIMIT:
        lines.append(f"…and {len(rows) - LIMIT} more")
    return "\n".join(lines)


def help_text() -> str:
    """
    What the bot can do, in a shape a phone can render.

    **No column alignment.** Signal draws messages in a proportional font, so
    space-padded columns do not line up -- they collapse into ragged gaps and
    the whole thing reads as broken. This was written for a terminal and looked
    exactly like that on a real phone. One item per line, punctuation doing the
    separating, is what survives a font we do not control.
    """
    return "\n".join([
        "Ask me things like:",
        "",
        "• What's on this weekend?",
        "• When is Riley's dance class?",
        "• Is there anything on the grocery list?",
        "• What chores are left?",
        "• What's for dinner?",
        "",
        "Or send a photo, a forwarded email or a link, and I'll pull out "
        "anything worth adding. You'll get a list back — 👍 to add it, or "
        "just tell me what to change.",
    ])
