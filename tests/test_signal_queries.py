"""
The four questions the Signal bot answers (#290).

Two properties are under test and they matter more than the formatting.

**A question never reaches a model with data in hand.** `signal_intent` sees
the message and nothing else; `signal_queries` reads the answer out of the
database with no model involved. So the numbers are the household's numbers,
and a question costs a classification rather than a conversation.

**A question is never mistaken for a document.** Everything downstream of the
question check feeds the message to a model as content, so a missed question
does not fail -- it gets extracted, and "what's for dinner" becomes a proposed
calendar event called "what's for dinner".
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select

from skylight_local.db import sessionmaker
from skylight_local.models import (CalendarEvent, Category, Chore,
                                   EventCategory, ImportBatch, InboundSender,
                                   ListItem, ListModel, Sitting)
from skylight_local.services import inbound_signal, signal_intent, signal_queries
from skylight_local.services import llm as llm_service
from skylight_local.services import signal as signal_svc
from skylight_local.services.signal import SignalMessage

SENDER = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def bridge(monkeypatch):
    sent = []
    clock = {"t": 1_700_000_000_000}

    async def fake_send(recipient, text):
        clock["t"] += 1000
        sent.append((recipient, text, clock["t"]))
        return clock["t"]

    monkeypatch.setattr(signal_svc, "send", fake_send)
    monkeypatch.setattr(signal_svc, "configured", lambda: True)
    fake_send.sent = sent
    return fake_send


@pytest.fixture
def no_model(monkeypatch):
    """
    Nothing bound. Any answer produced here was produced without a model.

    This is the fixture that makes the cost claim testable rather than
    aspirational: if a path needed one, these tests would fail.
    """
    async def fake_resolve(session, *, household_id, task):
        raise AssertionError(f"a model was resolved for {task}")
    monkeypatch.setattr(llm_service, "resolve", fake_resolve)


@pytest.fixture
async def furnished(household):
    now = dt.datetime.now(dt.timezone.utc)
    async with sessionmaker()() as s:
        s.add(InboundSender(household_id=household.id, address=SENDER,
                            channel="signal", label="Jordan"))
        sam = Category(household_id=household.id, label="Sam")
        s.add(sam)
        groceries = ListModel(household_id=household.id, label="Groceries",
                              default_grocery_list=True)
        hardware = ListModel(household_id=household.id, label="Hardware")
        s.add_all([groceries, hardware])
        await s.flush()
        s.add_all([
            ListItem(list_id=groceries.id, label="Milk", status="pending"),
            ListItem(list_id=groceries.id, label="Bread", status="pending"),
            ListItem(list_id=groceries.id, label="Gone", status="completed"),
            ListItem(list_id=hardware.id, label="Screws", status="pending"),
        ])
        s.add(CalendarEvent(household_id=household.id, summary="Soccer",
                            starts_at=now + dt.timedelta(days=1),
                            uid="u1"))
        s.add(CalendarEvent(household_id=household.id, summary="Far away",
                            starts_at=now + dt.timedelta(days=20), uid="u2"))
        s.add(Chore(household_id=household.id, summary="Bins",
                    status="pending", start=now - dt.timedelta(days=1),
                    category_id=sam.id, group="1", series="1"))
        s.add(Chore(household_id=household.id, summary="Done one",
                    status="completed", group="2", series="2"))
        s.add(Sitting(household_id=household.id, summary="Pizza",
                      date=now + dt.timedelta(days=1)))
        await s.commit()
    return household


async def ask(text):
    async with sessionmaker()() as session:
        out = await inbound_signal.handle(
            session, SignalMessage(source=SENDER, timestamp=1, body=text))
        await session.commit()
        return out


# ---- the free path ----------------------------------------------------------

@pytest.mark.parametrize("text,action", [
    ("chores", "chores"),
    ("what chores are left?", "chores"),
    ("what's on the calendar", "events"),
    ("calendar", "events"),
    ("whats for dinner", "meals"),
    ("meals", "meals"),
    ("what's on the list?", "list"),
    ("groceries", "list"),
    ("help", "help"),
])
def test_common_phrasings_cost_nothing(text, action):
    """These never reach a model. That is the point of the free path."""
    intent = signal_intent.deterministic(text)
    assert intent is not None and intent.action == action
    assert intent.free


@pytest.mark.parametrize("text", [
    "add milk to the grocery list",
    "soccer practice tuesday at 3:30",
    "put bins out on thursday and pick up bread",
    "move the chore to friday",
])
def test_content_is_not_mistaken_for_a_question(text):
    """
    The free path is anchored on the whole message, not a substring.

    "add milk to the grocery list" contains "list". A substring match would
    have answered it with the shopping list and thrown the milk away.
    """
    assert signal_intent.deterministic(text) is None


# ---- the answers ------------------------------------------------------------

async def test_the_calendar_answer(app, furnished, bridge, no_model):
    await ask("calendar")
    body = bridge.sent[-1][1]
    assert "Soccer" in body
    assert "Far away" not in body, "20 days out is outside a 7-day question"


async def test_the_list_answer(app, furnished, bridge, no_model):
    await ask("groceries")
    body = bridge.sent[-1][1]
    assert "Milk" in body and "Bread" in body
    assert "Gone" not in body, "completed items are not on the list"
    assert "Screws" not in body, "that is a different list"


async def test_a_named_list(app, furnished, bridge, no_model):
    intent = signal_intent.Intent(action="list", list_name="Hardware")
    async with sessionmaker()() as s:
        text = await signal_queries.lists(s, household_id=furnished.id,
                                          name="Hardware")
    assert "Screws" in text and "Milk" not in text


async def test_an_unknown_list_says_which_ones_exist(app, furnished):
    async with sessionmaker()() as s:
        text = await signal_queries.lists(s, household_id=furnished.id,
                                          name="Nonsense")
    assert "Groceries" in text and "Hardware" in text


async def test_the_chores_answer_flags_overdue(app, furnished, bridge, no_model):
    await ask("chores")
    body = bridge.sent[-1][1]
    assert "Bins" in body
    assert "Sam" in body, "whose chore it is, is the useful half"
    assert "overdue" in body
    assert "Done one" not in body


async def test_the_meals_answer(app, furnished, bridge, no_model):
    await ask("meals")
    assert "Pizza" in bridge.sent[-1][1]


async def test_help_lists_what_it_can_do(app, furnished, bridge, no_model):
    """
    Examples of real questions, not a table of categories.

    It used to be a two-column list, which is unreadable on a phone -- Signal
    draws a proportional font, so the padding that made the columns line up in
    a terminal collapses into ragged gaps. Showing what to type beats naming
    the feature anyway.
    """
    await ask("help")
    body = bridge.sent[-1][1]
    for word in ("weekend", "list", "chores", "dinner"):
        assert word in body.lower()
    assert "  " not in body, "no column padding: it does not survive the font"


async def test_answers_use_bullets_rather_than_indentation(
        app, furnished, bridge, no_model):
    """
    Leading spaces align nothing in a proportional font.

    A bullet is a character, so it renders the same whatever the client picks.
    """
    await ask("groceries")
    body = bridge.sent[-1][1]
    assert "• Milk" in body
    assert "\n  " not in body


async def test_a_question_writes_nothing(app, furnished, bridge, no_model):
    """Read-only by construction: a question cannot be talked into a write."""
    for text in ("chores", "calendar", "groceries", "meals"):
        await ask(text)
    async with sessionmaker()() as s:
        assert (await s.execute(select(ImportBatch))).scalars().all() == []


# ---- validation -------------------------------------------------------------

def test_a_huge_window_is_clamped():
    """
    "the next four years" is a way to render the whole calendar into a chat.

    Clamped rather than refused: the household asked a reasonable question in
    an unreasonable way, and two months is a fair reading of it.
    """
    today = dt.date(2026, 8, 25)
    out = signal_intent._clean(
        {"action": "events", "start": "2026-08-25", "end": "2030-01-01"}, today)
    assert out.end == today + dt.timedelta(days=signal_intent.MAX_DAYS)


def test_a_window_that_starts_in_the_past_starts_today():
    """"What's on this week" on a Thursday means the rest of it."""
    today = dt.date(2026, 8, 27)
    out = signal_intent._clean(
        {"action": "events", "start": "2026-08-24", "end": "2026-08-30"}, today)
    assert out.start == today


def test_a_backwards_window_is_straightened_out():
    today = dt.date(2026, 8, 25)
    out = signal_intent._clean(
        {"action": "events", "start": "2026-08-30", "end": "2026-08-27"}, today)
    assert out.start <= out.end


def test_nonsense_dates_fall_back_to_the_default_window():
    today = dt.date(2026, 8, 25)
    out = signal_intent._clean({"action": "events", "start": "soon"}, today)
    assert out.start is None and out.days == signal_intent.DEFAULT_DAYS


def test_an_invented_action_becomes_none():
    """
    Anything off the list means "not a question", which routes to Magic Import.

    Failing open to the previous behaviour matters: a classifier having a bad
    day should cost a question, never a document.
    """
    assert signal_intent._clean({"action": "delete_everything"}).action == "none"
    assert signal_intent._clean("not even an object").action == "none"
    assert signal_intent._clean({}).action == "none"


async def test_no_model_bound_falls_through_rather_than_failing(
        app, furnished, monkeypatch):
    async def none_bound(session, *, household_id, task):
        return None
    monkeypatch.setattr(llm_service, "resolve", none_bound)
    async with sessionmaker()() as s:
        intent = await signal_intent.classify(
            s, household_id=furnished.id, body="anything at all here")
    assert intent.action == "none"


# ---- the four questions a household actually asks ---------------------------
#
# Taken verbatim from what the household said they wanted to type. The
# classifier is stubbed to the JSON a correct model would produce, so what is
# under test is everything *after* the intent -- which is where all the data,
# and all the ways to get it wrong, live.

@pytest.fixture
async def school_year(household):
    """A calendar with a weekly class, and one that pauses over the summer."""
    zone = dt.timezone.utc
    async with sessionmaker()() as s:
        s.add(InboundSender(household_id=household.id, address=SENDER,
                            channel="signal"))
        riley = Category(household_id=household.id, label="Riley")
        quinn = Category(household_id=household.id, label="Quinn")
        s.add_all([riley, quinn])
        await s.flush()

        # A weekly class whose next meeting is an hour from now, whatever time
        # the suite runs. The series started a week earlier, so answering it
        # means expanding to the next occurrence, not echoing the start.
        soon = (dt.datetime.now(zone) + dt.timedelta(hours=1)).replace(
            second=0, microsecond=0)
        dance = CalendarEvent(household_id=household.id, summary="Dance class",
                              starts_at=soon - dt.timedelta(days=7), uid="dance",
                              rrule="FREQ=WEEKLY")
        # Swim resumes in three months and runs weekly from there -- the shape
        # of a class that stops for the summer.
        resumes = dt.datetime.now(zone) + dt.timedelta(days=90)
        swim = CalendarEvent(household_id=household.id, summary="Swim class",
                             starts_at=resumes.replace(hour=16, minute=0,
                                                       second=0, microsecond=0),
                             uid="swim", rrule="FREQ=WEEKLY")
        s.add_all([dance, swim])
        await s.flush()
        s.add(EventCategory(event_id=dance.id, category_id=riley.id))
        s.add(EventCategory(event_id=swim.id, category_id=quinn.id))

        groceries = ListModel(household_id=household.id, label="Groceries",
                              default_grocery_list=True)
        s.add(groceries)
        await s.flush()
        s.add(ListItem(list_id=groceries.id, label="Milk", status="pending"))
        await s.commit()
    return household


async def test_what_time_is_rileys_dance_class_tonight(app, school_year):
    async with sessionmaker()() as s:
        text = await signal_queries.next_occurrence(
            s, household_id=school_year.id, match="dance", who="Riley")
    assert "Dance class" in text
    # Imminent, not a specific word: the household is in New York and the
    # fixture builds the class in UTC, so "tonight" can land either side of
    # midnight. What matters is that the weekly class resolves to the *next*
    # one rather than the series start.
    assert any(w in text for w in ("today", "tomorrow", "in 1 days"))
    assert "Swim" not in text, "the person filter should exclude Quinn's"


async def test_is_there_anything_on_the_grocery_list(app, school_year):
    async with sessionmaker()() as s:
        text = await signal_queries.lists(s, household_id=school_year.id,
                                          name="grocery")
    assert "Milk" in text


async def test_what_are_our_plans_this_weekend(app, school_year):
    """
    An explicit window, which a days-from-now count cannot express.

    On a Tuesday "this weekend" is days 4-6. The model turns the phrase into
    two dates; everything after that is arithmetic.
    """
    today = dt.date.today()
    saturday = today + dt.timedelta(days=(5 - today.weekday()) % 7)
    async with sessionmaker()() as s:
        text = await signal_queries.events(
            s, household_id=school_year.id, days=2,
            start=saturday, end_date=saturday + dt.timedelta(days=1))
    assert saturday.strftime("%-d %b") in text or "Nothing" in text


async def test_when_does_quinns_swim_class_start_up_again(app, school_year):
    """
    The hard one, and it needs no special knowledge.

    A class that pauses is a recurring event. Expanding it forward and taking
    the first occurrence after now *is* "when does it start up again" -- the
    recurrence machinery already does the work, and nothing about terms or
    seasons has to be modelled.
    """
    async with sessionmaker()() as s:
        text = await signal_queries.next_occurrence(
            s, household_id=school_year.id, match="swim", who="Quinn")
    assert "Swim class" in text
    assert "weeks" in text, "three months out should be reported as a distance"


async def test_a_search_that_matches_nothing_says_so(app, school_year):
    """Better than a guess: if it is not on the calendar, nothing can find it."""
    async with sessionmaker()() as s:
        text = await signal_queries.next_occurrence(
            s, household_id=school_year.id, match="fencing")
    assert "Nothing on the calendar" in text and "fencing" in text


async def test_an_unknown_person_narrows_nothing(app, school_year):
    """
    The model never sees the household's profiles, so `who` is a guess.

    A name that does not resolve must not turn a findable class into "nothing
    found" -- it narrows nothing instead.
    """
    async with sessionmaker()() as s:
        text = await signal_queries.next_occurrence(
            s, household_id=school_year.id, match="swim", who="Nobody")
    assert "Swim class" in text


async def test_the_wrong_person_does_narrow(app, school_year):
    """A name that *does* resolve is honoured, or the filter is decorative."""
    async with sessionmaker()() as s:
        text = await signal_queries.next_occurrence(
            s, household_id=school_year.id, match="swim", who="Riley")
    assert "Nothing on the calendar" in text


# ---- what went wrong on the first evening -----------------------------------

@pytest.mark.parametrize("text", [
    "What time is Riley's haircut this week?",
    "when is labor day",
    "What days is Casey on shift this week?",
    "Is there anything on the grocery list?",
])
def test_a_question_is_recognisable_as_one(text):
    """
    Whether or not we can classify it, we can tell it is a question.

    This is the guard that stops the worst outcome. Everything downstream of
    the question check reads the message as a *document*, so an unrecognised
    question does not fail -- it gets extracted. "When is Labor Day?" came back
    as a proposed calendar event called Labor Day (2026-08-25).
    """
    assert signal_intent.looks_like_a_question(text)


@pytest.mark.parametrize("text", [
    "Soccer practice Tuesday at 3:30",
    "add milk to the grocery list",
    "Picture day is on the 5th",
])
def test_a_statement_is_not_mistaken_for_a_question(text):
    """The guard must not swallow the documents this bot exists to read."""
    assert not signal_intent.looks_like_a_question(text)


async def test_an_unanswerable_question_is_not_turned_into_an_event(
        app, furnished, bridge, monkeypatch):
    """
    The actual bug, end to end.

    With classification unavailable, a question used to fall through to Magic
    Import and be proposed as a calendar event. It must be answered with an
    apology and no batch instead.
    """
    async def none_bound(session, *, household_id, task):
        return None
    monkeypatch.setattr(llm_service, "resolve", none_bound)

    out = await ask("when is labor day?")
    assert "did not understand" in out
    async with sessionmaker()() as s:
        assert (await s.execute(select(ImportBatch))).scalars().all() == [], \
            "a question must never become a proposal"
    assert "no model is set up" in bridge.sent[-1][1].lower()


async def test_a_classification_failure_says_so_rather_than_apologising(
        app, furnished, bridge, monkeypatch):
    """
    "I didn't understand" is the wrong thing to say when the model errored.

    A household told that will rephrase the question for ever. The first
    version capped output at 128 tokens, every call raised `Truncated`, and
    this is what it looked like from the outside.
    """
    async def bound(session, *, household_id, task):
        return llm_service.Bound(task=task, provider_name="anthropic",
                                 model="m", provider=object(), credential=None)

    async def boom(session, **kwargs):
        raise RuntimeError("Truncated")

    monkeypatch.setattr(llm_service, "resolve", bound)
    monkeypatch.setattr(llm_service, "run", boom)

    await ask("what time is the haircut this week?")
    assert "went wrong" in bridge.sent[-1][1].lower()
    async with sessionmaker()() as s:
        assert (await s.execute(select(ImportBatch))).scalars().all() == []


async def test_a_window_can_be_narrowed_to_one_person(app, school_year):
    """
    "What days is Casey on shift this week" is a window *and* two filters.

    Without them it answered with the whole household's week, which is a
    different question.
    """
    async with sessionmaker()() as s:
        just_quinn = await signal_queries.events(
            s, household_id=school_year.id, days=120, who="Quinn")
        just_riley = await signal_queries.events(
            s, household_id=school_year.id, days=120, who="Riley")
    # Asserted from each side rather than against an unfiltered list: the
    # weekly dance class fills the twelve-item cap on its own, so "everything"
    # would not have contained swim either and the test would have passed for
    # the wrong reason.
    assert "Swim class" in just_quinn and "Dance class" not in just_quinn
    assert "Dance class" in just_riley and "Swim class" not in just_riley


async def test_a_window_can_be_narrowed_to_an_activity(app, school_year):
    async with sessionmaker()() as s:
        text = await signal_queries.events(
            s, household_id=school_year.id, days=120, match="swim")
    assert "Swim class" in text and "Dance class" not in text


# ---- what the first real answers got wrong ----------------------------------

async def test_an_all_day_event_is_not_reported_a_day_early(app, household,
                                                            bridge, no_model):
    """
    All-day events are stored at midnight **UTC**.

    Converting that into New York lands at 8pm the evening before, so every
    all-day answer came out a day early -- a multi-day "Climbing, 28–31 Aug"
    was reported as "Thu 27 Aug" (2026-08-25). The date is the entire payload
    of an all-day event, so it is read off the stored instant rather than
    shifted into a clock it never had.
    """
    async with sessionmaker()() as s:
        s.add(InboundSender(household_id=household.id, address=SENDER,
                            channel="signal"))
        start = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=3)
        s.add(CalendarEvent(
            household_id=household.id, summary="Climbing", uid="c1",
            all_day=True,
            starts_at=start.replace(hour=0, minute=0, second=0, microsecond=0),
            ends_at=(start + dt.timedelta(days=3)).replace(
                hour=0, minute=0, second=0, microsecond=0)))
        await s.commit()
        text = await signal_queries.events(s, household_id=household.id, days=10)
    assert start.strftime("%-d %b") in text, text


async def test_the_grocery_list_is_found_by_what_it_does(app, household,
                                                         bridge, no_model):
    """
    A household's grocery list is often not called "Groceries".

    This one calls it "Shopping", and `default_grocery_list` already records
    which list that is. Answering "no list called 'grocery'" to somebody
    looking at one is the kind of reply that retires a bot.
    """
    async with sessionmaker()() as s:
        shopping = ListModel(household_id=household.id, label="Shopping",
                             default_grocery_list=True)
        s.add_all([shopping, ListModel(household_id=household.id,
                                       label="To-Dos")])
        await s.flush()
        s.add(ListItem(list_id=shopping.id, label="Milk", status="pending"))
        await s.commit()
        for asked in ("grocery", "groceries", "shopping", "food"):
            text = await signal_queries.lists(s, household_id=household.id,
                                              name=asked)
            assert "Milk" in text, f"{asked!r} should reach the grocery list"


async def test_a_list_that_really_does_not_exist_still_says_so(app, household):
    async with sessionmaker()() as s:
        s.add(ListModel(household_id=household.id, label="Shopping",
                        default_grocery_list=True))
        await s.commit()
        text = await signal_queries.lists(s, household_id=household.id,
                                          name="Christmas")
    assert "No list called" in text and "Shopping" in text


async def test_meals_start_from_today_not_yesterday(app, household, bridge,
                                                    no_model):
    """"What's for dinner" listing yesterday's above today's reads as stale."""
    now = dt.datetime.now(dt.timezone.utc)
    async with sessionmaker()() as s:
        s.add(Sitting(household_id=household.id, summary="Yesterday's",
                      date=now - dt.timedelta(days=1)))
        s.add(Sitting(household_id=household.id, summary="Tonight's",
                      date=now + dt.timedelta(hours=6)))
        await s.commit()
        text = await signal_queries.meals(s, household_id=household.id)
    assert "Tonight's" in text
    assert "Yesterday's" not in text


async def test_a_person_named_in_the_title_counts_as_theirs(app, household):
    """
    The profile link is not the only way an event belongs to somebody.

    "What time is Riley's haircut this week?" answered "nothing found" while
    `Riley, Casey, Quinn haircuts` sat on the calendar that Friday — filed
    under the household's **Family** profile, with the people named in the
    title. That is how a household records a shared errand, and a strict join
    threw the right answer away (2026-08-25).
    """
    now = dt.datetime.now(dt.timezone.utc)
    async with sessionmaker()() as s:
        family = Category(household_id=household.id, label="Family")
        riley = Category(household_id=household.id, label="Riley")
        s.add_all([family, riley])
        await s.flush()
        ev = CalendarEvent(household_id=household.id, uid="h1",
                           summary="Riley, Casey, Quinn haircuts",
                           starts_at=now + dt.timedelta(days=3))
        s.add(ev)
        await s.flush()
        s.add(EventCategory(event_id=ev.id, category_id=family.id))
        await s.commit()

        text = await signal_queries.next_occurrence(
            s, household_id=household.id, match="haircut", who="Riley")
    assert "haircuts" in text, text


async def test_the_profile_link_still_counts(app, school_year):
    """The join is still honoured — the name is an addition, not a swap."""
    async with sessionmaker()() as s:
        text = await signal_queries.next_occurrence(
            s, household_id=school_year.id, match="swim", who="Quinn")
    assert "Swim class" in text


async def test_someone_elses_event_is_still_excluded(app, household):
    """
    Forgiving, not indiscriminate.

    The household has a Quinn, so the name resolves and the filter is real:
    a haircut that is plainly Casey's is not his. The distinction that makes
    both behaviours possible is whether the name is one of the household's
    people -- an unknown name narrows nothing, a known one narrows properly.
    """
    now = dt.datetime.now(dt.timezone.utc)
    async with sessionmaker()() as s:
        s.add_all([Category(household_id=household.id, label="Casey"),
                   Category(household_id=household.id, label="Quinn")])
        s.add(CalendarEvent(household_id=household.id, uid="h2",
                            summary="Casey haircut",
                            starts_at=now + dt.timedelta(days=2)))
        await s.commit()
        text = await signal_queries.next_occurrence(
            s, household_id=household.id, match="haircut", who="Quinn")
    assert "Nothing on the calendar" in text


async def test_a_weekend_window_holds_only_the_weekend(app, household):
    """
    All-day events must be compared by **date**, not by instant.

    They are stored at midnight UTC, so a Saturday-to-Sunday window ends at
    04:00Z on the Monday — exactly when a Monday all-day event begins. Asked
    "what are our plans this weekend?", the bot answered with a Friday event
    and a Monday one (2026-08-25).
    """
    async with sessionmaker()() as s:
        for day, name in ((26, "Wednesday thing"), (28, "Friday thing"),
                          (29, "Saturday thing"), (31, "Monday thing")):
            s.add(CalendarEvent(
                household_id=household.id, uid=f"u{day}", all_day=True,
                summary=name,
                starts_at=dt.datetime(2026, 8, day, tzinfo=dt.timezone.utc)))
        await s.commit()
        text = await signal_queries.events(
            s, household_id=household.id, days=2,
            start=dt.date(2026, 8, 29), end_date=dt.date(2026, 8, 30))

    assert "Saturday thing" in text
    assert "Friday thing" not in text, "before the window"
    assert "Monday thing" not in text, "after the window — the UTC boundary bug"
    assert "Wednesday thing" not in text


async def test_a_span_that_covers_the_window_is_shown_on_its_relevant_day(
        app, household):
    """
    A multi-day event is a plan for the day you asked about.

    Showing its start date reported "Fri 28 Aug — Climbing" inside a
    Saturday-to-Sunday window, which reads as simply wrong.
    """
    async with sessionmaker()() as s:
        s.add(CalendarEvent(
            household_id=household.id, uid="span", all_day=True,
            summary="Climbing",
            starts_at=dt.datetime(2026, 8, 28, tzinfo=dt.timezone.utc),
            ends_at=dt.datetime(2026, 8, 31, tzinfo=dt.timezone.utc)))
        await s.commit()
        text = await signal_queries.events(
            s, household_id=household.id, days=2,
            start=dt.date(2026, 8, 29), end_date=dt.date(2026, 8, 30))
    assert "Climbing" in text
    assert "Sat 29 Aug" in text, text
    assert "28 Aug" not in text
