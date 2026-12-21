"""
Magic Import over Signal (#287).

The conversation this implements:

    YOU  <photo of the school newsletter>
    BOT  Found 3 things:
           [E1] Soccer practice — 2026-09-03 15:30
           [E2] Picture day — 2026-09-05
           [C1] Return permission slip   (unsure)
         Thumbs up to add them, or tell me what to change.
    YOU  make E1 4pm and drop the chore
    BOT  Updated: ...
    YOU  👍
    BOT  Added 2.

## What is new here, and what is not

Almost nothing about *importing* is new. `magic_import.extract` proposes,
`magic_import.decide` records verdicts and `magic_import.commit` writes them,
exactly as the emailed path does. This module is routing: deciding whether an
inbound envelope is a new document, an approval, or a revision, and getting the
answer back to the right person.

Two things genuinely are new.

**A reaction is an answer.** Email has no reactions, so approval there means
sending the list back. On a phone that is absurd, and Signal already has the
gesture everyone reaches for. `reaction.targetSentTimestamp` names the message
being reacted to, which is why the proposal's own timestamp is stored on the
batch as `reply_ref`.

**A revision is prose.** Nobody retypes `[E1] Soccer practice — 2026-09-03
15:30` to move it an hour. `magic_import.amend` sends the words back to the
model with the current drafts as context and gets a verdict per code, which
cannot introduce items the household has not seen.

## Authorisation

The allowlist means much more here than it does for email. `From:` is a claim
anyone can make, which is why an emailed *reply* is authorised by a token in
the address rather than by its sender. Signal authenticates its senders, so a
matching number really is that account -- and the reply-token dance is
unnecessary. What bounds a reply is unchanged and is the important half: a
reply may only accept, edit or drop items **already proposed**.
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import ImportBatch, InboundSender
from . import (magic_import, signal as signal_svc, signal_intent,
               signal_queries)
from .inbound_mail import ONLY_A_LINK, describe
from .signal import SignalMessage

log = logging.getLogger("skylight_local")


class SignalRouteError(Exception):
    """This message is not one we act on. Logged and dropped."""


#: How far back a bare message will look for the batch it is talking about.
#:
#: A message with no quote and no reaction is ambiguous -- "make it 4pm" means
#: the thing we were just discussing. A one-to-one chat with a bot has one
#: subject at a time, so the newest still-proposed batch from that sender is
#: almost always right, and anything older than this is stale enough that
#: guessing would be worse than asking.
RECENT_BATCHES = 1


async def household_for(session: AsyncSession,
                        message: SignalMessage) -> Optional[int]:
    """
    Which household this sender belongs to, or None.

    Matches on **any** identity the envelope carried. In practice that is the
    sender's UUID: Signal identifies accounts by ACI and `sourceNumber` comes
    back null on ordinary inbound messages, so an allowlist holding phone
    numbers would never match a single one (verified against a live account,
    2026-08-24). The number is still accepted for envelopes that do carry one.
    """
    identities = [i.strip() for i in message.identities if i and i.strip()]
    if not identities:
        return None
    row = (await session.execute(
        select(InboundSender).where(
            InboundSender.address.in_(identities),
            InboundSender.channel == "signal")
    )).scalars().first()
    return row.household_id if row else None


async def batch_for_reference(session: AsyncSession, *, household_id: int,
                              reference: int) -> Optional[ImportBatch]:
    """The batch whose proposal was sent as `reference` (a Signal timestamp)."""
    return (await session.execute(
        select(ImportBatch).where(
            ImportBatch.household_id == household_id,
            ImportBatch.reply_ref == str(reference))
    )).scalars().first()


async def open_batch(session: AsyncSession, *,
                     household_id: int) -> Optional[ImportBatch]:
    """The most recent batch still awaiting an answer."""
    return (await session.execute(
        select(ImportBatch).where(
            ImportBatch.household_id == household_id,
            ImportBatch.source == "signal",
            ImportBatch.status == "proposed")
        .order_by(ImportBatch.id.desc()).limit(RECENT_BATCHES)
    )).scalars().first()


# ---- what goes back ---------------------------------------------------------

def render_proposal(items) -> str:
    """
    The proposal, as a chat message.

    Deliberately not `inbound_mail.render_proposal`: that one ends with
    instructions to edit the list and send it back, which is the wrong thing to
    tell someone holding a phone. The item lines are rendered by the same
    `describe`, though, so the text the household is looking at matches what
    `amend` shows the model when they say "the first one".
    """
    live = [i for i in items if i.status != "rejected"]
    if not live:
        return "I could not find anything in that."

    lines = [f"Found {len(live)}:"]
    for item in live:
        # One space, not three. Same reason as `help_text`: the gap was doing
        # column alignment in a font that has no columns.
        mark = "" if magic_import.preselected(item) else " (unsure)"
        lines.append(f"• [{item.code}] {describe(item)}{mark}")
    lines.append("")
    lines.append("👍 to add them, or tell me what to change.")
    return "\n".join(lines)


def render_receipt(result: dict, items) -> str:
    added = [i for i in items if i.status == "committed"]
    failed = [i for i in items if i.status == "failed"]
    if not added and not failed:
        return "Nothing added — everything was left out."
    lines = []
    if added:
        lines.append(f"Added {len(added)}:")
        lines += [f"• {describe(i)}" for i in added]
    if failed:
        if lines:
            lines.append("")
        lines.append(f"Could not add {len(failed)}:")
        lines += [f"• {describe(i)} — {i.error or 'unknown problem'}"
                  for i in failed]
    return "\n".join(lines)


# ---- routing ----------------------------------------------------------------

async def handle(session: AsyncSession, message: SignalMessage) -> str:
    """
    Act on one inbound Signal message. Returns what happened, for the log.

    Refusals raise `SignalRouteError`. The caller logs and drops rather than
    replying: answering an unknown number tells a stranger there is something
    here to talk to, and answering every stray message in a group is how a bot
    becomes unbearable.
    """
    household_id = await household_for(session, message)
    if household_id is None:
        # The name is logged only to make an unexpected refusal diagnosable --
        # it is chosen by the sender and is never an authorisation input.
        raise SignalRouteError(
            f"{message.source!r} ({message.source_name or 'unknown'}) "
            f"is not an allowed sender.")

    if message.is_reaction:
        return await _handle_reaction(session, message, household_id)
    return await _handle_text(session, message, household_id)


async def _handle_reaction(session: AsyncSession, message: SignalMessage,
                           household_id: int) -> str:
    reaction = message.reaction
    if reaction.remove:
        # Taking a thumbs-up back cannot undo a commit -- by the time it is
        # removed the events exist. Saying so is better than silence, which
        # would read as "un-approved".
        raise SignalRouteError("Reaction removed; nothing to undo here.")

    batch = await batch_for_reference(session, household_id=household_id,
                                      reference=reaction.target_timestamp)
    if batch is None:
        raise SignalRouteError(
            f"Reaction targets {reaction.target_timestamp}, which is not a "
            f"proposal of ours.")
    if batch.status != "proposed":
        raise SignalRouteError(f"Import {batch.id} is {batch.status}.")

    if signal_svc.rejects(reaction.emoji):
        batch.status = "undone"
        await session.flush()
        await _say(message.source, "Dropped — nothing was added.")
        return f"rejected batch {batch.id}"

    if not signal_svc.approves(reaction.emoji):
        # A laughing face is not consent. Ignored rather than refused out loud,
        # because reacting to a message is a normal thing to do and being
        # scolded for it would be worse than silence.
        return f"ignored {reaction.emoji!r} on batch {batch.id}"

    return await _approve(session, batch, message.source)


async def _approve(session: AsyncSession, batch: ImportBatch,
                   recipient: str) -> str:
    """
    Thumbs up: accept everything still standing, then commit.

    **Everything, including the low-confidence items.** `commit` only writes
    items marked accepted or edited, so approval has to say so explicitly --
    a bare thumbs-up on an untouched batch would otherwise commit nothing at
    all and report success. And the household is looking at the whole list when
    they react: items we were unsure about are on their screen, marked, so
    "yes" means the list they can see. Anything they did not want, they say so
    or drop.
    """
    items = await magic_import.items_for(session, batch)
    live = [i for i in items if i.status not in ("rejected", "committed")]
    await magic_import.decide(session, batch, [
        magic_import.Decision(code=i.code, action="accept")
        for i in live if i.status == "proposed"])

    result = await magic_import.commit(session, batch)
    await _say(recipient, render_receipt(
        result, await magic_import.items_for(session, batch)))
    return (f"committed batch {batch.id}: {result['committed']} added, "
            f"{result['failed']} failed")


async def _handle_text(session: AsyncSession, message: SignalMessage,
                       household_id: int) -> str:
    # An attachment is a document, whatever else came with it.
    if message.attachments:
        return await _submit_document(session, message, household_id)

    body = (message.body or "").strip()
    if not body:
        raise SignalRouteError("Empty message.")

    # Is there a proposal on the table? That changes what an ambiguous message
    # most likely means.
    batch = None
    if message.quoted_timestamp is not None:
        batch = await batch_for_reference(
            session, household_id=household_id,
            reference=message.quoted_timestamp)
    if batch is None:
        batch = await open_batch(session, household_id=household_id)

    # A question (#290).
    #
    # **Ordering is the safety property.** Below this, every branch feeds the
    # message to a model as *content*: an unrecognised question does not fail,
    # it gets extracted, and "what's for dinner" becomes a proposed calendar
    # event called "what's for dinner". Checking first means the worst case is
    # answering a question nobody asked, which is obvious and harmless.
    #
    # But mid-proposal the odds invert. "drop the chore" is an amendment that
    # reads like a question about chores, and answering it would strand a batch
    # the household thinks they just edited. So while a batch is open, only the
    # **unambiguous** phrasings intercept -- `deterministic` matches the whole
    # message against nothing but subject words and filler, so a bare "chores"
    # still answers while anything with a verb in it goes to the amendment.
    if batch is not None:
        quick = signal_intent.deterministic(body)
        if quick is not None and quick.action != "none":
            return await _answer(session, quick, household_id, message.source)
        return await _amend(session, batch, body, message.source)

    intent = await signal_intent.classify(session, household_id=household_id,
                                          body=body)
    if intent.action != "none":
        return await _answer(session, intent, household_id, message.source)

    # A question we could not place must not become a document (#290).
    #
    # Everything below reads the message as content, so an unrecognised
    # question does not fail -- it gets *extracted*. "When is Labor Day?" came
    # back as a proposed calendar event called Labor Day, which is a worse
    # answer than admitting we did not understand. Observed 2026-08-25, with
    # no model bound to `signal_intent`: with nothing to classify with,
    # `classify` returns `none`, and `none` used to mean "treat as a document".
    if signal_intent.looks_like_a_question(body):
        await _say(message.source, _puzzled(intent))
        return "did not understand a question"

    return await _submit_text(session, message, household_id, body)


async def _answer(session: AsyncSession, intent, household_id: int,
                  recipient: str) -> str:
    """
    Answer one of the questions, straight from the database.

    Read-only by construction: nothing here writes, so a question can never be
    talked into changing anything. Writes go through Magic Import, which
    proposes and waits for a thumbs up.
    """
    if intent.action == "events":
        text = await signal_queries.events(session, household_id=household_id,
                                           days=intent.days,
                                           start=intent.start,
                                           end_date=intent.end,
                                           match=intent.match,
                                           who=intent.who)
    elif intent.action == "next":
        text = await signal_queries.next_occurrence(
            session, household_id=household_id, match=intent.match,
            who=intent.who)
    elif intent.action == "list":
        text = await signal_queries.lists(session, household_id=household_id,
                                          name=intent.list_name)
    elif intent.action == "chores":
        text = await signal_queries.chores(session, household_id=household_id,
                                           days=intent.days)
    elif intent.action == "meals":
        text = await signal_queries.meals(session, household_id=household_id,
                                          days=intent.days)
    else:
        text = signal_queries.help_text()

    await _say(recipient, text)
    return (f"answered {intent.action}"
            f"{' (free)' if getattr(intent, 'free', False) else ''}")


def _puzzled(intent) -> str:
    """
    Say we did not understand -- and say why, when the reason is fixable.

    An unconfigured model is the likeliest cause and the least guessable
    from the outside: without a binding, every question that is not one of
    the free phrasings lands here, and a generic apology gives the
    household no way to know that.
    """
    if getattr(intent, "error", None):
        return ("Something went wrong working that out — it's been logged. "
                "These still work: chores, groceries, calendar, meals.")
    if not getattr(intent, "configured", True):
        return ("I can't work out questions yet -- no model is set up for "
                "Signal questions. Settings > Models > Signal questions."
                "\n\nIn the meantime these work: chores, groceries, "
                "calendar, meals.")
    return ("Sorry -- I didn't understand that one. Send `help` to see what "
            "I can answer, or send a photo or a link to add something.")


async def _amend(session: AsyncSession, batch: ImportBatch, body: str,
                 recipient: str) -> str:
    try:
        await magic_import.amend(session, batch, body)
    except magic_import.ImportError_ as exc:
        await _say(recipient, str(exc))
        raise SignalRouteError(f"amend failed on batch {batch.id}: {exc}")

    items = await magic_import.items_for(session, batch)
    remaining = [i for i in items if i.status != "rejected"]
    if not remaining:
        batch.status = "undone"
        await session.flush()
        await _say(recipient, "That leaves nothing — dropped.")
        return f"amended batch {batch.id} to empty"

    # Re-sent, and the new timestamp becomes the batch's handle: the household
    # is looking at *this* message now, and their thumbs-up will target it.
    stamp = await _say(recipient, "Updated:\n\n" + render_proposal(remaining))
    if stamp is not None:
        batch.reply_ref = str(stamp)
        await session.flush()
    return f"amended batch {batch.id}"


async def _submit_document(session: AsyncSession, message: SignalMessage,
                           household_id: int) -> str:
    attachment = message.attachments[0]
    attachment.content = await signal_svc.fetch_attachment(attachment)
    batch = await magic_import.extract(
        session, household_id=household_id, blob=attachment.content,
        media_type=attachment.media_type or "application/octet-stream",
        filename=attachment.filename, source="signal",
        submitted_by=message.source, context=(message.body or "").strip() or None)
    return await _propose(session, batch, message.source)


async def _submit_text(session: AsyncSession, message: SignalMessage,
                       household_id: int, body: str) -> str:
    link = ONLY_A_LINK.fullmatch(body)
    if link:
        try:
            batch = await magic_import.extract_link(
                session, household_id=household_id, url=link.group(0),
                source="signal", submitted_by=message.source)
        except magic_import.ImportError_ as exc:
            await _say(message.source, str(exc))
            raise SignalRouteError(str(exc))
    else:
        batch = await magic_import.extract(
            session, household_id=household_id, blob=body.encode("utf-8"),
            media_type="text/plain", filename=None, source="signal",
            submitted_by=message.source)
    return await _propose(session, batch, message.source)


async def _propose(session: AsyncSession, batch: ImportBatch,
                   recipient: str) -> str:
    """Send what was found, and remember which message said it."""
    if batch.status == "failed":
        await _say(recipient, batch.error or "That did not work.")
        return f"batch {batch.id} failed: {batch.error}"

    items = await magic_import.items_for(session, batch)
    if not items:
        batch.status = "undone"
        await session.flush()
        await _say(recipient, "I could not find anything in that.")
        return f"batch {batch.id} found nothing"

    stamp = await _say(recipient, render_proposal(items))
    if stamp is None:
        # No timestamp means no reaction can ever be matched to this batch, so
        # say so rather than leaving somebody thumbs-upping into the void.
        await _say(recipient,
                   "(I could not track that message, so a thumbs up will not "
                   "reach me — reply in words instead.)")
    else:
        batch.reply_ref = str(stamp)
    await session.flush()
    return f"proposed batch {batch.id} with {len(items)} item(s)"


async def _say(recipient: str, text: str) -> Optional[int]:
    """Send, and return the timestamp. Never raises -- see `handle`."""
    try:
        return await signal_svc.send(recipient, text)
    except signal_svc.SignalError as exc:
        log.warning("signal: could not reply to %s: %s", recipient, exc)
        return None
