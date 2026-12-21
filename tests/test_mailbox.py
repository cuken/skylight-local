"""
The mailbox transport (#138): the polling round, the reply address, and the
real message Cloudflare actually produced.

IMAP and SMTP are stubbed at the two functions that touch the network, so the
suite never reaches Gmail. `tests/fixtures/cloudflare_forwarded_import.eml`
reproduces the header structure of a real message forwarded by an email-routing
service (addresses, hosts and signatures replaced with placeholders): the SRS
`Return-Path`, the `X-Forwarded-To`, and the `To:` that still carries
`+testtoken123` are what the real path does.
"""
from __future__ import annotations

import json
import pathlib

import pytest
from sqlalchemy import select

from skylight_local import mailpoll
from skylight_local.config import settings as cfg
from skylight_local.db import sessionmaker
from skylight_local.models import (Category, ImportBatch, InboundSender,
                                   ListModel)
from skylight_local.services import inbound_mail, llm as llm_service, mailbox
from skylight_local.services.inbound_mail import parse_message

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "cloudflare_forwarded_import.eml"

PROPOSED = [
    {"kind": "event", "summary": "Picture Day", "starts_at": "2026-10-14T09:00:00",
     "ends_at": None, "all_day": False, "rrule": None, "location": "Gymnasium",
     "notes": None, "assignee": None, "list_name": None, "confidence": 0.95,
     "source_quote": "October 14"},
]


@pytest.fixture
def mail_configured(monkeypatch):
    monkeypatch.setattr(cfg, "mail_username", "skylight.mailbox@example.net")
    monkeypatch.setattr(cfg, "mail_password", "app-password")
    monkeypatch.setattr(cfg, "mail_address", "import@example.com")


@pytest.fixture
def extraction(monkeypatch):
    async def fake_run(session, *, household_id, task, prompt, system=None,
                       images=None, schema=None, timeout=None):
        from skylight_local.llm.base import Completion
        return Completion(text=json.dumps({"items": PROPOSED}),
                          model="gemma4:12b", provider="local")

    async def fake_resolve(session, *, household_id, task):
        return llm_service.Bound(task=task, provider_name="local",
                                 model="gemma4:12b", provider=object(),
                                 credential=None)

    monkeypatch.setattr(llm_service, "run", fake_run)
    monkeypatch.setattr(llm_service, "resolve", fake_resolve)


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


@pytest.fixture
def wire(monkeypatch):
    """Stub the two functions that touch the network; record what they saw."""
    state = {"fetched": [], "seen": [], "sent": []}

    async def fake_fetch(cfg, limit=None):
        return list(state["fetched"])

    async def fake_mark_seen(cfg, uid):
        state["seen"].append(uid)

    async def fake_send(cfg, *, to, subject, body, reply_to=None,
                        in_reply_to=None):
        state["sent"].append({"to": to, "subject": subject, "body": body,
                              "reply_to": reply_to})

    monkeypatch.setattr(mailbox, "fetch_unseen", fake_fetch)
    monkeypatch.setattr(mailbox, "mark_seen", fake_mark_seen)
    monkeypatch.setattr(mailbox, "send", fake_send)
    return state


# ---- the real forwarded message --------------------------------------------

def test_the_token_survives_cloudflare_forwarding():
    """
    Captured from the live routing rule, not hand-written.

    This was the one assumption the design could not be shipped on faith:
    Cloudflare's docs say the `+detail` is "captured next in the processing
    chain", which is unambiguous for an Email Worker and vague for a plain
    forward. It arrives in `To:`, intact.
    """
    got = parse_message(FIXTURE.read_bytes())
    assert got.reply_token() == "testtoken123"


def test_the_original_sender_survives_not_the_forwarder():
    """
    What the allowlist matches. If forwarding rewrote `From:` to the mailbox,
    every forwarded message would appear to come from ourselves and the
    allowlist would be meaningless.
    """
    got = parse_message(FIXTURE.read_bytes())
    assert got.sender == "parent@example.com"


def test_srs_return_path_does_not_confuse_the_parser():
    """Cloudflare rewrites Return-Path with SRS; it is not an address we use."""
    got = parse_message(FIXTURE.read_bytes())
    assert "import+testtoken123@example.com" in got.recipients


# ---- the reply address ------------------------------------------------------

def test_the_reply_address_carries_the_token(mail_configured):
    cfg = mailbox.from_settings()
    assert mailbox.reply_address(cfg, "abc123") == "import+abc123@example.com"


def test_the_reply_address_falls_back_to_the_mailbox_itself(monkeypatch):
    """
    Gmail does subaddressing natively, so the whole feature works before any
    custom domain exists — which is what made the DNS step optional.
    """
    monkeypatch.setattr(cfg, "mail_address", "")
    monkeypatch.setattr(cfg, "mail_username", "box@gmail.com")
    monkeypatch.setattr(cfg, "mail_password", "app-password")
    resolved = mailbox.from_settings()
    assert mailbox.reply_address(resolved, "abc123") == "box+abc123@gmail.com"


# ---- a polling round --------------------------------------------------------

def _msg(sender="parent@example.com", to="import@example.com", subject="Flyer",
         body="see attached", attach=True):
    from email.message import EmailMessage
    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    m["Subject"] = subject
    m.set_content(body)
    if attach:
        m.add_attachment(b"\xff\xd8" + b"x" * 20_000, maintype="image",
                         subtype="jpeg", filename="flyer.jpg")
    return m.as_bytes()


async def test_a_submission_is_extracted_and_answered(app, furnished, extraction,
                                                      mail_configured, wire):
    wire["fetched"] = [mailbox.Fetched(uid="7", raw=_msg())]
    result = await mailbox.run_once(sessionmaker())
    assert (result.fetched, result.submitted) == (1, 1)
    assert wire["seen"] == ["7"]

    sent = wire["sent"][0]
    assert sent["to"] == "parent@example.com"
    assert "[E1] Picture Day" in sent["body"]
    # The token is in the address, so replying is the whole interaction — no
    # link to click on a phone at the school gate.
    assert sent["reply_to"].startswith("import+")


async def test_an_unknown_sender_is_refused_and_still_flagged(app, furnished,
                                                              extraction,
                                                              mail_configured, wire):
    """
    An address that is not allowed will not become allowed by being retried
    every two minutes, and auto-replying to it is how a mail loop starts.
    """
    wire["fetched"] = [mailbox.Fetched(uid="9",
                                       raw=_msg(sender="stranger@example.com"))]
    result = await mailbox.run_once(sessionmaker())
    assert result.refused == 1
    assert wire["seen"] == ["9"]
    assert wire["sent"] == []


async def test_a_transient_failure_leaves_the_message_unseen(app, furnished,
                                                             extraction,
                                                             mail_configured,
                                                             wire, monkeypatch):
    """
    The retry that matters. A message we could not process must come back next
    round rather than being silently flagged and lost.
    """
    async def boom(session, message):
        raise RuntimeError("database is having a moment")

    monkeypatch.setattr(inbound_mail, "deliver", boom)
    wire["fetched"] = [mailbox.Fetched(uid="11", raw=_msg())]
    result = await mailbox.run_once(sessionmaker())
    assert result.failed == 1
    assert wire["seen"] == []


async def test_one_bad_message_does_not_stop_the_mailbox_draining(
        app, furnished, extraction, mail_configured, wire):
    wire["fetched"] = [
        mailbox.Fetched(uid="1", raw=_msg(sender="stranger@example.com")),
        mailbox.Fetched(uid="2", raw=_msg()),
    ]
    result = await mailbox.run_once(sessionmaker())
    assert (result.refused, result.submitted) == (1, 1)
    assert wire["seen"] == ["1", "2"]


async def test_a_failed_extraction_is_answered_rather_than_ignored(
        app, furnished, mail_configured, wire, monkeypatch):
    """
    Silence after an email import is indistinguishable from the mail never
    arriving, and somebody will forward it again.
    """
    async def none(session, *, household_id, task):
        return None

    monkeypatch.setattr(llm_service, "resolve", none)
    wire["fetched"] = [mailbox.Fetched(uid="3", raw=_msg())]
    result = await mailbox.run_once(sessionmaker())
    assert result.failed == 1
    assert "could not read" in wire["sent"][0]["subject"].lower()


async def test_a_reply_is_applied_and_needs_no_answer(app, furnished, extraction,
                                                      mail_configured, wire):
    from skylight_local.services import magic_import
    async with sessionmaker()() as session:
        batch = await magic_import.extract(
            session, household_id=furnished.id, blob=b"x",
            media_type="image/jpeg", source="email",
            submitted_by="parent@example.com")
        await session.commit()
        items = await magic_import.items_for(session, batch)
        token, body = batch.reply_token, inbound_mail.render_proposal(items)

    wire["sent"].clear()
    wire["fetched"] = [mailbox.Fetched(
        uid="5", raw=_msg(to=f"import+{token}@example.com", body=body,
                          attach=False))]
    result = await mailbox.run_once(sessionmaker())
    assert result.replied == 1
    assert wire["sent"] == []          # a reply is applied, not replied to

    # And "applied" means applied: the reply commits, so the batch is finished
    # and the proposals are real rows. This assertion is the one that would
    # have caught the reply path never committing at all.
    from skylight_local.models import CalendarEvent
    async with sessionmaker()() as session:
        after = await session.get(ImportBatch, batch.id)
        events = (await session.execute(select(CalendarEvent))).scalars().all()
    assert after.status == "committed"
    assert events


async def test_a_reply_whose_items_would_not_all_commit_says_which(
        app, furnished, extraction, mail_configured, wire, monkeypatch):
    """
    The one case a reply *is* answered: a partial failure. `commit()` is per
    item, so an unresolvable chore fails while the events beside it land — and
    silence about it is how somebody finds out in November.
    """
    from skylight_local.services import magic_import

    async def refuses(session, batch, item, household):
        raise magic_import.ImportError_("Nobody here is called Sam.")

    monkeypatch.setattr(magic_import, "_commit_one", refuses)

    async with sessionmaker()() as session:
        batch = await magic_import.extract(
            session, household_id=furnished.id, blob=b"x",
            media_type="image/jpeg", source="email",
            submitted_by="parent@example.com")
        await session.commit()
        items = await magic_import.items_for(session, batch)
        token, body = batch.reply_token, inbound_mail.render_proposal(items)

    wire["sent"].clear()
    wire["fetched"] = [mailbox.Fetched(
        uid="6", raw=_msg(to=f"import+{token}@example.com", body=body,
                          attach=False))]
    await mailbox.run_once(sessionmaker())

    assert len(wire["sent"]) == 1
    answer = wire["sent"][0]
    assert answer["to"] == "parent@example.com"
    assert "could not be added" in answer["subject"]
    assert "Nobody here is called Sam." in answer["body"]
    # The token is spent, so there is nothing to reply to.
    assert answer["reply_to"] is None
    # (That the receipt also lists what *did* land is covered by
    #  `test_the_receipt_says_what_landed_and_what_did_not`, which can set up a
    #  mixed batch — everything proposed here is one item.)


async def test_nothing_happens_without_a_mailbox(app, monkeypatch):
    monkeypatch.setattr(cfg, "mail_username", "")
    result = await mailbox.run_once(sessionmaker())
    assert result.fetched == 0


# ---- the poller itself ------------------------------------------------------

def test_the_poller_runs_even_with_no_mailbox_yet(monkeypatch):
    """
    Deliberately not gated on the environment any more (#148): the mailbox can
    be configured in Settings at runtime, and a loop that only started when an
    env var was present would leave somebody staring at a saved mailbox that
    never polls until the next redeploy.
    """
    monkeypatch.setattr(cfg, "mail_username", "")
    monkeypatch.setattr(cfg, "mail_poll_enabled", True)
    assert mailpoll.enabled() is True


def test_the_poller_can_still_be_switched_off_by_the_deployment(monkeypatch):
    """`mail_poll_enabled` is the deployment saying "not on this instance"."""
    monkeypatch.setattr(cfg, "mail_poll_enabled", False)
    assert mailpoll.enabled() is False
    assert mailpoll.start() is None


async def test_a_round_with_no_mailbox_reports_that_rather_than_pretending(
        app, monkeypatch):
    """
    `configured` is what lets the poller log "nothing set up yet" once instead
    of every two minutes, which would bury the lines that matter.
    """
    monkeypatch.setattr(cfg, "mail_username", "")
    result = await mailbox.run_once(sessionmaker())
    assert result.configured is False and result.fetched == 0


async def test_a_round_records_when_it_last_polled(app, household, extraction,
                                                    mail_configured, wire,
                                                    monkeypatch):
    """So Settings can show the mailbox is alive, not merely saved."""
    from cryptography.fernet import Fernet
    from skylight_local import crypto
    from skylight_local.models import MailboxConfig
    monkeypatch.setattr(cfg, "secret_key", Fernet.generate_key().decode())
    async with sessionmaker()() as session:
        session.add(MailboxConfig(username="box@example.net",
                                  password=crypto.encrypt("app-password")))
        await session.commit()

    await mailbox.run_once(sessionmaker())
    async with sessionmaker()() as session:
        row = await mailbox.stored(session)
    assert row.last_polled_at is not None
