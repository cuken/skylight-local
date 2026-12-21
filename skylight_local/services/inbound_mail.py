"""
Magic Import over email (#138) — everything except the mail server.

## Transport-agnostic on purpose

Nothing here opens a socket. `deliver()` takes an already-parsed
`InboundMessage`, so the same code serves an IMAP poller, an inbound webhook
from a mail relay, or a real MTA piping to stdin. That is not speculative
generality: the hosting decision is genuinely open, and it should not be able to
reach into the routing rules. `parse_message()` turns RFC 822 bytes into the
dataclass, which is what every one of those transports will actually have.

## What arrives, and what gets read

Three shapes, and the third is the interesting one:

* **Attachment only** — the document is the input.
* **Body only** — the body *is* the document. Somebody typing "soccer moved to
  Thursdays at 5, and we need poster board" is a perfectly good import.
* **Both** — the attachment is the document and **the body goes in as
  context**, not as a second document. What someone says when forwarding a
  newsletter is usually the half that disambiguates it: "this is for Sam",
  "ignore the first page", "the concert moved". Treating it as another document
  would have the model extract the same events twice and disagree with itself.

## Two directions, two authorities

Submission is authorised by the sender allowlist (`InboundSender`), which is
weak on purpose — a submission only proposes, so the cost of a wrong one is a
review queue entry.

A **reply** is authorised by the token in the address it was sent to, never by
`From:`, which is a suggestion. And a reply may only accept, edit or reject
items already proposed — it can never introduce new ones. That is what bounds a
forged reply to approving things the household was already looking at, rather
than injecting arbitrary events into their calendar, and it is why nothing here
runs extraction over a reply body.

## The reply is diffed, not parsed

We know exactly what was proposed, so matching ~8 known codes is the problem
rather than open-ended extraction out of quoted text, signatures and mobile
top-posting. Code present and unchanged is an accept; present with different
text is an edit; absent is a reject. Deleting lines is the most natural thing
anybody does in an email reply, and codes survive editing because nobody
deletes the brackets.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses
from typing import Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import DraftItem, ImportBatch, InboundSender, _now
from . import calendar as calendar_service
from . import magic_import

log = logging.getLogger("skylight_local")

#: Media types worth handing to extraction, in preference order. A phone mail
#: client attaches an inline signature image to everything, so "the first
#: attachment" is the wrong rule and "the first *document*" is the right one.
DOCUMENT_TYPES = ("application/pdf", "image/")

#: Attachments below this are almost always a signature logo or a tracking
#: pixel rather than a document somebody meant to send.
MIN_DOCUMENT_BYTES = 8 * 1024

#: `import+<token>@host`. The token is the authority for a reply.
REPLY_ADDRESS = re.compile(r"(?P<local>[^+@]+)\+(?P<token>[A-Za-z0-9_-]{8,64})@")

#: `[E1]` at the head of a line, however the client has indented or quoted it.
REPLY_CODE = re.compile(r"^[>\s]*\[(?P<code>[A-Za-z]\d{1,3})\]\s*(?P<text>.*)$")

#: A message whose entire body is one URL. Deliberately strict: a link *inside*
#: a sentence is part of what somebody wrote, and reading their words is the
#: right behaviour there.
ONLY_A_LINK = re.compile(r"(?:https?|webcals?)://\S+", re.IGNORECASE)


class MailError(RuntimeError):
    """A message we will not act on, phrased for a log rather than a user."""


@dataclass
class Attachment:
    filename: Optional[str]
    media_type: str
    content: bytes

    @property
    def is_document(self) -> bool:
        return (len(self.content) >= MIN_DOCUMENT_BYTES
                and any(self.media_type.startswith(t) for t in DOCUMENT_TYPES))


@dataclass
class InboundMessage:
    """One received message, however it was received."""
    sender: str = ""
    recipients: list[str] = field(default_factory=list)
    subject: str = ""
    body: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    message_id: Optional[str] = None

    def reply_token(self) -> Optional[str]:
        """The token in whichever recipient address carries one."""
        for address in self.recipients:
            found = REPLY_ADDRESS.search(address or "")
            if found:
                return found.group("token")
        return None

    def document(self) -> Optional[Attachment]:
        """The attachment worth extracting from, if any. See the module docstring."""
        return next((a for a in self.attachments if a.is_document), None)


# ---- parsing ----------------------------------------------------------------

def _text(value: Optional[str]) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except (UnicodeDecodeError, LookupError, ValueError):
        return value


def parse_message(raw: bytes) -> InboundMessage:
    """
    RFC 822 bytes into an `InboundMessage`.

    Stdlib only. Mail parsing is a genuinely hard problem and `email` has been
    solving it since before any of the alternatives existed; a dependency here
    would buy nothing that `walk()` does not already do.
    """
    parsed: Message = message_from_bytes(raw)
    recipients = [addr for _, addr in getaddresses(
        parsed.get_all("to", []) + parsed.get_all("cc", [])
        + parsed.get_all("delivered-to", []))]
    sender = ""
    senders = getaddresses(parsed.get_all("from", []))
    if senders:
        sender = senders[0][1]

    body_parts: list[str] = []
    attachments: list[Attachment] = []
    for part in parsed.walk():
        if part.get_content_maintype() == "multipart":
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        disposition = (part.get_content_disposition() or "").lower()
        media_type = (part.get_content_type() or "").lower()

        if disposition == "attachment" or part.get_filename():
            attachments.append(Attachment(
                filename=_text(part.get_filename()),
                media_type=media_type, content=payload))
        elif media_type == "text/plain":
            charset = part.get_content_charset() or "utf-8"
            body_parts.append(payload.decode(charset, "replace"))
        elif media_type == "text/html" and not body_parts:
            # Only when there is no plain part. A crude tag strip is enough:
            # this text is either a note for the model or a reply to diff, and
            # neither needs the markup.
            charset = part.get_content_charset() or "utf-8"
            text = re.sub(r"<br\s*/?>|</p>", "\n",
                          payload.decode(charset, "replace"), flags=re.I)
            body_parts.append(re.sub(r"<[^>]+>", "", text))

    return InboundMessage(
        # The sender is lower-cased to match the allowlist, which stores it that
        # way. Recipients are **not**: the reply token lives in the local part,
        # `secrets.token_urlsafe` is mixed case, and folding it would both fail
        # every lookup and throw away half the entropy of the one credential
        # that authorises a reply.
        sender=(sender or "").strip().lower(),
        recipients=[r.strip() for r in recipients if r],
        subject=_text(parsed.get("subject")),
        body="\n".join(body_parts).strip(),
        attachments=attachments,
        message_id=parsed.get("message-id"))


# ---- the proposal email -----------------------------------------------------

GROUP_TITLES = {"event": "EVENTS", "chore": "CHORES",
                "list_item": "LISTS", "meal": "MEALS"}

REPLY_INSTRUCTIONS = (
    "Reply with this list. Delete anything you do not want, edit anything that "
    "is wrong, and send it back.\n"
    "Keep the [codes] — they are how we match your reply to the right item.")


def describe(item: DraftItem) -> str:
    """The one-line form of a proposal, as it appears in the email."""
    import json
    payload = json.loads(item.payload)
    bits = [str(payload.get("summary") or "").strip()]
    when = payload.get("starts_at")
    if when:
        stamp = str(when).replace("T", " ")[:16]
        bits.append(stamp)
    if payload.get("rrule"):
        bits.append("repeats")
    for key in ("location", "list_name"):
        if payload.get(key):
            bits.append(str(payload[key]))
    if payload.get("assignee"):
        bits.append(f"for {payload['assignee']}")
    return " — ".join([bits[0]] + bits[1:]) if len(bits) > 1 else bits[0]


def render_proposal(items: Iterable[DraftItem]) -> str:
    """
    The email body a household replies to.

    Codes come from `draft_items.code`, assigned at extraction precisely so this
    does not invent them and the reply can be matched without ambiguity.
    """
    grouped: dict[str, list[DraftItem]] = {}
    for item in items:
        grouped.setdefault(item.kind, []).append(item)

    lines: list[str] = []
    for kind in ("event", "chore", "list_item", "meal"):
        if kind not in grouped:
            continue
        lines.append(GROUP_TITLES.get(kind, kind.upper()))
        for item in grouped[kind]:
            mark = "" if magic_import.preselected(item) else "   (unsure)"
            lines.append(f"  [{item.code}] {describe(item)}{mark}")
        lines.append("")

    if not lines:
        return "Nothing was found in that document."
    return "\n".join(lines + [REPLY_INSTRUCTIONS])


def render_receipt(items: Iterable[DraftItem]) -> str:
    """
    What the reply actually did.

    Sent only when part of it did not land — see `mailbox.send_receipt` for why
    a reply that worked is answered with silence.

    What did succeed is listed alongside what did not, because the question
    somebody asks on receiving "could not add the bake sale" is immediately
    "so what *did* you add?", and an email that forces them to go and look has
    not finished the job.
    """
    added = [i for i in items if i.status == "committed"]
    failed = [i for i in items if i.status == "failed"]
    skipped = [i for i in items if i.status == "rejected"]

    lines: list[str] = []
    if added:
        lines.append(f"Added {len(added)}:")
        lines += [f"  [{i.code}] {describe(i)}" for i in added]
        lines.append("")
    if failed:
        lines.append(f"Could not add {len(failed)}:")
        lines += [f"  [{i.code}] {describe(i)} — {i.error or 'unknown problem'}"
                  for i in failed]
        lines.append("")
    if skipped:
        lines.append(f"Left out {len(skipped)}, as you asked.")
        lines.append("")
    if not lines:
        return "Nothing was added — every proposal was left out."
    return "\n".join(lines).rstrip() + "\n"


# ---- diffing a reply --------------------------------------------------------

def diff_reply(body: str, items: Iterable[DraftItem]
               ) -> list[magic_import.Decision]:
    """
    Turn a replied-to proposal into decisions.

    Present and unchanged is an accept; present and changed is an edit; absent
    is a reject. Nothing new can be introduced — a code we did not issue is
    ignored rather than treated as a proposal, which is the property that bounds
    what a forged reply can do.

    Note the asymmetry with the web screen: there, unmentioned means "leave it
    alone", because the client sends a decision per item. Here a deleted line is
    the *only* way to say no, so absence has to be an explicit reject.
    """
    by_code = {item.code.upper(): item for item in items}
    seen: dict[str, str] = {}

    lines = (body or "").splitlines()
    for index, line in enumerate(lines):
        found = REPLY_CODE.match(line)
        if not found:
            continue
        code = found.group("code").upper()
        if code in by_code and code not in seen:
            # First occurrence wins: a bottom-posted reply quotes the original
            # below the edit, and the copy the person actually touched is the
            # one they typed above it.
            text = " ".join([found.group("text").strip(),
                             *_continuations(lines, index + 1)])
            seen[code] = text.strip()

    decisions: list[magic_import.Decision] = []
    for code, item in by_code.items():
        if code not in seen:
            decisions.append(magic_import.Decision(code=code, action="reject"))
            continue
        returned = seen[code]
        original = describe(item)
        if _same(returned, original):
            decisions.append(magic_import.Decision(code=code, action="accept"))
        else:
            decisions.append(magic_import.Decision(
                code=code, action="edit", payload=reparse_line(returned, item)))
    return decisions


#: `3pm`, `3:15 PM`, `15:15`. Deliberately narrow: a pattern that also tried to
#: read dates would start matching "October 14" inside a title.
CLOCK = re.compile(r"\b(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)\b|"
                   r"\b(?P<h24>\d{1,2}):(?P<m24>\d{2})\b", re.I)


def reparse_line(line: str, item: DraftItem) -> dict:
    """
    Read an edited line back into payload fields.

    **Local first, model second** — the same order as everywhere else here, and
    for the same reason: the overwhelmingly common edit is fixing a title or a
    time, both of which are deterministic, and paying a model round-trip for
    them would be slower, costlier and less predictable.

    What this deliberately does *not* do is guess. Only fields it can read with
    confidence are returned; everything else is left at whatever was proposed,
    because a half-understood edit that silently keeps the old time is worse
    than one that keeps the old title too — at least the second is visible.

    Sending genuinely free-form edits ("move it to the Tuesday after half term")
    to the bound model is the remaining half of #138. This returns the fields it
    is sure of so that path is an improvement rather than a prerequisite.
    """
    import json
    payload = json.loads(item.payload)
    summary = line.split(" — ")[0].strip() or payload.get("summary")
    out: dict = {"summary": summary}

    original = str(payload.get("starts_at") or "")
    found = CLOCK.search(line)
    if found and "T" in original:
        if found.group("h24"):
            hour, minute = int(found.group("h24")), int(found.group("m24"))
        else:
            hour = int(found.group("h")) % 12
            minute = int(found.group("m") or 0)
            if (found.group("ap") or "").lower() == "pm":
                hour += 12
        if 0 <= hour <= 23:
            moved = f"{original[:11]}{hour:02d}:{minute:02d}:00"
            out["starts_at"] = moved
            # An end time that now precedes the start is worse than none: the
            # proposal's duration was never asserted by the person editing.
            #
            # Only when the start actually *moved*, though. Any reparse reads a
            # clock — including one that came back exactly as we sent it — and
            # dropping the end time then is destroying data on a no-op, which is
            # how a verbatim reply lost an 8pm finish (2026-08-12).
            if payload.get("ends_at") and moved != original:
                out["ends_at"] = None
    return out


#: A group heading in a proposal (`EVENTS`, `SHOPPING`…). Never a continuation:
#: it is what the *next* group starts with, and joining one onto the previous
#: item would invent an edit out of an untouched reply.
_HEADING = re.compile(r"^[>\s]*[A-Z][A-Z ]{2,}$")

#: The opening of each instruction line, short enough to still match after a
#: client has folded it. Derived rather than written out again, so changing the
#: wording cannot silently stop the boundary being found — and a boundary is
#: needed because a client that drops the blank line before the instructions
#: would otherwise hand us "…for Sam Reply with this list." as one item.
_INSTRUCTION_STARTS = tuple(
    re.sub(r"\s+", " ", line).strip().lower()[:24]
    for line in REPLY_INSTRUCTIONS.splitlines() if line.strip())


def _continuations(lines: list[str], start: int) -> list[str]:
    """
    The physical lines that are really the rest of the item line above them.

    Mail wraps. Our own proposal for a real event went out folded at 75
    characters, so the copy that comes back is two lines and the second carries
    the half of the text that says *where* — and read alone, the first half is
    not what we sent. That made a verbatim paste look like an edit, and the
    edit path then dropped the end time (observed on the first real import,
    2026-08-12).

    A wrap ends at the first thing that cannot be a continuation: a blank line,
    the next item, or the next group's heading. Everything between is joined
    back with a single space, which is exactly what `_same` normalises anyway.
    """
    out: list[str] = []
    for line in lines[start:]:
        stripped = re.sub(r"^[>\s]*", "", line).strip()
        if not stripped or REPLY_CODE.match(line) or _HEADING.match(line):
            break
        if re.sub(r"\s+", " ", stripped).lower().startswith(_INSTRUCTION_STARTS):
            break
        out.append(stripped)
    return out


def _same(returned: str, original: str) -> bool:
    """
    Whether a returned line is the one we sent.

    Compared loosely — whitespace collapsed, the "(unsure)" marker dropped —
    because a mail client rewrapping a long line is not an edit and must not be
    treated as one. Anything beyond that counts as changed, and an edit is
    re-read rather than guessed at.
    """
    def norm(value: str) -> str:
        value = value.replace("(unsure)", "")
        return re.sub(r"\s+", " ", value).strip().lower()
    return norm(returned) == norm(original)


# ---- routing ----------------------------------------------------------------

async def allowed_senders(session: AsyncSession, *,
                          household_id: int) -> list[InboundSender]:
    return list((await session.execute(
        select(InboundSender).where(InboundSender.household_id == household_id)
        .order_by(InboundSender.address)
    )).scalars())


async def household_for_sender(session: AsyncSession,
                               address: str) -> Optional[int]:
    row = (await session.execute(
        select(InboundSender).where(
            InboundSender.address == (address or "").strip().lower())
    )).scalars().first()
    return row.household_id if row else None


async def batch_for_token(session: AsyncSession,
                          token: str) -> Optional[ImportBatch]:
    return (await session.execute(
        select(ImportBatch).where(ImportBatch.reply_token == token)
    )).scalar_one_or_none()


async def deliver(session: AsyncSession, message: InboundMessage
                  ) -> tuple[str, Optional[ImportBatch]]:
    """
    Route one received message. Returns `(what_happened, batch)`.

    A reply if the address carries a token, a submission otherwise. Refusals
    raise `MailError` — auto-replying to an address that is not allowed to talk
    to us is how a mail loop starts, so the caller logs and drops.
    """
    token = message.reply_token()
    if token:
        return await _handle_reply(session, message, token)
    return await _handle_submission(session, message)


async def _handle_reply(session: AsyncSession, message: InboundMessage,
                        token: str) -> tuple[str, ImportBatch]:
    batch = await batch_for_token(session, token)
    if batch is None:
        # Also the spent-token case: `commit()` clears `reply_token`, so a
        # replayed reply lands here rather than committing twice.
        raise MailError("Reply carried an unknown or spent token.")
    # `aware()` because SQLite hands back naive datetimes and `_now()` is
    # tz-aware: comparing them directly raises, which would have broken every
    # emailed reply rather than just the expired ones.
    expires = calendar_service.aware(batch.expires_at)
    if expires and expires < _now():
        raise MailError(f"Reply to import {batch.id} arrived after it expired.")
    if batch.status != "proposed":
        raise MailError(f"Import {batch.id} is {batch.status}; reply ignored.")

    items = await magic_import.items_for(session, batch)
    decisions = diff_reply(message.body, items)
    await magic_import.decide(session, batch, decisions)

    # **The reply is the whole interaction, so it has to commit.** Recording
    # decisions and stopping is what this did until now, and the symptom is the
    # worst kind: the household replies, every item goes to `accepted`, the
    # batch sits at `proposed` for ever, and nothing reaches the calendar. From
    # the outside it looks like it worked — the drafts are there and approved —
    # so nobody goes looking for a step that never ran.
    #
    # The comment above about spent tokens was already written as though this
    # call existed; it is the guard for a commit that had not been wired up.
    # `commit()` cannot raise for an already-committed or undone batch here,
    # because the status check above has just excluded both, and it records
    # per-item failures on the items rather than raising.
    await magic_import.commit(session, batch)
    return "replied", batch


async def _handle_submission(session: AsyncSession, message: InboundMessage
                             ) -> tuple[str, ImportBatch]:
    household_id = await household_for_sender(session, message.sender)
    if household_id is None:
        raise MailError(f"{message.sender!r} is not an allowed sender.")

    document = message.document()
    if document is not None:
        # Both: the attachment is the document, the body is context.
        batch = await magic_import.extract(
            session, household_id=household_id, blob=document.content,
            media_type=document.media_type, filename=document.filename,
            source="email", submitted_by=message.sender,
            context=message.body or None)
        return "submitted", batch

    if not message.body.strip():
        raise MailError("Message had neither a document nor any text.")

    # A body that is *only* a link is a link, not a document. Forwarding the
    # school's calendar page is the obvious thing to try, and reading the words
    # "https://..." to a model is not an import (#162). Anything else in the
    # body means the words matter, so it stays text.
    link = ONLY_A_LINK.fullmatch(message.body.strip())
    if link:
        try:
            batch = await magic_import.extract_link(
                session, household_id=household_id, url=link.group(0),
                source="email", submitted_by=message.sender,
                context=message.subject or None)
            return "submitted", batch
        except magic_import.ImportError_ as exc:
            raise MailError(str(exc))

    # Body only: the body *is* the document. The subject rides along because
    # "Soccer schedule" is often the only thing saying what the list below is.
    text = message.body
    if message.subject:
        text = f"{message.subject}\n\n{text}"
    batch = await magic_import.extract(
        session, household_id=household_id, blob=text.encode("utf-8"),
        media_type="text/plain", filename=None, source="email",
        submitted_by=message.sender)
    return "submitted", batch
