"""
Talking to Signal, for Magic Import over chat (#287).

Magic Import already has an asynchronous, partial, undoable review and a
transport that uses it: email. Chat is a second transport onto the same
pipeline -- `extract` proposes, the household answers, `decide` and `commit`
finish it -- and almost nothing in this module is about importing. It is about
getting bytes to and from a Signal account.

## Why a daemon rather than a library

Signal has no HTTP API. The protocol needs a registered account with its own
identity keys, and the only maintained way to hold one from a server is
`signal-cli`. This module speaks to it over HTTP, which is what
`signal-cli-rest-api` exposes, because the alternative is shelling out to a JVM
per message and parsing its stdout.

**The daemon is deliberately at arm's length.** Everything here goes through
four calls -- receive, send, react, attachment -- so pointing this at a
different Signal bridge is a matter of reimplementing those, not of unpicking
Magic Import. The wire shapes below are `signal-cli-rest-api`'s; the concepts
(an envelope, a source, a timestamp, a reaction targeting a timestamp) are
Signal's own and any bridge will have them.

## The timestamp is the message id

Signal has no message ids. A message is identified by its **send timestamp**,
and that is what a reply quotes and what a reaction targets
(`reaction.targetSentTimestamp`). So the timestamp of the proposal we send is
the handle the household's thumbs-up comes back against, and it is stored on
the batch -- see `ImportBatch.reply_ref`.
"""
from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from ..config import settings

log = logging.getLogger("skylight_local")


class SignalError(Exception):
    """The daemon refused, or is not there."""


@dataclass
class Attachment:
    """One file that arrived with a message."""
    id: str
    filename: Optional[str]
    media_type: Optional[str]
    content: bytes = b""


@dataclass
class Reaction:
    """
    Somebody reacted to one of our messages.

    `target_timestamp` is which message -- see the note on timestamps above.
    `remove` is Signal telling us a reaction was taken back, which is a real
    event and not the same as never having reacted.
    """
    emoji: str
    target_timestamp: int
    remove: bool = False


@dataclass
class SignalMessage:
    """
    One inbound envelope, flattened to the parts this app cares about.

    **`source` is usually a UUID, not a phone number.** Signal identifies
    accounts by ACI now and `sourceNumber` comes back null on ordinary inbound
    messages -- verified against a live account 2026-08-24, where a message
    from a contact carried `sourceUuid` and `sourceName` with no number at all.
    `source_number` is kept separately for the cases that do carry one, and the
    allowlist matches either.
    """
    source: str                                   # the sender UUID, usually
    timestamp: int
    body: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    reaction: Optional[Reaction] = None
    #: Timestamp of the message this one quotes, when the sender used reply.
    quoted_timestamp: Optional[int] = None
    #: E.164, on the rare envelope that carries one. Usually None.
    source_number: Optional[str] = None
    #: The sender's profile name. Never an authorisation input -- it is chosen
    #: by the sender -- but it is what makes an allowlist row readable.
    source_name: Optional[str] = None

    @property
    def identities(self) -> tuple[str, ...]:
        """Everything this sender could be listed as, best first."""
        return tuple(v for v in (self.source, self.source_number) if v)

    @property
    def is_reaction(self) -> bool:
        return self.reaction is not None


#: Emoji we read as "yes, do it".
#:
#: More than one on purpose. Signal offers 👍 from the quick-reaction bar, but
#: skin-tone variants arrive as distinct code points, and a household that
#: answers ✅ has plainly said yes. Anything not listed is treated as a comment
#: rather than an approval, which is the safe direction: a stray 😂 must never
#: write to somebody's calendar.
APPROVAL_EMOJI = frozenset({
    "\U0001F44D",                                  # thumbs up
    "\U0001F44D\U0001F3FB", "\U0001F44D\U0001F3FC", "\U0001F44D\U0001F3FD",
    "\U0001F44D\U0001F3FE", "\U0001F44D\U0001F3FF",
    "✅",                                      # white heavy check mark
    "✔", "✔️",                      # heavy check mark
    "\U0001F389",                                  # party popper
})

#: Emoji we read as "no, drop it".
REJECTION_EMOJI = frozenset({
    "\U0001F44E",                                  # thumbs down
    "\U0001F44E\U0001F3FB", "\U0001F44E\U0001F3FC", "\U0001F44E\U0001F3FD",
    "\U0001F44E\U0001F3FE", "\U0001F44E\U0001F3FF",
    "❌",                                      # cross mark
    "\U0001F6AB",                                  # no entry sign
})


def approves(emoji: str) -> bool:
    return (emoji or "").strip() in APPROVAL_EMOJI


def rejects(emoji: str) -> bool:
    return (emoji or "").strip() in REJECTION_EMOJI


def configured() -> bool:
    """Whether there is anything to talk to."""
    return bool((settings.signal_api_url or "").strip()
                and (settings.signal_number or "").strip())


def _base() -> str:
    return (settings.signal_api_url or "").rstrip("/")


async def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=settings.signal_timeout_seconds)


# ---- receiving --------------------------------------------------------------

def _flatten(envelope: dict[str, Any]) -> Optional[SignalMessage]:
    """
    One envelope -> a `SignalMessage`, or None if it is not for us.

    Signal delivers a great deal that is not a message: read receipts, typing
    indicators, delivery receipts, sync messages from our own other devices.
    Returning None for those is most of what this function does.
    """
    # UUID first: it is what actually arrives, and it is stable across a number
    # change. The number is kept as a second identity for older envelopes.
    source = (envelope.get("sourceUuid") or envelope.get("source")
              or envelope.get("sourceNumber") or "")
    data = envelope.get("dataMessage")
    if not isinstance(data, dict):
        return None                        # receipt, typing, sync, or unknown

    reaction = None
    raw_reaction = data.get("reaction")
    if isinstance(raw_reaction, dict):
        target = raw_reaction.get("targetSentTimestamp")
        if target is not None:
            reaction = Reaction(
                emoji=str(raw_reaction.get("emoji") or ""),
                target_timestamp=int(target),
                remove=bool(raw_reaction.get("isRemove")))

    quoted = None
    raw_quote = data.get("quote")
    if isinstance(raw_quote, dict) and raw_quote.get("id") is not None:
        quoted = int(raw_quote["id"])

    attachments = []
    for raw in (data.get("attachments") or []):
        if not isinstance(raw, dict):
            continue
        ident = raw.get("id")
        if not ident:
            continue
        attachments.append(Attachment(
            id=str(ident),
            filename=raw.get("filename"),
            media_type=raw.get("contentType")))

    return SignalMessage(
        source=str(source),
        timestamp=int(envelope.get("timestamp") or data.get("timestamp") or 0),
        body=str(data.get("message") or ""),
        attachments=attachments,
        reaction=reaction,
        quoted_timestamp=quoted,
        source_number=envelope.get("sourceNumber") or None,
        source_name=envelope.get("sourceName") or None)


async def receive() -> list[SignalMessage]:
    """
    Drain whatever is waiting.

    `signal-cli-rest-api` acknowledges on read, so a message comes back exactly
    once and anything raised after this returns is a message dropped. Callers
    must therefore treat a failure to *handle* as their own problem to report,
    not something to solve by re-receiving.
    """
    if not configured():
        return []
    url = f"{_base()}/v1/receive/{settings.signal_number}"
    async with await _client() as client:
        try:
            response = await client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise SignalError(f"could not receive: {exc}") from exc
        payload = response.json()

    if isinstance(payload, dict):                  # some builds wrap it
        payload = payload.get("messages") or []
    out = []
    for entry in payload or []:
        envelope = entry.get("envelope") if isinstance(entry, dict) else None
        message = _flatten(envelope or entry or {})
        if message is not None:
            out.append(message)
    return out


async def fetch_attachment(attachment: Attachment) -> bytes:
    """Pull one attachment's bytes. The receive payload carries only its id."""
    url = f"{_base()}/v1/attachments/{attachment.id}"
    async with await _client() as client:
        try:
            response = await client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise SignalError(f"could not fetch attachment: {exc}") from exc
        return response.content


# ---- sending ----------------------------------------------------------------

async def send(recipient: str, text: str) -> Optional[int]:
    """
    Send a message, and return the timestamp Signal assigned it.

    **The return value is load-bearing.** It is the only handle a later
    reaction can be matched against, so a caller storing a proposal has to keep
    it. None means the daemon accepted the send but told us nothing useful,
    which leaves reactions unmatchable for that message -- worth logging rather
    than treating as success.
    """
    if not configured():
        raise SignalError("Signal is not configured.")
    body = {"message": text, "number": settings.signal_number,
            "recipients": [recipient]}
    async with await _client() as client:
        try:
            response = await client.post(f"{_base()}/v2/send", json=body)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise SignalError(f"could not send: {exc}") from exc
        try:
            return int(response.json().get("timestamp"))
        except (ValueError, TypeError, AttributeError):
            log.warning("signal: send to %s returned no usable timestamp; "
                        "reactions to it cannot be matched", recipient)
            return None


async def react(recipient: str, target_timestamp: int, emoji: str) -> None:
    """
    React to one of *their* messages.

    Used as an acknowledgement -- reacting to the document somebody sent says
    "got it, working on it" without adding a message to the thread. Failure is
    logged and swallowed by callers: a missing tick is a cosmetic loss and must
    not cost the import.
    """
    if not configured():
        raise SignalError("Signal is not configured.")
    body = {"recipient": recipient, "emoji": emoji,
            "target_author": recipient, "timestamp": target_timestamp}
    async with await _client() as client:
        try:
            response = await client.post(
                f"{_base()}/v1/reactions/{settings.signal_number}", json=body)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise SignalError(f"could not react: {exc}") from exc
