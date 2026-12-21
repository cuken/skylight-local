"""
Magic Import: extraction into drafts, review, commit and undo.

The model is stubbed throughout — `services.llm.run` is patched, so these test
*our* state machine rather than anyone's extraction quality. Whether a model
reads a flyer correctly is measured against real fixtures on the model host;
what matters here is that nothing reaches a real table until somebody says so,
that one bad item does not cost the household the good ones, and that undo
removes exactly what was added.
"""
from __future__ import annotations

import datetime as dt
from contextlib import asynccontextmanager

import json

import pytest
from sqlalchemy import select

from skylight_local.db import sessionmaker
from skylight_local.models import (CalendarEvent, Category, Chore, DraftItem,
                                   EventCategory, ListItem, ListModel, Sitting)
from skylight_local.services import llm as llm_service
from skylight_local.services import magic_import
from skylight_local.services.magic_import import Decision

FLYER = [
    {"kind": "event", "summary": "Picture Day", "starts_at": "2026-10-14T09:00:00",
     "ends_at": None, "all_day": False, "rrule": None, "location": "Gymnasium",
     "notes": None, "assignee": None, "list_name": None, "confidence": 0.95,
     "source_quote": "Wednesday, October 14 | 9:00 AM | Gymnasium"},
    {"kind": "event", "summary": "PTA Meeting", "starts_at": "2026-10-01T19:00:00",
     "ends_at": "2026-10-01T20:30:00", "all_day": False,
     "rrule": "FREQ=WEEKLY;BYDAY=TH", "location": "Room 12", "notes": None,
     "assignee": None, "list_name": None, "confidence": 0.9,
     "source_quote": "Every Thursday this month"},
    {"kind": "chore", "summary": "Walk the dog", "starts_at": None, "ends_at": None,
     "all_day": None, "rrule": "FREQ=DAILY", "location": None, "notes": None,
     "assignee": "Sam", "list_name": None, "confidence": 0.8,
     "source_quote": "Walk the dog"},
    {"kind": "list_item", "summary": "Poster board", "starts_at": None,
     "ends_at": None, "all_day": None, "rrule": None, "location": None,
     "notes": None, "assignee": None, "list_name": None, "confidence": 0.5,
     "source_quote": "bring poster board"},
    {"kind": "meal", "summary": "Pizza", "starts_at": "2026-10-05T18:00:00",
     "ends_at": None, "all_day": None, "rrule": None, "location": None,
     "notes": None, "assignee": None, "list_name": None, "confidence": 0.7,
     "source_quote": "Pizza Monday"},
]


@pytest.fixture
def extraction(monkeypatch):
    """Stand in for the bound model. Returns a mutable list the test can shape."""
    proposed = list(FLYER)

    async def fake_run(session, *, household_id, task, prompt, system=None,
                       images=None, schema=None, timeout=None):
        from skylight_local.llm.base import Completion
        fake_run.prompt = prompt
        fake_run.system = system
        fake_run.images = images
        return Completion(text=json.dumps({"items": proposed}),
                          model="gemma4:12b", provider="local")

    monkeypatch.setattr(llm_service, "run", fake_run)

    async def fake_resolve(session, *, household_id, task):
        return llm_service.Bound(task=task, provider_name="local",
                                 model="gemma4:12b", provider=object(),
                                 credential=None)

    monkeypatch.setattr(llm_service, "resolve", fake_resolve)
    return proposed


@pytest.fixture
async def furnished(household):
    """A household with one profile and one default list, so commits can land."""
    async with sessionmaker()() as session:
        session.add(Category(household_id=household.id, label="Sam"))
        session.add(ListModel(household_id=household.id, label="Groceries",
                              default_grocery_list=True))
        await session.commit()
    return household


def _local(stamp: dt.datetime) -> dt.datetime:
    """The stored UTC instant, back in the test household's zone."""
    from zoneinfo import ZoneInfo
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    return stamp.astimezone(ZoneInfo("America/New_York"))


async def _extract(household, **kwargs):
    async with sessionmaker()() as session:
        batch = await magic_import.extract(
            session, household_id=household.id, blob=b"fake-jpeg",
            media_type="image/jpeg", filename="flyer.jpg", **kwargs)
        await session.commit()
        return batch.id


@asynccontextmanager
async def _batch(batch_id):
    """
    The batch row, and a session that closes itself (#152).

    It used to hand back an already-*used* session — `session.get` checks a
    connection out of the pool — and trust each caller to `async with` it.
    Four of the thirty-seven did not, and the leaked connections surfaced as
    `SAWarning`s attributed to whichever test happened to trigger the garbage
    collection, never the one at fault. That misattribution is most of why it
    was annoying to chase.

    Safe by construction beats safe by convention: there is no longer a way to
    take the session without also giving it back.
    """
    from skylight_local.models import ImportBatch
    async with sessionmaker()() as session:
        yield session, await session.get(ImportBatch, batch_id)


# ---- extraction -------------------------------------------------------------

async def test_extraction_records_every_proposal_as_a_draft(app, furnished, extraction):
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        items = await magic_import.items_for(session, batch)
    assert batch.status == "proposed"
    assert [i.kind for i in items] == ["event", "event", "chore", "list_item", "meal"]


async def test_codes_are_per_kind_and_stable(app, furnished, extraction):
    """
    The codes an emailed proposal prints. They have to be unique within a batch
    and readable — E1/E2 for the two events, C1 for the only chore.
    """
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        items = await magic_import.items_for(session, batch)
    assert [i.code for i in items] == ["E1", "E2", "C1", "L1", "M1"]


async def test_nothing_is_written_to_a_real_table_by_extraction(app, furnished,
                                                                extraction):
    """The whole safety property: proposing is not creating."""
    await _extract(furnished)
    async with sessionmaker()() as session:
        for model in (CalendarEvent, Chore, ListItem, Sitting):
            assert (await session.execute(select(model))).scalars().all() == []


async def test_low_confidence_is_proposed_but_not_preselected(app, furnished,
                                                              extraction):
    """
    Aggressive extraction, gated selection. A maybe-item is offered unticked
    rather than withheld — one click to dismiss, versus a missed appointment.
    """
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        items = {i.code: i for i in await magic_import.items_for(session, batch)}
    assert items["L1"].confidence == 0.5
    assert magic_import.preselected(items["L1"]) is False
    assert magic_import.preselected(items["E1"]) is True


async def test_the_source_quote_is_kept_for_every_item(app, furnished, extraction):
    """The only way to tell a misreading from a hallucination afterwards."""
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        items = await magic_import.items_for(session, batch)
    assert all(i.source_quote for i in items)


async def test_which_model_ran_is_recorded_on_the_batch(app, furnished, extraction):
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (_, batch):
        assert (batch.model_provider, batch.model_name) == ("local", "gemma4:12b")


async def test_an_image_is_sent_as_an_image(app, furnished, extraction, monkeypatch):
    await _extract(furnished)
    assert llm_service.run.images == [b"fake-jpeg"]


async def test_the_stable_instructions_are_sent_apart_from_the_changing_ones(
        app, furnished, extraction):
    """
    The split is what makes upstream caching possible at all (#129): caching is
    a prefix match, and today's date used to sit in the first line — one byte
    that changes daily, invalidating every instruction after it.

    Pinned because the failure is silent and expensive rather than loud: fold
    the date back into the system half and nothing breaks, no test fails, and
    every import quietly pays full price for the same instructions forever.
    """
    from skylight_local.services.magic_import import SYSTEM_PROMPT

    await _extract(furnished)
    assert llm_service.run.system == SYSTEM_PROMPT
    assert "Today is" not in llm_service.run.system
    assert "Today is" in llm_service.run.prompt


async def test_unusable_proposals_are_dropped_not_surfaced(app, furnished,
                                                           extraction):
    extraction[:] = [{"kind": "wormhole", "summary": "x"},
                     {"kind": "event", "summary": ""},
                     "not even a dict",
                     FLYER[0]]
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        items = await magic_import.items_for(session, batch)
    assert [i.code for i in items] == ["E1"]


async def test_a_failed_extraction_is_a_visible_batch_not_a_lost_request(
        app, furnished, monkeypatch):
    async def boom(session, **kwargs):
        raise RuntimeError("model host unreachable")

    async def fake_resolve(session, *, household_id, task):
        return llm_service.Bound(task=task, provider_name="local", model="m",
                                 provider=object(), credential=None)

    monkeypatch.setattr(llm_service, "run", boom)
    monkeypatch.setattr(llm_service, "resolve", fake_resolve)
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (_, batch):
        assert batch.status == "failed" and "unreachable" in batch.error


async def test_no_bound_model_fails_the_batch_with_the_fix_in_it(app, furnished,
                                                                 monkeypatch):
    async def none(session, *, household_id, task):
        return None

    monkeypatch.setattr(llm_service, "resolve", none)
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (_, batch):
        assert batch.status == "failed" and "Settings" in batch.error


# ---- review -----------------------------------------------------------------

async def test_unmentioned_items_do_not_commit(app, furnished, extraction):
    """
    What makes a deleted line in an email reply mean "no". The reply cannot
    carry a rejection for something it no longer contains.
    """
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("E1", "accept")])
        result = await magic_import.commit(session, batch)
        await session.commit()
    assert result["committed"] == 1

    async with sessionmaker()() as s:
        events = (await s.execute(select(CalendarEvent))).scalars().all()
    assert [e.summary for e in events] == ["Picture Day"]


async def test_an_edit_replaces_only_the_fields_it_carries(app, furnished,
                                                           extraction):
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [
            Decision("E1", "edit", {"starts_at": "2026-10-14T16:00:00"})])
        await magic_import.commit(session, batch)
        await session.commit()

    async with sessionmaker()() as s:
        event = (await s.execute(select(CalendarEvent))).scalar_one()
    # Stored in UTC, meant as the household's wall clock. This assertion used
    # to read `.hour == 16` against the raw column, which is the bug it now
    # guards: a naive timestamp from a model is local time, not UTC.
    assert _local(event.starts_at).hour == 16
    assert event.location == "Gymnasium"      # untouched by the edit


async def test_a_time_from_the_model_is_the_households_wall_clock(
        app, furnished, extraction):
    """
    8:30am on a flyer means 8:30am to the household, not 08:30Z.

    `SYSTEM_PROMPT` asks the model for "ISO 8601 local wall-clock" precisely
    because a flyer says "8:30am" and has no offset to give. Reading that as
    UTC shifted every imported event by the household's offset -- found live on
    2026-08-25, when an 8:30am climbing session landed at 4:30am, which is
    exactly UTC-4.
    """
    extraction[:] = [{
        "kind": "event", "summary": "Climbing",
        "starts_at": "2026-08-26T08:30:00", "ends_at": "2026-08-26T10:00:00",
        "all_day": False, "rrule": None, "location": None, "notes": None,
        "assignee": None, "list_name": None, "confidence": 0.9,
        "source_quote": "Climbing 8:30am"}]
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("E1", "accept")])
        await magic_import.commit(session, batch)
        await session.commit()

    async with sessionmaker()() as s:
        event = (await s.execute(select(CalendarEvent))).scalar_one()
    assert _local(event.starts_at).hour == 8
    assert _local(event.starts_at).minute == 30
    assert _local(event.ends_at).hour == 10
    # 8:30 New York is 12:30 UTC, and the column stores UTC **naive** —
    # so read it directly rather than converting, which would apply the
    # offset a second time.
    assert event.starts_at.hour == 12


async def test_an_all_day_item_keeps_its_date(app, furnished, extraction):
    """
    The same bug moved all-day items a whole day.

    A bare `T00:00:00` read as UTC is 8pm the previous evening in New York, so
    the *date* came out wrong -- the one field an all-day event is entirely
    about.
    """
    extraction[:] = [{
        "kind": "event", "summary": "Picture day",
        "starts_at": "2026-09-05T00:00:00", "ends_at": None, "all_day": True,
        "rrule": None, "location": None, "notes": None, "assignee": None,
        "list_name": None, "confidence": 0.9, "source_quote": "Picture day"}]
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("E1", "accept")])
        await magic_import.commit(session, batch)
        await session.commit()

    async with sessionmaker()() as s:
        event = (await s.execute(select(CalendarEvent))).scalar_one()
    assert _local(event.starts_at).date() == dt.date(2026, 9, 5)


async def test_codes_are_matched_case_insensitively(app, furnished, extraction):
    """An email reply is typed by a person; `e1` has to mean `E1`."""
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        touched = await magic_import.decide(session, batch,
                                            [Decision(" e1 ", "accept")])
    assert [t.code for t in touched] == ["E1"]


async def test_an_unknown_code_in_a_reply_is_ignored(app, furnished, extraction):
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        assert await magic_import.decide(session, batch,
                                         [Decision("Z9", "accept")]) == []


async def test_a_committed_batch_cannot_be_reviewed_again(app, furnished,
                                                          extraction):
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("E1", "accept")])
        await magic_import.commit(session, batch)
        with pytest.raises(magic_import.ImportError_):
            await magic_import.decide(session, batch, [Decision("E2", "accept")])


# ---- committing -------------------------------------------------------------

async def test_every_kind_lands_in_its_own_table(app, furnished, extraction):
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [
            Decision(code, "accept") for code in ("E1", "E2", "C1", "L1", "M1")])
        result = await magic_import.commit(session, batch)
        await session.commit()
    assert result == {"committed": 5, "failed": 0}

    async with sessionmaker()() as s:
        assert len((await s.execute(select(CalendarEvent))).scalars().all()) == 2
        assert len((await s.execute(select(Chore))).scalars().all()) == 1
        assert len((await s.execute(select(ListItem))).scalars().all()) == 1
        assert len((await s.execute(select(Sitting))).scalars().all()) == 1


async def test_a_recurrence_survives_the_commit(app, furnished, extraction):
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("E2", "accept")])
        await magic_import.commit(session, batch)
        await session.commit()
    async with sessionmaker()() as s:
        event = (await s.execute(select(CalendarEvent))).scalar_one()
    assert "FREQ=WEEKLY" in event.rrule


async def test_one_bad_item_does_not_cost_the_good_ones(app, furnished, extraction):
    """
    The rule the module exists to enforce: a term calendar must not fail to
    import because one line named a cousin.
    """
    extraction[:] = [FLYER[0],
                     {**FLYER[2], "assignee": "Nobody By That Name"},
                     FLYER[4]]
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [
            Decision(c, "accept") for c in ("E1", "C1", "M1")])
        result = await magic_import.commit(session, batch)
        await session.commit()
    assert result == {"committed": 2, "failed": 1}

    async with _batch(batch_id) as (session, batch):
        items = {i.code: i for i in await magic_import.items_for(session, batch)}
    assert items["C1"].status == "failed"
    assert "Nobody By That Name" in items["C1"].error


async def test_an_unnamed_chore_goes_to_the_only_profile(app, furnished, extraction):
    extraction[:] = [{**FLYER[2], "assignee": None}]
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("C1", "accept")])
        assert (await magic_import.commit(session, batch))["committed"] == 1
        await session.commit()


async def test_an_unnamed_chore_is_up_for_grabs_rather_than_a_failure(
        app, furnished, extraction):
    """
    #158 made null the unowned state, so "nobody was named" has a legal answer
    and no longer has to be refused. This used to fail, which cost a real
    import four chores off one flyer — the flyer named nobody, which was the
    truthful reading of it.

    Asserted on `category_id is None` rather than on a count, because the
    failure mode being fixed produced a *plausible* count: the events landed
    and only the chores were missing.
    """
    async with sessionmaker()() as s:
        s.add(Category(household_id=furnished.id, label="Alex"))
        await s.commit()

    extraction[:] = [{**FLYER[2], "assignee": None}]
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("C1", "accept")])
        assert (await magic_import.commit(session, batch)) == {"committed": 1,
                                                               "failed": 0}
        await session.commit()

    async with sessionmaker()() as s:
        chore = (await s.execute(select(Chore))).scalars().one()
    assert chore.category_id is None
    assert chore.summary == "Walk the dog"
    # And the flag has to agree (#180). Asserting only the null above let the
    # row through with `up_for_grabs = 0`: owned by nobody and up for grabs by
    # nobody, which the client renders in no column at all. The import was
    # "fixed" by #158 and the chores it created were invisible on the frame.
    assert chore.up_for_grabs is True, \
        "an unassigned chore must say so in the column, or it renders nowhere"
    # And group/series, which this constructor also has to set by hand (#180).
    # `chores.create` explains why nulls here are not cosmetic: the client's
    # serialiser drops the row and one bad row fails the WHOLE list, so the
    # frame answers "Chores could not be loaded!". Harmless only while the
    # chore was also unflagged and therefore never rendered.
    assert chore.group == str(chore.id)
    assert chore.series == str(chore.id)


# ---- whose import is this ---------------------------------------------------

async def _profiles(household, *labels) -> dict[str, int]:
    """Add profiles and hand back their ids by label."""
    async with sessionmaker()() as session:
        for label in labels:
            session.add(Category(household_id=household.id, label=label))
        await session.commit()
        rows = (await session.execute(
            select(Category).where(Category.household_id == household.id)
        )).scalars().all()
        return {r.label: r.id for r in rows}


async def _committed_profiles(event_id: int) -> list[int]:
    async with sessionmaker()() as session:
        return [r.category_id for r in (await session.execute(
            select(EventCategory).where(EventCategory.event_id == event_id)
        )).scalars().all()]


async def test_an_event_lands_on_the_profile_the_reviewer_chose(app, furnished,
                                                                extraction):
    """
    The gap this closes: `_commit_event` never wrote the join at all, so every
    imported event belonged to nobody and could not be filtered to the child it
    was for. A real school calendar put seventy-two of them on the family
    calendar unowned.
    """
    ids = await _profiles(furnished, "Riley")
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [
            Decision("E1", "edit", {"category_id": ids["Riley"]})])
        await magic_import.commit(session, batch)
        await session.commit()

    async with sessionmaker()() as s:
        event = (await s.execute(
            select(CalendarEvent).where(CalendarEvent.summary == "Picture Day")
        )).scalar_one()
    assert await _committed_profiles(event.id) == [ids["Riley"]]


async def test_an_event_nobody_assigned_still_belongs_to_nobody(app, furnished,
                                                                extraction):
    """The feature is opt-in: an import that says nothing commits as before."""
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("E1", "accept")])
        await magic_import.commit(session, batch)
        await session.commit()

    async with sessionmaker()() as s:
        event = (await s.execute(
            select(CalendarEvent).where(CalendarEvent.summary == "Picture Day")
        )).scalar_one()
    assert await _committed_profiles(event.id) == []


async def test_the_person_beats_the_name_the_model_read(app, furnished,
                                                        extraction):
    """
    `assignee` is the model's reading of a name on the page; `category_id` is a
    person saying whose it is. They disagree often and the person wins — the
    flyer here says "Sam" and the reviewer says Riley.
    """
    ids = await _profiles(furnished, "Riley")
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [
            Decision("C1", "edit", {"category_id": ids["Riley"]})])
        await magic_import.commit(session, batch)
        await session.commit()

    async with sessionmaker()() as s:
        chore = (await s.execute(select(Chore))).scalars().one()
    assert chore.category_id == ids["Riley"]
    assert chore.up_for_grabs is False


async def test_a_profile_from_another_household_is_refused(app, furnished,
                                                           extraction):
    """
    Refused at review, not at commit: at commit it would be one failed item
    among seventy-five successes, in a list nobody re-reads.

    Also the access check. `category_id` arrives from a client, and without the
    household comparison a guessed id would file this household's import under
    a stranger's profile.
    """
    from skylight_local.models import Household
    async with sessionmaker()() as session:
        other = Household(name="Next Door", timezone="America/New_York")
        session.add(other)
        await session.flush()
        stranger = Category(household_id=other.id, label="Someone Else")
        session.add(stranger)
        await session.commit()
        stranger_id = stranger.id

    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        with pytest.raises(magic_import.UnknownProfile, match="No such profile"):
            await magic_import.decide(session, batch, [
                Decision("E1", "edit", {"category_id": stranger_id})])


async def test_a_profile_on_a_kind_that_cannot_have_one_is_refused(
        app, furnished, extraction):
    """
    A list item belongs to a list and a meal to a date. Accepting a profile and
    then dropping it silently is the failure this whole feature exists to fix,
    so it is refused out loud.
    """
    ids = await _profiles(furnished, "Riley")
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        with pytest.raises(magic_import.UnknownProfile, match="cannot belong"):
            await magic_import.decide(session, batch, [
                Decision("L1", "edit", {"category_id": ids["Riley"]})])


async def test_undoing_an_assigned_import_takes_the_join_rows_with_it(
        app, furnished, extraction):
    """
    Nothing here created a join row before, so undo got away with deleting the
    event alone. Now it would leave a link pointing at a row that is gone.
    """
    ids = await _profiles(furnished, "Riley")
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [
            Decision(c, "edit", {"category_id": ids["Riley"]})
            for c in ("E1", "E2")])
        await magic_import.commit(session, batch)
        await session.commit()

    async with _batch(batch_id) as (session, batch):
        removed = await magic_import.undo(session, batch)
        await session.commit()

    assert removed == 2
    async with sessionmaker()() as s:
        assert (await s.execute(select(EventCategory))).scalars().all() == []
        assert (await s.execute(select(CalendarEvent))).scalars().all() == []


async def test_a_chore_naming_somebody_unknown_still_fails(app, furnished,
                                                           extraction):
    """
    The half of the old rule that keeps its reason. Turning an unmatched name
    into Up For Grabs would drop information the flyer actually gave, which is
    the same mistake as assigning it to the wrong child, pointing the other
    way.
    """
    extraction[:] = [{**FLYER[2], "assignee": "Nobody By That Name"}]
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("C1", "accept")])
        assert (await magic_import.commit(session, batch))["failed"] == 1
        items = await magic_import.items_for(session, batch)
    assert "Nobody By That Name" in items[0].error


async def test_a_household_with_no_profiles_can_still_import_a_chore(
        app, household, extraction):
    """
    Previously blocked outright — "no profiles to assign a chore to" — which
    was the same NOT NULL constraint talking. An unowned chore is a legal row.
    """
    extraction[:] = [{**FLYER[2], "assignee": None}]
    batch_id = await _extract(household)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("C1", "accept")])
        assert (await magic_import.commit(session, batch))["committed"] == 1
        await session.commit()

    async with sessionmaker()() as s:
        assert (await s.execute(select(Chore))).scalars().one().category_id is None


async def test_a_list_item_falls_back_to_the_default_grocery_list(app, furnished,
                                                                  extraction):
    extraction[:] = [{**FLYER[3], "list_name": None}]
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("L1", "accept")])
        await magic_import.commit(session, batch)
        await session.commit()
    async with sessionmaker()() as s:
        item = (await s.execute(select(ListItem))).scalar_one()
        target = await s.get(ListModel, item.list_id)
    assert target.default_grocery_list is True


async def test_importing_never_invents_a_list(app, furnished, extraction):
    """
    A list the household does not have does not become one.

    An unwanted list is durable structure somebody has to tidy up, so the item
    falls back to the default list instead — visible, one click to move or
    delete. Losing the item would be the worse failure: nobody goes looking for
    something that silently did not import.
    """
    extraction[:] = [{**FLYER[3], "list_name": "Camping Gear"}]
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("L1", "accept")])
        assert (await magic_import.commit(session, batch))["committed"] == 1
        await session.commit()

    async with sessionmaker()() as s:
        lists = (await s.execute(select(ListModel))).scalars().all()
        item = (await s.execute(select(ListItem))).scalar_one()
    assert [l.label for l in lists] == ["Groceries"]
    assert item.list_id == lists[0].id


async def test_a_named_list_with_no_default_to_fall_back_on_fails(app, household,
                                                                 extraction):
    """
    With nowhere sensible to put it, refusing beats picking an arbitrary list.
    """
    async with sessionmaker()() as s:
        s.add(ListModel(household_id=household.id, label="Chores",
                        default_grocery_list=False))
        await s.commit()

    extraction[:] = [{**FLYER[3], "list_name": "Camping Gear"}]
    batch_id = await _extract(household)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("L1", "accept")])
        assert (await magic_import.commit(session, batch))["failed"] == 1
        items = await magic_import.items_for(session, batch)
    assert "Camping Gear" in items[0].error


async def test_an_event_with_no_readable_date_fails_that_item_only(app, furnished,
                                                                   extraction):
    extraction[:] = [{**FLYER[0], "starts_at": None}, FLYER[4]]
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("E1", "accept"),
                                                   Decision("M1", "accept")])
        assert (await magic_import.commit(session, batch)) == {"committed": 1,
                                                               "failed": 1}


async def test_the_reply_token_is_spent_on_commit(app, furnished, extraction):
    """
    The proposal has been answered, so the reply address must stop being an
    authority over this household.
    """
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        assert batch.reply_token
        await magic_import.decide(session, batch, [Decision("E1", "accept")])
        await magic_import.commit(session, batch)
        await session.commit()
    async with _batch(batch_id) as (_, batch):
        assert batch.reply_token is None


async def test_committing_twice_is_refused(app, furnished, extraction):
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("E1", "accept")])
        await magic_import.commit(session, batch)
        with pytest.raises(magic_import.ImportError_, match="already"):
            await magic_import.commit(session, batch)


# ---- undo -------------------------------------------------------------------

async def test_undo_removes_exactly_what_the_batch_created(app, furnished,
                                                           extraction):
    async with sessionmaker()() as s:
        s.add(CalendarEvent(household_id=furnished.id, uid="pre-existing",
                            summary="Dentist",
                            starts_at=__import__("datetime").datetime(
                                2026, 9, 1, 9, tzinfo=__import__("datetime").timezone.utc),
                            all_day=False, status="approved"))
        await s.commit()

    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [
            Decision(c, "accept") for c in ("E1", "E2", "C1", "L1", "M1")])
        await magic_import.commit(session, batch)
        await session.commit()

    async with _batch(batch_id) as (session, batch):
        removed = await magic_import.undo(session, batch)
        await session.commit()
    assert removed == 5

    async with sessionmaker()() as s:
        events = (await s.execute(select(CalendarEvent))).scalars().all()
        assert [e.summary for e in events] == ["Dentist"]
        assert (await s.execute(select(Chore))).scalars().all() == []
        assert (await s.execute(select(Sitting))).scalars().all() == []


async def test_undo_is_refused_before_commit(app, furnished, extraction):
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        with pytest.raises(magic_import.ImportError_, match="committed"):
            await magic_import.undo(session, batch)


async def test_an_undone_batch_cannot_be_recommitted(app, furnished, extraction):
    batch_id = await _extract(furnished)
    async with _batch(batch_id) as (session, batch):
        await magic_import.decide(session, batch, [Decision("E1", "accept")])
        await magic_import.commit(session, batch)
        await magic_import.undo(session, batch)
        with pytest.raises(magic_import.ImportError_, match="undone"):
            await magic_import.commit(session, batch)


# ---- a calendar file, which needs no model at all (#162) --------------------

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Pine Hollow Elementary//EN
BEGIN:VEVENT
UID:picture-day-2026
DTSTART;TZID=America/New_York:20261014T090000
DTEND;TZID=America/New_York:20261014T100000
SUMMARY:Picture Day
LOCATION:Gymnasium
DESCRIPTION:Bring the order form.
END:VEVENT
BEGIN:VEVENT
UID:early-release-2026
DTSTART;VALUE=DATE:20261016
SUMMARY:Early release
RRULE:FREQ=WEEKLY;BYDAY=FR;COUNT=3
END:VEVENT
END:VCALENDAR
"""


async def _ics_batch(household, blob=None, name="term.ics",
                     media_type="text/calendar"):
    async with sessionmaker()() as session:
        batch = await magic_import.extract(
            session, household_id=household.id,
            blob=(blob if blob is not None else ICS.encode()),
            media_type=media_type, filename=name)
        await session.commit()
        return batch.id


async def test_an_ics_is_read_without_a_model(app, furnished):
    """
    Note there is no `extraction` fixture here: **nothing is bound.** A DTSTART
    is a fact, and making an invite unimportable until somebody configures a
    model would be a poor trade for a file that is already the answer.
    """
    batch_id = await _ics_batch(furnished)
    async with _batch(batch_id) as (session, batch):
        items = await magic_import.items_for(session, batch)
        assert batch.status == "proposed"
        assert batch.model_name is None
        assert [i.code for i in items] == ["E1", "E2"]

        first = json.loads(items[0].payload)
        assert first["summary"] == "Picture Day"
        assert first["starts_at"] == "2026-10-14T09:00:00"   # local wall clock
        assert first["ends_at"] == "2026-10-14T10:00:00"
        assert first["location"] == "Gymnasium"
        assert first["notes"] == "Bring the order form."
        assert items[0].confidence == 1.0


async def test_a_repeating_event_keeps_its_rule(app, furnished):
    batch_id = await _ics_batch(furnished)
    async with _batch(batch_id) as (session, batch):
        second = json.loads(
            (await magic_import.items_for(session, batch))[1].payload)
    assert second["all_day"] is True
    assert "FREQ=WEEKLY" in (second["rrule"] or "")


async def test_an_ics_that_arrives_as_octet_stream_is_still_a_calendar(
        app, furnished):
    """How a mail client actually sends one."""
    batch_id = await _ics_batch(furnished, media_type="application/octet-stream",
                                name="invite.ics")
    async with _batch(batch_id) as (session, batch):
        assert batch.status == "proposed"
        assert len(await magic_import.items_for(session, batch)) == 2


async def test_an_empty_calendar_is_an_answer_not_a_failure(app, furnished):
    blob = b"BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n"
    batch_id = await _ics_batch(furnished, blob=blob)
    async with _batch(batch_id) as (session, batch):
        assert batch.status == "proposed"
        assert await magic_import.items_for(session, batch) == []
        assert "no events" in (batch.error or "")


async def test_rubbish_that_claims_to_be_a_calendar_fails_visibly(app, furnished):
    batch_id = await _ics_batch(furnished, blob=b"this is not a calendar")
    async with _batch(batch_id) as (session, batch):
        assert batch.status == "failed"
        assert batch.error


# ---- a link, fetched by the server (#162) -----------------------------------

def test_a_page_becomes_the_text_a_person_would_read():
    html = ("<html><head><style>b{color:red}</style></head><body>"
            "<h1>Fun Run</h1><p>Saturday 15 Aug, 9am</p>"
            "<script>track()</script><p>Field &amp; track</p></body></html>")
    text = magic_import.readable(html)
    assert "Fun Run" in text and "Saturday 15 Aug, 9am" in text
    assert "Field & track" in text          # entities decoded
    assert "track()" not in text and "color:red" not in text


@pytest.mark.parametrize("url", [
    "ftp://example.com/x.ics",
    "http://127.0.0.1:8000/x",
    "http://localhost/x",
    "http://169.254.169.254/latest/meta-data/",
])
def test_the_server_refuses_to_fetch_things_on_its_own_network(url):
    """
    The link arrives from an email; the fetch happens on a host that can reach
    the model box and the rest of the LAN. A URL is fetched because it is
    public, not because it parses.
    """
    with pytest.raises(magic_import.ImportError_):
        magic_import._safe_url(url)


def test_an_ordinary_link_is_allowed():
    assert magic_import._safe_url("https://example.com/term.ics").startswith("https://")


def test_webcal_is_https_underneath():
    """How a school actually publishes a subscribe link."""
    assert magic_import._safe_url("webcal://example.com/term.ics") == \
        "https://example.com/term.ics"


# ---- the helper cannot be misused (#152) ------------------------------------

def test_batch_hands_back_a_session_that_closes_itself():
    """
    Pins the shape, not the behaviour underneath it.

    `_batch` used to return an already-*used* session — `session.get` checks a
    connection out of the pool — and trust each of its thirty-seven callers to
    `async with` it. Four forgot, and the leaks surfaced as `SAWarning`s
    blamed on whichever test triggered the collection rather than the one at
    fault, which is most of why they were annoying to chase.

    Returning a bare session again would compile, pass, and quietly reopen
    that hole, so the contract is asserted rather than assumed.
    """
    from contextlib import _AsyncGeneratorContextManager

    made = _batch(1)
    assert isinstance(made, _AsyncGeneratorContextManager), (
        "_batch must be an async context manager so no caller can take a "
        "session without giving it back")
    assert not hasattr(made, "__await__"), "and must not be awaitable directly"
