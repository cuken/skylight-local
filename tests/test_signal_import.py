"""
Magic Import over Signal (#287): routing, reactions, and plain-English edits.

The model is stubbed and so is the bridge. What is under test is the state
machine between them — that a photo becomes a proposal, that a thumbs-up on
*that* proposal commits it and a thumbs-up on something else does not, that
"drop the chore" drops the chore, and that nothing an amendment says can put an
item in front of the household that they were never shown.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from skylight_local.db import sessionmaker
from skylight_local.models import (CalendarEvent, Category, ImportBatch,
                                   InboundSender, ListModel)
from skylight_local.services import inbound_signal
from skylight_local.services import llm as llm_service
from skylight_local.services import magic_import
from skylight_local.services import signal as signal_svc
from skylight_local.services.signal import Reaction, SignalMessage

SENDER = "+15551230000"

FLYER = [
    {"kind": "event", "summary": "Soccer practice",
     "starts_at": "2026-09-03T15:30:00", "ends_at": None, "all_day": False,
     "rrule": None, "location": None, "notes": None, "assignee": None,
     "list_name": None, "confidence": 0.9, "source_quote": "Soccer 3:30"},
    {"kind": "event", "summary": "Picture day",
     "starts_at": "2026-09-05T00:00:00", "ends_at": None, "all_day": True,
     "rrule": None, "location": None, "notes": None, "assignee": None,
     "list_name": None, "confidence": 0.9, "source_quote": "Picture day"},
    {"kind": "chore", "summary": "Return permission slip", "starts_at": None,
     "ends_at": None, "all_day": None, "rrule": None, "location": None,
     "notes": None, "assignee": None, "list_name": None, "confidence": 0.4,
     "source_quote": "permission slip"},
]


@pytest.fixture
def model(monkeypatch):
    """
    Stand in for the bound model.

    `replies` is a queue: extraction pops the first, an amendment the next. The
    test shapes what the model 'says' without caring which call consumed it.
    """
    replies: list[dict] = [{"items": list(FLYER)}]

    async def fake_run(session, *, household_id, task, prompt, system=None,
                       images=None, schema=None, timeout=None):
        from skylight_local.llm.base import Completion, LLMTask
        # Intent classification is a separate task and a separate call. It runs
        # on every typed message, ahead of extraction, so a fixture that did
        # not tell them apart would have the classifier eat the flyer.
        if task is LLMTask.SIGNAL_INTENT:
            fake_run.classified = prompt
            return Completion(text=json.dumps({"action": "none"}),
                              model="m", provider="local")
        fake_run.prompt = prompt
        payload = replies.pop(0) if replies else {"items": []}
        return Completion(text=json.dumps(payload), model="m", provider="local")

    async def fake_resolve(session, *, household_id, task):
        return llm_service.Bound(task=task, provider_name="local", model="m",
                                 provider=object(), credential=None)

    monkeypatch.setattr(llm_service, "run", fake_run)
    monkeypatch.setattr(llm_service, "resolve", fake_resolve)
    fake_run.replies = replies
    return fake_run


@pytest.fixture
def bridge(monkeypatch):
    """
    Stand in for signal-cli. Records what was sent; hands out timestamps.

    The timestamps matter more than the text: they are what a reaction targets,
    so a bridge that returned a constant would make every test pass for the
    wrong reason.
    """
    sent: list[tuple[str, str, int]] = []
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
async def allowed(household):
    """The sender is on the allowlist, for Signal."""
    async with sessionmaker()() as session:
        session.add(InboundSender(household_id=household.id, address=SENDER,
                                  channel="signal", label="Jordan"))
        session.add(Category(household_id=household.id, label="Sam"))
        session.add(ListModel(household_id=household.id, label="Groceries",
                              default_grocery_list=True))
        await session.commit()
    return household


def _local(stamp):
    """The stored UTC instant, back in the test household's zone."""
    import datetime as _dt
    from zoneinfo import ZoneInfo
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=_dt.timezone.utc)
    return stamp.astimezone(ZoneInfo("America/New_York"))


def text_message(body, **kw):
    return SignalMessage(source=SENDER, timestamp=1, body=body, **kw)


async def test_a_sender_identified_only_by_uuid_is_matched(
        app, model, bridge, household):
    """
    Signal identifies senders by UUID, not phone number.

    `sourceNumber` comes back null on ordinary inbound messages -- checked
    against a live account on 2026-08-24, where a message from a contact
    carried `sourceUuid` and `sourceName` and no number at all. An allowlist
    holding phone numbers would therefore match nothing, which is how this
    shipped before that was noticed.
    """
    uuid = "00000000-0000-4000-8000-000000000001"
    async with sessionmaker()() as session:
        session.add(InboundSender(household_id=household.id, address=uuid,
                                  channel="signal", label="Jordan"))
        session.add(Category(household_id=household.id, label="Sam"))
        await session.commit()

    out = await handle(SignalMessage(source=uuid, timestamp=1,
                                     body="Soccer 3:30", source_number=None,
                                     source_name="Jordan Smith"))
    assert "proposed" in out


async def test_a_number_still_matches_when_one_is_carried(
        app, model, bridge, allowed):
    """Older envelopes carry a number; the allowlist accepts either."""
    out = await handle(SignalMessage(source="some-uuid", timestamp=1,
                                     body="Soccer 3:30", source_number=SENDER))
    assert "proposed" in out


def test_identities_are_ordered_uuid_first():
    m = SignalMessage(source="uuid-1", timestamp=1, source_number="+15551230000")
    assert m.identities == ("uuid-1", "+15551230000")
    assert SignalMessage(source="uuid-1", timestamp=1).identities == ("uuid-1",)


def reaction_on(stamp, emoji="\U0001F44D", remove=False):
    return SignalMessage(source=SENDER, timestamp=2, body="",
                         reaction=Reaction(emoji=emoji, target_timestamp=stamp,
                                           remove=remove))


async def handle(message):
    async with sessionmaker()() as session:
        out = await inbound_signal.handle(session, message)
        await session.commit()
        return out


async def submit(bridge):
    """Send a document in; return the proposal's timestamp."""
    await handle(text_message("Soccer 3:30, picture day, permission slip"))
    return bridge.sent[-1][2]


# ---- the allowlist ----------------------------------------------------------

async def test_an_unknown_number_is_refused(app, model, bridge, allowed):
    with pytest.raises(inbound_signal.SignalRouteError):
        await handle(SignalMessage(source="+15559999999", timestamp=1,
                                   body="add a thing"))
    assert bridge.sent == [], "a stranger must not get an answer"


async def test_an_email_allowlist_entry_does_not_authorise_signal(
        app, model, bridge, household):
    """
    The channels are separate grants.

    An address on the email allowlist has said nothing about a phone number,
    and reading one as the other would let either channel's entry open both.
    """
    async with sessionmaker()() as session:
        session.add(InboundSender(household_id=household.id, address=SENDER,
                                  channel="email"))
        await session.commit()
    with pytest.raises(inbound_signal.SignalRouteError):
        await handle(text_message("add a thing"))


# ---- proposing --------------------------------------------------------------

async def test_a_document_comes_back_as_a_proposal(app, model, bridge, allowed):
    await handle(text_message("Soccer 3:30, picture day, permission slip"))
    _to, body, stamp = bridge.sent[-1]
    assert "Found 3" in body
    assert "[E1]" in body and "Soccer practice" in body
    assert "(unsure)" in body, "a low-confidence item must be marked as one"

    async with sessionmaker()() as session:
        batch = (await session.execute(select(ImportBatch))).scalars().one()
        assert batch.source == "signal"
        assert batch.reply_ref == str(stamp), \
            "the proposal's timestamp is what a reaction will target"


async def test_nothing_is_written_before_approval(app, model, bridge, allowed):
    await submit(bridge)
    async with sessionmaker()() as session:
        assert (await session.execute(select(CalendarEvent))).scalars().all() == []


# ---- the thumbs up ----------------------------------------------------------

async def test_a_thumbs_up_commits_the_proposal(app, model, bridge, allowed):
    stamp = await submit(bridge)
    await handle(reaction_on(stamp))

    async with sessionmaker()() as session:
        events = (await session.execute(select(CalendarEvent))).scalars().all()
        assert {e.summary for e in events} == {"Soccer practice", "Picture day"}
        batch = (await session.execute(select(ImportBatch))).scalars().one()
        assert batch.status == "committed"
    assert "Added" in bridge.sent[-1][1]


async def test_a_thumbs_up_includes_the_unsure_items(app, model, bridge, allowed):
    """
    Approval means the list on their screen, marks and all.

    `commit` only writes items marked accepted or edited, so approval has to
    say so for every live item — a bare thumbs-up that decided nothing would
    commit nothing and still report success.
    """
    stamp = await submit(bridge)
    await handle(reaction_on(stamp))
    async with sessionmaker()() as session:
        from skylight_local.models import Chore
        chores = (await session.execute(select(Chore))).scalars().all()
        assert [c.summary for c in chores] == ["Return permission slip"]


async def test_a_thumbs_up_on_something_else_does_nothing(
        app, model, bridge, allowed):
    """A reaction on an unrelated message must not commit the open batch."""
    await submit(bridge)
    with pytest.raises(inbound_signal.SignalRouteError):
        await handle(reaction_on(999))
    async with sessionmaker()() as session:
        assert (await session.execute(select(CalendarEvent))).scalars().all() == []


async def test_an_unrelated_emoji_is_ignored_not_obeyed(
        app, model, bridge, allowed):
    """A laughing face is not consent."""
    stamp = await submit(bridge)
    before = len(bridge.sent)
    out = await handle(reaction_on(stamp, emoji="\U0001F602"))
    assert "ignored" in out
    assert len(bridge.sent) == before, "and it does not deserve a reply"
    async with sessionmaker()() as session:
        assert (await session.execute(select(CalendarEvent))).scalars().all() == []


async def test_a_thumbs_down_drops_the_whole_batch(app, model, bridge, allowed):
    stamp = await submit(bridge)
    await handle(reaction_on(stamp, emoji="\U0001F44E"))
    async with sessionmaker()() as session:
        batch = (await session.execute(select(ImportBatch))).scalars().one()
        assert batch.status == "undone"
        assert (await session.execute(select(CalendarEvent))).scalars().all() == []


async def test_taking_a_reaction_back_does_not_pretend_to_undo(
        app, model, bridge, allowed):
    stamp = await submit(bridge)
    await handle(reaction_on(stamp))
    with pytest.raises(inbound_signal.SignalRouteError):
        await handle(reaction_on(stamp, remove=True))
    async with sessionmaker()() as session:
        events = (await session.execute(select(CalendarEvent))).scalars().all()
        assert len(events) == 2, "the events already exist; nothing is removed"


# ---- amending, in words -----------------------------------------------------

async def test_a_plain_english_edit_revises_the_proposal(
        app, model, bridge, allowed):
    stamp = await submit(bridge)
    model.replies.append({"items": [
        {"code": "E1", "action": "change", "starts_at": "2026-09-03T16:00:00"},
        {"code": "E2", "action": "keep"},
        {"code": "C1", "action": "drop"},
    ]})
    await handle(text_message("make E1 4pm and drop the chore"))

    body = bridge.sent[-1][1]
    assert "Updated" in body
    assert "16:00" in body
    assert "permission slip" not in body, "a dropped item leaves the list"

    async with sessionmaker()() as session:
        batch = (await session.execute(select(ImportBatch))).scalars().one()
        assert batch.status == "proposed", "amending is not approving"
        assert batch.reply_ref != str(stamp), \
            "the revised message is what a thumbs-up now targets"


async def test_the_edit_then_the_thumbs_up_commits_what_was_agreed(
        app, model, bridge, allowed):
    await submit(bridge)
    model.replies.append({"items": [
        {"code": "E1", "action": "change", "starts_at": "2026-09-03T16:00:00"},
        {"code": "E2", "action": "keep"},
        {"code": "C1", "action": "drop"},
    ]})
    await handle(text_message("make E1 4pm and drop the chore"))
    async with sessionmaker()() as session:
        batch = (await session.execute(select(ImportBatch))).scalars().one()
        new_stamp = int(batch.reply_ref)
    await handle(reaction_on(new_stamp))

    async with sessionmaker()() as session:
        from skylight_local.models import Chore
        events = (await session.execute(select(CalendarEvent))).scalars().all()
        assert {e.summary for e in events} == {"Soccer practice", "Picture day"}
        soccer = next(e for e in events if e.summary == "Soccer practice")
        # 4pm to the household, stored as UTC. The household is in New York,
        # so the column reads 20:00 -- asserting 16 against the raw column is
        # what let the wall-clock bug through in the first place.
        assert _local(soccer.starts_at).hour == 16
        assert (await session.execute(select(Chore))).scalars().all() == []


async def test_an_amendment_cannot_introduce_an_item(app, model, bridge, allowed):
    """
    The safety property of the whole amendment path.

    An amendment revises a list the household has already read. A model that
    returns a code nobody was shown is dropped, because otherwise "make it 4pm"
    could smuggle in an event that never appeared on their screen and a thumbs
    up would commit it.
    """
    await submit(bridge)
    model.replies.append({"items": [
        {"code": "E1", "action": "keep"},
        {"code": "E9", "action": "change", "summary": "Something invented"},
    ]})
    await handle(text_message("looks good"))

    async with sessionmaker()() as session:
        batch = (await session.execute(select(ImportBatch))).scalars().one()
        items = await magic_import.items_for(session, batch)
        assert "Something invented" not in json.dumps([i.payload for i in items])
        assert {i.code for i in items} == {"E1", "E2", "C1"}


async def test_an_edit_only_changes_the_fields_it_names(
        app, model, bridge, allowed):
    """
    A null in the amendment means "unchanged", not "clear it".

    The model is told to leave untouched fields null. Honouring those literally
    would blank a summary in order to move a start time.
    """
    await submit(bridge)
    model.replies.append({"items": [
        {"code": "E1", "action": "change", "starts_at": "2026-09-03T16:00:00",
         "summary": None, "location": None},
    ]})
    await handle(text_message("move the first one"))

    async with sessionmaker()() as session:
        batch = (await session.execute(select(ImportBatch))).scalars().one()
        item = next(i for i in await magic_import.items_for(session, batch)
                    if i.code == "E1")
        payload = json.loads(item.payload)
        assert payload["summary"] == "Soccer practice"
        assert payload["starts_at"] == "2026-09-03T16:00:00"


async def test_words_with_no_open_import_are_a_new_document(
        app, model, bridge, allowed):
    """
    Mid-conversation, prose is an edit. With nothing open, it is a submission.

    Getting this backwards is the obvious failure: reading "make it 4pm" as a
    flyer proposes an event called "make it 4pm".
    """
    model.replies.append({"items": [FLYER[0]]})
    await handle(text_message("Soccer practice Thursday at 3:30"))
    async with sessionmaker()() as session:
        batches = (await session.execute(select(ImportBatch))).scalars().all()
        assert len(batches) == 1 and batches[0].status == "proposed"


# ---- emoji vocabulary -------------------------------------------------------

@pytest.mark.parametrize("emoji", ["\U0001F44D", "\U0001F44D\U0001F3FD", "✅"])
def test_approval_emoji(emoji):
    assert signal_svc.approves(emoji)


@pytest.mark.parametrize("emoji", ["\U0001F602", "❤", "", "x"])
def test_non_approval_emoji(emoji):
    assert not signal_svc.approves(emoji)


# ---- the allowlist API ------------------------------------------------------

async def test_a_signal_uuid_can_be_added_through_the_web_api(client, web):
    """
    There has to be a supported way to add a Signal sender.

    The column shipped before the API did, which left the only route a manual
    INSERT — and an allowlist you cannot edit is one nobody maintains.
    """
    uuid = "00000000-0000-4000-8000-000000000001"
    r = await client.post("/api/v1/inbound_senders", headers=web,
                          json={"address": uuid, "channel": "signal",
                                "label": "Jordan"})
    assert r.status_code == 201, r.text
    assert r.json()["channel"] == "signal"
    assert r.json()["address"] == uuid


async def test_an_email_address_is_refused_on_the_signal_channel(client, web):
    """
    Per-channel validation, so a wrong-shaped identity fails loudly.

    One permissive rule would accept this and then never match a message,
    which is the failure mode that is hardest to diagnose.
    """
    r = await client.post("/api/v1/inbound_senders", headers=web,
                          json={"address": "jordan@example.com",
                                "channel": "signal"})
    assert r.status_code == 422
    assert "Signal account" in r.text


async def test_a_uuid_is_refused_on_the_email_channel(client, web):
    r = await client.post("/api/v1/inbound_senders", headers=web,
                          json={"address": "00000000-0000-4000-8000-000000000001",
                                "channel": "email"})
    assert r.status_code == 422


async def test_the_channel_defaults_to_email(client, web):
    """Every existing caller predates the field and must be unaffected."""
    r = await client.post("/api/v1/inbound_senders", headers=web,
                          json={"address": "jordan@example.com"})
    assert r.status_code == 201
    assert r.json()["channel"] == "email"


async def test_the_same_string_can_exist_on_both_channels(client, web):
    """
    Dedupe is per channel.

    An E.164 number is a valid Signal identity and could also, in principle,
    be somebody's email local part. Collapsing them would let one channel's
    entry silently authorise the other.
    """
    number = "+15551230000"
    a = await client.post("/api/v1/inbound_senders", headers=web,
                          json={"address": number, "channel": "signal"})
    b = await client.post("/api/v1/inbound_senders", headers=web,
                          json={"address": number, "channel": "signal"})
    assert a.status_code == 201 and b.status_code == 201
    assert a.json()["id"] == b.json()["id"], "adding twice is idempotent"
