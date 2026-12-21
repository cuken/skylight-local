"""
Magic Import over email (#138) — parsing, routing, rendering and diffing.

Every test drives real RFC 822 bytes through `parse_message`, because the
failures worth catching here are all mail-shaped: a phone client attaching its
signature logo, a bottom-posted reply quoting the original underneath the edit,
a base64 body, a `From:` that says whatever it likes.

No mail server is involved, which is the whole reason `deliver()` takes a
parsed message rather than opening a socket.
"""
from __future__ import annotations

import json
from email.message import EmailMessage

import pytest
from sqlalchemy import select

from skylight_local.db import sessionmaker
from skylight_local.models import (Category, ImportBatch, InboundSender,
                                   ListModel)
from skylight_local.services import inbound_mail, llm as llm_service
from skylight_local.services import magic_import
from skylight_local.services.inbound_mail import (InboundMessage, MailError,
                                                  diff_reply, parse_message,
                                                  render_proposal,
                                                  render_receipt)

FLYER = [
    {"kind": "event", "summary": "Picture Day", "starts_at": "2026-10-14T09:00:00",
     "ends_at": "2026-10-14T10:00:00", "all_day": False, "rrule": None,
     "location": "Gymnasium", "notes": None, "assignee": None, "list_name": None,
     "confidence": 0.95, "source_quote": "October 14"},
    {"kind": "event", "summary": "Bake sale", "starts_at": "2026-10-20T08:00:00",
     "ends_at": None, "all_day": False, "rrule": None, "location": None,
     "notes": None, "assignee": None, "list_name": None, "confidence": 0.4,
     "source_quote": "maybe a bake sale"},
    {"kind": "chore", "summary": "Walk the dog", "starts_at": None,
     "ends_at": None, "all_day": None, "rrule": "FREQ=DAILY", "location": None,
     "notes": None, "assignee": "Sam", "list_name": None, "confidence": 0.9,
     "source_quote": "walk the dog"},
]


@pytest.fixture
def extraction(monkeypatch):
    proposed = list(FLYER)

    async def fake_run(session, *, household_id, task, prompt, system=None,
                       images=None, schema=None, timeout=None):
        from skylight_local.llm.base import Completion
        fake_run.prompt = prompt
        fake_run.images = images
        return Completion(text=json.dumps({"items": proposed}),
                          model="gemma4:12b", provider="local")

    async def fake_resolve(session, *, household_id, task):
        return llm_service.Bound(task=task, provider_name="local",
                                 model="gemma4:12b", provider=object(),
                                 credential=None)

    monkeypatch.setattr(llm_service, "run", fake_run)
    monkeypatch.setattr(llm_service, "resolve", fake_resolve)
    return proposed


@pytest.fixture
async def furnished(household):
    async with sessionmaker()() as session:
        session.add(Category(household_id=household.id, label="Sam"))
        session.add(ListModel(household_id=household.id, label="Groceries",
                              default_grocery_list=True))
        session.add(InboundSender(household_id=household.id,
                                  address="parent@example.com"))
        await session.commit()
    return household


def build(sender="parent@example.com", to="import@skylight.test", subject="Newsletter",
          body="", attachments=(), html=None) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body or "")
    if html:
        msg.add_alternative(html, subtype="html")
    for filename, media_type, content in attachments:
        maintype, _, subtype = media_type.partition("/")
        msg.add_attachment(content, maintype=maintype, subtype=subtype,
                           filename=filename)
    return msg.as_bytes()


PHOTO = ("flyer.jpg", "image/jpeg", b"\xff\xd8" + b"x" * 20_000)
SIGNATURE = ("logo.png", "image/png", b"\x89PNG" + b"y" * 900)


# ---- parsing ----------------------------------------------------------------

def test_a_plain_message_parses_to_sender_body_and_subject():
    got = parse_message(build(body="soccer moved to Thursdays"))
    assert got.sender == "parent@example.com"
    assert "soccer moved" in got.body
    assert got.subject == "Newsletter"


def test_attachments_are_separated_from_the_body():
    got = parse_message(build(body="see attached", attachments=[PHOTO]))
    assert got.body.strip() == "see attached"
    assert [a.filename for a in got.attachments] == ["flyer.jpg"]


def test_a_signature_logo_is_not_mistaken_for_the_document():
    """
    Phone clients attach one to everything, so "the first attachment" is the
    wrong rule and "the first *document*" is the right one.
    """
    got = parse_message(build(body="hi", attachments=[SIGNATURE, PHOTO]))
    assert got.document().filename == "flyer.jpg"


def test_a_message_with_only_a_signature_has_no_document():
    got = parse_message(build(body="hi", attachments=[SIGNATURE]))
    assert got.document() is None


def test_html_is_read_when_there_is_no_plain_part():
    raw = (b"From: parent@example.com\r\nTo: import@skylight.test\r\n"
           b"Subject: Note\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
           b"<p>Pizza on Monday</p><p>Poster board</p>")
    got = parse_message(raw)
    assert "Pizza on Monday" in got.body
    assert "<p>" not in got.body


def test_an_encoded_subject_is_decoded():
    raw = (b"From: parent@example.com\r\nTo: import@skylight.test\r\n"
           b"Subject: =?utf-8?B?U2Nob29sIE5ld3M=?=\r\n\r\nbody")
    assert parse_message(raw).subject == "School News"


def test_the_reply_token_is_read_from_the_recipient():
    got = parse_message(build(to="import+abc123XYZ789@skylight.test"))
    assert got.reply_token() == "abc123XYZ789"


def test_an_ordinary_address_carries_no_token():
    assert parse_message(build(to="import@skylight.test")).reply_token() is None


# ---- submission -------------------------------------------------------------

async def test_an_attachment_is_extracted_from(app, furnished, extraction):
    async with sessionmaker()() as session:
        what, batch = await inbound_mail.deliver(
            session, parse_message(build(body="", attachments=[PHOTO])))
        await session.commit()
    assert what == "submitted"
    assert batch.status == "proposed"
    assert llm_service.run.images is not None


async def test_a_body_only_message_is_itself_the_document(app, furnished,
                                                          extraction):
    """Somebody typing out next week is a perfectly good import."""
    async with sessionmaker()() as session:
        what, batch = await inbound_mail.deliver(
            session, parse_message(build(body="soccer moved to Thursdays at 5")))
        await session.commit()
    assert what == "submitted"
    assert llm_service.run.images is None
    assert "soccer moved to Thursdays" in llm_service.run.prompt


async def test_the_subject_rides_along_with_a_body_only_message(app, furnished,
                                                                extraction):
    """"Soccer schedule" is often the only thing saying what the list below is."""
    async with sessionmaker()() as session:
        await inbound_mail.deliver(session, parse_message(
            build(subject="Soccer schedule", body="Tue 5pm\nThu 5pm")))
        await session.commit()
    assert "Soccer schedule" in llm_service.run.prompt


async def test_with_both_the_attachment_is_read_and_the_body_is_context(
        app, furnished, extraction):
    """
    The rule that motivated the shape. What someone says when forwarding a
    newsletter usually disambiguates it; treating it as a second document would
    have the model extract everything twice and disagree with itself.
    """
    async with sessionmaker()() as session:
        await inbound_mail.deliver(session, parse_message(
            build(body="This is for Sam, ignore the first page",
                  attachments=[PHOTO])))
        await session.commit()
    assert llm_service.run.images == [PHOTO[2]]
    assert "The person who sent this wrote:" in llm_service.run.prompt
    assert "ignore the first page" in llm_service.run.prompt


async def test_an_unknown_sender_is_refused(app, furnished, extraction):
    async with sessionmaker()() as session:
        with pytest.raises(MailError, match="not an allowed sender"):
            await inbound_mail.deliver(session, parse_message(
                build(sender="stranger@example.com", body="add stuff")))


async def test_an_empty_message_is_refused(app, furnished, extraction):
    async with sessionmaker()() as session:
        with pytest.raises(MailError, match="neither a document nor"):
            await inbound_mail.deliver(session, parse_message(build(body="")))


# ---- the proposal email -----------------------------------------------------

async def _proposed(session, household):
    batch = await magic_import.extract(
        session, household_id=household.id, blob=b"x", media_type="image/jpeg",
        source="email", submitted_by="parent@example.com")
    await session.commit()
    return batch, await magic_import.items_for(session, batch)


async def test_the_proposal_groups_by_kind_and_labels_every_line(app, furnished,
                                                                 extraction):
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        body = render_proposal(items)
    assert "EVENTS" in body and "CHORES" in body
    assert "[E1] Picture Day" in body
    assert "[C1] Walk the dog" in body
    assert "Keep the [codes]" in body


async def test_low_confidence_is_marked_but_still_offered(app, furnished,
                                                          extraction):
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        body = render_proposal(items)
    assert "(unsure)" in [l for l in body.splitlines() if "[E2]" in l][0]
    assert "(unsure)" not in [l for l in body.splitlines() if "[E1]" in l][0]


# ---- diffing a reply --------------------------------------------------------

async def test_an_untouched_line_is_an_accept(app, furnished, extraction):
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        reply = render_proposal(items)
        decisions = {d.code: d.action for d in diff_reply(reply, items)}
    assert decisions == {"E1": "accept", "E2": "accept", "C1": "accept"}


async def test_a_deleted_line_is_a_reject(app, furnished, extraction):
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        reply = "\n".join(l for l in render_proposal(items).splitlines()
                          if "[E2]" not in l)
        decisions = {d.code: d.action for d in diff_reply(reply, items)}
    assert decisions["E2"] == "reject"
    assert decisions["E1"] == "accept"


async def test_rewrapping_by_a_mail_client_is_not_an_edit(app, furnished,
                                                          extraction):
    """Whitespace is not intent — treating it as one would re-parse every line."""
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        reply = render_proposal(items).replace(" — ", "   —    ")
        decisions = {d.code: d.action for d in diff_reply(reply, items)}
    assert set(decisions.values()) == {"accept"}


async def test_quoting_and_indentation_survive(app, furnished, extraction):
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        reply = "\n".join("> " + l for l in render_proposal(items).splitlines())
        decisions = {d.code: d.action for d in diff_reply(reply, items)}
    assert decisions["E1"] == "accept"


async def test_a_changed_title_is_an_edit_carrying_the_new_one(app, furnished,
                                                               extraction):
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        reply = render_proposal(items).replace("Picture Day", "School photos")
        edit = next(d for d in diff_reply(reply, items) if d.code == "E1")
    assert edit.action == "edit"
    assert edit.payload["summary"] == "School photos"


async def test_a_changed_time_is_read_back(app, furnished, extraction):
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        line = next(l for l in render_proposal(items).splitlines() if "[E1]" in l)
        reply = render_proposal(items).replace(line, "  [E1] Picture Day — 4:30 PM")
        edit = next(d for d in diff_reply(reply, items) if d.code == "E1")
    assert edit.action == "edit"
    assert edit.payload["starts_at"] == "2026-10-14T16:30:00"
    # The proposal's duration was never asserted by the person editing, and an
    # end before the start is worse than none.
    assert edit.payload["ends_at"] is None


async def test_a_code_we_never_issued_is_ignored(app, furnished, extraction):
    """
    The property that bounds a forged reply: it can only answer what was
    proposed, never introduce anything.
    """
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        reply = render_proposal(items) + "\n  [E9] Transfer the house deeds"
        decisions = diff_reply(reply, items)
    assert {d.code for d in decisions} == {"E1", "E2", "C1"}


async def test_a_bottom_posted_quote_does_not_override_the_edit(app, furnished,
                                                                extraction):
    """
    The copy the person actually touched is the one they typed above the quote.
    """
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        original = render_proposal(items)
        reply = ("  [E1] School photos — 09:00\n\nOn Tuesday you wrote:\n"
                 + "\n".join("> " + l for l in original.splitlines()))
        edit = next(d for d in diff_reply(reply, items) if d.code == "E1")
    assert edit.payload["summary"] == "School photos"


# ---- replying end to end ----------------------------------------------------

async def test_a_reply_applies_its_decisions_to_the_batch(app, furnished,
                                                          extraction):
    async with sessionmaker()() as session:
        batch, items = await _proposed(session, furnished)
        reply = "\n".join(l for l in render_proposal(items).splitlines()
                          if "[E2]" not in l)
        message = parse_message(build(
            to=f"import+{batch.reply_token}@skylight.test", body=reply))
        what, same = await inbound_mail.deliver(session, message)
        await session.commit()
        after = {i.code: i.status for i in await magic_import.items_for(session, same)}
    assert what == "replied"
    # `committed`, not `accepted`: a reply decides *and* applies. It stopped at
    # `accepted` until the fix, and that is precisely the state this assertion
    # used to pin — the drafts looked approved and nothing had been written.
    assert after == {"E1": "committed", "E2": "rejected", "C1": "committed"}


async def test_a_reply_puts_the_accepted_items_on_the_calendar(app, furnished,
                                                               extraction):
    """
    The bug this file did not catch for the life of the feature: replying
    recorded decisions and stopped, so every item went to `accepted`, the batch
    stayed `proposed`, and nothing was ever written. From outside it looked
    like it had worked — the drafts were there and approved.

    Asserting on the *real table* rather than on item status is the point. The
    old test asserted statuses, which were exactly right in the broken version.
    """
    from skylight_local.models import CalendarEvent, Chore

    async with sessionmaker()() as session:
        batch, items = await _proposed(session, furnished)
        message = parse_message(build(
            to=f"import+{batch.reply_token}@skylight.test",
            body=render_proposal(items)))
        await inbound_mail.deliver(session, message)
        await session.commit()

    async with sessionmaker()() as session:
        events = (await session.execute(select(CalendarEvent))).scalars().all()
        chores = (await session.execute(select(Chore))).scalars().all()
        fresh = await session.get(ImportBatch, batch.id)
    assert sorted(e.summary for e in events) == ["Bake sale", "Picture Day"]
    assert [c.summary for c in chores] == ["Walk the dog"]
    assert fresh.status == "committed"


async def test_a_rejected_line_stays_off_the_calendar(app, furnished, extraction):
    from skylight_local.models import CalendarEvent

    async with sessionmaker()() as session:
        batch, items = await _proposed(session, furnished)
        reply = "\n".join(l for l in render_proposal(items).splitlines()
                          if "[E2]" not in l)
        await inbound_mail.deliver(session, parse_message(build(
            to=f"import+{batch.reply_token}@skylight.test", body=reply)))
        await session.commit()

    async with sessionmaker()() as session:
        events = (await session.execute(select(CalendarEvent))).scalars().all()
    assert [e.summary for e in events] == ["Picture Day"]


async def test_replying_twice_cannot_add_the_same_things_twice(app, furnished,
                                                               extraction):
    """
    The replay guard, now exercised end to end. It existed before this fix, but
    only ever ran against a commit the tests performed by hand — the delivery
    path never spent the token, so nothing proved the two fitted together.
    """
    from skylight_local.models import CalendarEvent

    async with sessionmaker()() as session:
        batch, items = await _proposed(session, furnished)
        token = batch.reply_token
        body = render_proposal(items)
        await inbound_mail.deliver(session, parse_message(build(
            to=f"import+{token}@skylight.test", body=body)))
        await session.commit()

        with pytest.raises(MailError, match="unknown or spent"):
            await inbound_mail.deliver(session, parse_message(build(
                to=f"import+{token}@skylight.test", body=body)))

    async with sessionmaker()() as session:
        events = (await session.execute(select(CalendarEvent))).scalars().all()
    assert len(events) == 2


async def test_a_reply_is_authorised_by_its_token_not_its_sender(app, furnished,
                                                                 extraction):
    """
    `From:` is a suggestion. The token in the address is the authority — which
    is also why it must be single-use and time-boxed.
    """
    async with sessionmaker()() as session:
        batch, items = await _proposed(session, furnished)
        message = parse_message(build(
            sender="somebody-else@example.com",
            to=f"import+{batch.reply_token}@skylight.test",
            body=render_proposal(items)))
        what, _ = await inbound_mail.deliver(session, message)
    assert what == "replied"


async def test_the_receipt_says_what_landed_and_what_did_not(app, furnished,
                                                             extraction):
    """
    A reply used to be answered with silence, which is indistinguishable from a
    reply that never arrived. A failure has to be named with its reason — "5
    added" while quietly dropping the sixth is worse than saying nothing.
    """
    async with sessionmaker()() as session:
        batch, items = await _proposed(session, furnished)
        reply = "\n".join(l for l in render_proposal(items).splitlines()
                          if "[E2]" not in l)
        await inbound_mail.deliver(session, parse_message(build(
            to=f"import+{batch.reply_token}@skylight.test", body=reply)))
        await session.commit()
        after = await magic_import.items_for(session, batch)
        # Force one failure so the receipt has to report it.
        failed = next(i for i in after if i.code == "C1")
        failed.status, failed.error = "failed", "Nobody here is called Sam."
        body = render_receipt(after)

    assert "Added 1:" in body and "[E1] Picture Day" in body
    assert "Could not add 1:" in body
    assert "Nobody here is called Sam." in body
    assert "Left out 1, as you asked." in body


def test_a_receipt_for_a_reply_that_kept_nothing_still_says_so():
    assert "every proposal was left out" in render_receipt([])


async def test_an_unknown_token_is_refused(app, furnished, extraction):
    async with sessionmaker()() as session:
        with pytest.raises(MailError, match="unknown or spent"):
            await inbound_mail.deliver(session, parse_message(
                build(to="import+deadbeefdeadbeef@skylight.test", body="[E1] x")))


async def test_a_spent_token_cannot_be_replayed(app, furnished, extraction):
    """`commit()` clears `reply_token`, so a replayed reply lands nowhere."""
    async with sessionmaker()() as session:
        batch, items = await _proposed(session, furnished)
        token = batch.reply_token
        await magic_import.decide(session, batch,
                                  [magic_import.Decision("E1", "accept")])
        await magic_import.commit(session, batch)
        await session.commit()

        with pytest.raises(MailError, match="unknown or spent"):
            await inbound_mail.deliver(session, parse_message(
                build(to=f"import+{token}@skylight.test", body="[E1] x")))


async def test_a_reply_after_expiry_is_refused(app, furnished, extraction):
    import datetime as dt
    async with sessionmaker()() as session:
        batch, items = await _proposed(session, furnished)
        batch.expires_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
        await session.commit()
        with pytest.raises(MailError, match="expired"):
            await inbound_mail.deliver(session, parse_message(
                build(to=f"import+{batch.reply_token}@skylight.test",
                      body=render_proposal(items))))


# ---- folding: what the first real import ran into ---------------------------
#
# 2026-08-12. A household pasted a proposal back verbatim and it was recorded as
# an edit, which then dropped the event's end time. Nothing was mistyped: we put
# a 133-character line on the wire, and the mail client folded it at ~75 before
# sending it back. Read one physical line at a time, the copy that returns is
# genuinely not the copy we sent.


def fold(body: str, width: int = 75) -> str:
    """Fold long lines at a space, the way a mail client does."""
    out = []
    for line in body.splitlines():
        while len(line) > width:
            cut = line.rfind(" ", 0, width)
            if cut <= 0:
                break
            out.append(line[:cut])
            line = line[cut + 1:]
        out.append(line)
    return "\n".join(out)


async def test_a_line_folded_in_transit_is_still_an_accept(app, furnished,
                                                           extraction):
    """The whole bug: a verbatim reply must not read as an edit."""
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        # The fixture's lines are shorter than a real proposal's — the one that
        # broke was 133 characters — so fold tighter to reach the same
        # mechanism: an item whose text continues on the next physical line.
        reply = fold(render_proposal(items), width=40)
        assert any("[E1]" not in l and "Gymnasium" in l
                   for l in reply.splitlines()), "fixture no longer folds"
        decisions = {d.code: d.action for d in diff_reply(reply, items)}
    assert decisions == {"E1": "accept", "E2": "accept", "C1": "accept"}


async def test_a_folded_reply_does_not_quietly_lose_the_end_time(
        app, furnished, extraction):
    """The consequence that made it worth chasing: 8pm became nothing."""
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        decision = next(
            d for d in diff_reply(fold(render_proposal(items), width=40), items)
            if d.code == "E1")
    assert decision.action == "accept"
    assert decision.payload is None or "ends_at" not in decision.payload


async def test_a_folded_reply_that_was_also_quoted_is_still_an_accept(
        app, furnished, extraction):
    """Bottom-posting and folding arrive together, because both are the client."""
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        reply = "\n".join("> " + l
                          for l in fold(render_proposal(items), 40).splitlines())
        decisions = {d.code: d.action for d in diff_reply(reply, items)}
    assert decisions["E1"] == "accept"


async def test_the_next_group_heading_is_not_swallowed_as_a_continuation(
        app, furnished, extraction):
    """
    `CHORES` follows the last event. Joining it onto that event would invent an
    edit out of an untouched reply — the exact failure being fixed, mirrored.
    """
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        reply = "\n".join(l for l in fold(render_proposal(items), 40).splitlines()
                          if l.strip())          # no blank lines to stop on
        decisions = {d.code: d.action for d in diff_reply(reply, items)}
    assert decisions == {"E1": "accept", "E2": "accept", "C1": "accept"}


async def test_a_reparse_that_finds_the_same_time_keeps_the_end_time(
        app, furnished, extraction):
    """
    Editing the title must not cost the end time. The clock is re-read on every
    edit, so the guard has to fire on the start having *moved*, not on having
    been read.
    """
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        line = next(l for l in render_proposal(items).splitlines() if "[E1]" in l)
        reply = render_proposal(items).replace(
            line, line.replace("Picture Day", "School photos"))
        edit = next(d for d in diff_reply(reply, items) if d.code == "E1")
    assert edit.action == "edit"
    assert edit.payload["summary"] == "School photos"
    assert edit.payload["starts_at"] == "2026-10-14T09:00:00"
    assert "ends_at" not in edit.payload          # left as proposed: 10:00


async def test_a_moved_start_still_drops_a_now_meaningless_end(app, furnished,
                                                               extraction):
    """The original reasoning, kept: nobody editing 9am to 4:30pm asserted 10am."""
    async with sessionmaker()() as session:
        _, items = await _proposed(session, furnished)
        line = next(l for l in render_proposal(items).splitlines() if "[E1]" in l)
        reply = render_proposal(items).replace(line, "  [E1] Picture Day — 4:30 PM")
        edit = next(d for d in diff_reply(reply, items) if d.code == "E1")
    assert edit.payload["starts_at"] == "2026-10-14T16:30:00"
    assert edit.payload["ends_at"] is None


def test_the_reply_that_first_broke_this_is_an_accept():
    """
    Captured off the mailbox, byte for byte, 2026-08-12.

    A household pasted the proposal back with nothing changed. We had sent one
    133-character line; what came back was folded at 75 and the second half —
    the address — was on its own line. Read a line at a time, that is an edit,
    and the edit dropped the event's 8pm finish.

    No database here on purpose: the parsing is the thing under test, and this
    reads as what it is — a recorded message and the answer it must produce.
    """
    from dataclasses import dataclass

    @dataclass
    class Item:
        code: str
        payload: str

    item = Item(code="E1", payload=json.dumps({
        "summary": "Harmony in the Park Music Festival",
        "starts_at": "2026-08-15T14:00:00", "ends_at": "2026-08-15T20:00:00",
        "location": "Grace Community Hall, 42 Willow Ln., "
                    "Shelbyville, IL 62565"}))

    reply = (
        "EVENTS\n"
        "  [E1] Harmony in the Park Music Festival — 2026-08-15 14:00 — Grace\n"
        "Community Hall, 42 Willow Ln., Shelbyville, IL 62565\n"
        "\n"
        "On Wed, Aug 12, 2026 at 4:41 PM <calendar-bot@example.com> wrote:\n"
        "\n"
        "> EVENTS\n"
        ">   [E1] Harmony in the Park Music Festival — 2026-08-15 14:00 — Grace\n"
        "> Community Hall, 42 Willow Ln., Shelbyville, IL 62565\n"
        ">\n"
        "> Reply with this list. Delete anything you do not want, edit anything that\n"
        "> is wrong, and send it back.\n"
        "> Keep the [codes] — they are how we match your reply to the right item.\n")

    decisions = diff_reply(reply, [item])
    assert [d.action for d in decisions] == ["accept"]
