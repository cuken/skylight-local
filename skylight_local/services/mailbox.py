"""
The mailbox transport for Magic Import over email (#138).

`inbound_mail` is transport-agnostic on purpose; this is the transport. It
speaks IMAP and SMTP to one ordinary mailbox, which is the arrangement that
made a mail server unnecessary:

    someone emails import@example.com
      -> Cloudflare Email Routing forwards (free, no MX to run)
      -> an ordinary mailbox
      -> this polls it over IMAP and answers over SMTP

**One credential does both directions.** That is why a plain mailbox beat an
inbound webhook: a webhook receives and then leaves sending to a second
integration, and the proposal email is half the feature.

## Nothing here is reachable from outside

Polling is an outbound connection. No port opens, no endpoint appears, and the
mailbox provider absorbs spam and TLS. For a household server that is worth
more than the seconds of latency it costs — and Magic Import is a draft queue,
so the latency costs nothing at all.

## `\\Seen` is the idempotency marker, and it is set last

A message is flagged only after its batch is committed to our database. The
failure modes are not symmetric: flagging first means a crash loses an import
silently, while flagging last means a crash at exactly the wrong moment
re-proposes one — visible, and rejected with a click. Fail toward the one
somebody can see.

## Blocking libraries, deliberately

`imaplib` and `smtplib` are synchronous and excellent. Rather than take on an
async mail dependency for a job that runs every two minutes, each call is
handed to a thread. The alternative is a new dependency for no new capability,
which is the same trade `services/recipe_import.py` declined.
"""
from __future__ import annotations

import asyncio
import email
import imaplib
import logging
import smtplib
from contextlib import contextmanager
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Iterator, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import select

from .. import crypto
from ..config import settings
from ..models import MailboxConfig, _now
from . import inbound_mail, magic_import

log = logging.getLogger("skylight_local")


class MailboxError(RuntimeError):
    """The mailbox could not be reached or refused us."""


@dataclass
class Fetched:
    """One message, with the handle needed to flag it afterwards."""
    uid: str
    raw: bytes


@dataclass
class Resolved:
    """
    The mailbox to use for this round, from wherever it was configured.

    Everything below takes one of these rather than reading `settings`
    directly, which is what lets the credential move into the database (#148)
    without the IMAP and SMTP code learning where it came from.
    """
    username: str
    password: str
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    address: str
    folder: str
    #: The row this came from, when it came from one. `None` means the
    #: environment supplied it and there is nothing to write status back to.
    row: Optional[MailboxConfig] = None

    @property
    def mail_from(self) -> str:
        """What proposals are sent from, and what the reply token is built onto."""
        return self.address or self.username


def from_settings() -> Optional[Resolved]:
    """The environment's mailbox, or None. The default, not the override."""
    if not settings.mail_enabled:
        return None
    return Resolved(
        username=settings.mail_username, password=settings.mail_password,
        imap_host=settings.mail_imap_host, imap_port=settings.mail_imap_port,
        smtp_host=settings.mail_smtp_host, smtp_port=settings.mail_smtp_port,
        address=settings.mail_address, folder=settings.mail_folder)


async def stored(session: AsyncSession) -> Optional[MailboxConfig]:
    """The single configuration row, if somebody has saved one."""
    return (await session.execute(
        select(MailboxConfig).order_by(MailboxConfig.id).limit(1)
    )).scalar_one_or_none()


async def resolve(session: AsyncSession) -> Optional[Resolved]:
    """
    Which mailbox to use: the stored row wins, the environment is the default.

    Same arrangement as `llm_accounts.base_url` over `settings.ollama_url`, and
    for the same reason — a deployment configured by environment keeps working
    with nothing to migrate, and somebody who edits Settings gets what they
    typed.
    """
    row = await stored(session)
    if row is None or not row.enabled:
        return from_settings()
    try:
        password = crypto.decrypt(row.password) or ""
    except crypto.SecretUndecryptable as exc:
        # The key was rotated without keeping the old one, so the stored
        # credential is gone. Say which failure this is: "set the env var" and
        # "re-enter the password" are different jobs.
        raise MailboxError(
            "The stored mailbox password cannot be decrypted. Re-enter it in "
            "Settings.") from exc
    if not (row.username and password):
        return from_settings()
    return Resolved(
        username=row.username, password=password,
        imap_host=row.imap_host, imap_port=row.imap_port,
        smtp_host=row.smtp_host, smtp_port=row.smtp_port,
        address=row.address or "", folder=row.folder, row=row)


# ---- IMAP -------------------------------------------------------------------

@contextmanager
def _imap(cfg: Resolved) -> Iterator[imaplib.IMAP4_SSL]:
    client = imaplib.IMAP4_SSL(cfg.imap_host, cfg.imap_port)
    try:
        client.login(cfg.username, cfg.password)
        yield client
    except imaplib.IMAP4.error as exc:
        # An app password that has been revoked reports as a login failure, and
        # that is worth saying plainly: it is the most likely thing to break
        # here months from now, and the fix is a person regenerating one.
        raise MailboxError(f"Mailbox login failed: {exc}") from exc
    finally:
        try:
            client.logout()
        except Exception:                    # noqa: BLE001
            pass


def _fetch_unseen_blocking(cfg: Resolved, limit: int) -> list[Fetched]:
    out: list[Fetched] = []
    with _imap(cfg) as client:
        client.select(cfg.folder)
        # UIDs, not sequence numbers: sequence numbers shift when anything else
        # touches the mailbox, so a flag written against one can land on the
        # wrong message.
        typ, data = client.uid("search", None, "UNSEEN")
        if typ != "OK":
            raise MailboxError(f"IMAP search failed: {typ}")
        for uid in (data[0] or b"").split()[:limit]:
            # PEEK, so fetching does not set \Seen. Only `mark_seen` does that,
            # and only after the batch is safely committed.
            typ, payload = client.uid("fetch", uid, "(BODY.PEEK[])")
            if typ != "OK" or not payload or not isinstance(payload[0], tuple):
                log.warning("mailbox: could not fetch uid %s", uid)
                continue
            out.append(Fetched(uid=uid.decode(), raw=payload[0][1]))
    return out


def _mark_seen_blocking(cfg: Resolved, uid: str) -> None:
    with _imap(cfg) as client:
        client.select(cfg.folder)
        client.uid("store", uid, "+FLAGS", "(\\Seen)")


async def fetch_unseen(cfg: Resolved,
                       limit: Optional[int] = None) -> list[Fetched]:
    return await asyncio.to_thread(
        _fetch_unseen_blocking, cfg, limit or settings.mail_max_per_round)


async def mark_seen(cfg: Resolved, uid: str) -> None:
    await asyncio.to_thread(_mark_seen_blocking, cfg, uid)


# ---- SMTP -------------------------------------------------------------------

def reply_address(cfg: Resolved, token: str) -> str:
    """
    `import@example.com` plus a token becomes `import+<token>@example.com`.

    Subaddressing is what makes the token an *address* rather than something a
    person has to keep in the body of a reply. Gmail does it natively and
    Cloudflare Email Routing has since July 2025, which is why this works with
    or without a custom domain in front of the mailbox.
    """
    local, _, domain = cfg.mail_from.partition("@")
    return f"{local}+{token}@{domain}" if domain else cfg.mail_from


def _send_blocking(cfg: Resolved, message: EmailMessage) -> None:
    try:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30) as server:
            server.starttls()
            server.login(cfg.username, cfg.password)
            server.send_message(message)
    except smtplib.SMTPException as exc:
        raise MailboxError(f"Could not send mail: {exc}") from exc


async def send(cfg: Resolved, *, to: str, subject: str, body: str,
               reply_to: Optional[str] = None,
               in_reply_to: Optional[str] = None) -> None:
    message = EmailMessage()
    message["From"] = cfg.mail_from
    message["To"] = to
    message["Subject"] = subject
    if reply_to:
        message["Reply-To"] = reply_to
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
        message["References"] = in_reply_to
    # Threads the proposal under the original in most clients, so a household
    # sees one conversation rather than two unrelated messages.
    message.set_content(body)
    await asyncio.to_thread(_send_blocking, cfg, message)


async def send_proposal(session: AsyncSession, cfg: Resolved, batch) -> None:
    """
    Email a proposal back to whoever submitted it.

    The reply address carries the token, so replying is the whole interaction —
    no link to click, no account to be signed into on a phone at the school
    gate.
    """
    items = await magic_import.items_for(session, batch)
    if not batch.submitted_by:
        raise MailboxError(f"Import {batch.id} has nobody to reply to.")
    await send(
        cfg,
        to=batch.submitted_by,
        subject=f"Magic Import: {len(items)} "
                f"{'proposal' if len(items) == 1 else 'proposals'}",
        body=inbound_mail.render_proposal(items),
        reply_to=reply_address(cfg, batch.reply_token or ""))


async def send_receipt(session: AsyncSession, cfg: Resolved, batch) -> None:
    """
    Answer a reply **only when part of it did not land.**

    A reply that worked is applied and not replied to — that is the design, and
    a confirmation for every reply would turn a household's own inbox into a
    log. But `commit()` is per item on purpose: one chore naming a person who
    is not a profile fails while the twelve events beside it succeed, and it
    records a sentence saying which. Staying silent about that is how somebody
    finds out in November that the November thing never got added.

    So: nothing to say when everything landed, and the whole picture — what was
    added as well as what was not — when something did not.

    No `reply_to`: committing spends the token, so this is the end of the
    conversation, and offering an address that would now be refused invites a
    reply that goes nowhere.
    """
    if not batch.submitted_by:
        return
    items = await magic_import.items_for(session, batch)
    failed = sum(1 for i in items if i.status == "failed")
    if not failed:
        return
    await send(
        cfg,
        to=batch.submitted_by,
        subject=f"Magic Import: {failed} could not be added",
        body=inbound_mail.render_receipt(items))


async def send_failure(cfg: Resolved, batch) -> None:
    """
    Say so, rather than leaving a forwarded document unanswered.

    Silence after an email import is indistinguishable from the mail never
    arriving, and somebody will forward it again.
    """
    if not batch.submitted_by:
        return
    await send(cfg, to=batch.submitted_by,
               subject="Magic Import: could not read that",
               body=(batch.error or "Something went wrong reading that document.")
                    + "\n\nNothing was added to your calendar.")


# ---- one polling round ------------------------------------------------------

@dataclass
class RoundResult:
    #: Whether a mailbox resolved at all, so the poller can say so once rather
    #: than logging "nothing configured" every two minutes.
    configured: bool = False
    fetched: int = 0
    submitted: int = 0
    replied: int = 0
    refused: int = 0
    failed: int = 0


async def run_once(session_factory) -> RoundResult:
    """
    Fetch what is unseen, route each message, answer it, flag it.

    Each message is its own transaction and its own try block: one malformed
    message must not stop the mailbox being drained, or a single bad sender
    blocks every household indefinitely.
    """
    result = RoundResult()
    async with session_factory() as session:
        cfg = await resolve(session)
    if cfg is None:
        return result
    result.configured = True

    try:
        messages = await fetch_unseen(cfg)
    except MailboxError as exc:
        # A refused login is the thing most likely to break here months from
        # now — an app password revoked or expired — so it is recorded against
        # the row rather than only logged, and Settings can say why polling
        # stopped instead of merely looking quiet.
        await _mark_needs_credential(session_factory, str(exc))
        raise

    if cfg.row is not None:
        async with session_factory() as session:
            row = await stored(session)
            if row is not None and row.status != "ok":
                row.status, row.last_error = "ok", None
                await session.commit()

    if cfg.row is not None:
        async with session_factory() as session:
            row = await stored(session)
            if row is not None:
                row.last_polled_at = _now()
                await session.commit()

    for fetched in messages:
        result.fetched += 1
        try:
            message = inbound_mail.parse_message(fetched.raw)
            async with session_factory() as session:
                what, batch = await inbound_mail.deliver(session, message)
                await session.commit()

            if what == "submitted":
                result.submitted += 1
                if batch.status == "failed":
                    await send_failure(cfg, batch)
                    result.failed += 1
                else:
                    async with session_factory() as session:
                        await session.refresh(batch) if batch in session else None
                        await send_proposal(session, cfg, batch)
            else:
                result.replied += 1
                async with session_factory() as session:
                    await send_receipt(session, cfg, batch)

        except inbound_mail.MailError as exc:
            # Refusals are logged and the message is still flagged: an address
            # that is not allowed to talk to us will not become allowed by
            # being retried every two minutes, and auto-replying to it is how a
            # mail loop starts.
            log.info("mailbox: refused a message — %s", exc)
            result.refused += 1
        except Exception:                    # noqa: BLE001
            # Left unflagged deliberately, so a transient failure is retried
            # next round rather than swallowed.
            log.exception("mailbox: message %s raised; leaving it unseen",
                          fetched.uid)
            result.failed += 1
            continue

        try:
            await mark_seen(cfg, fetched.uid)
        except MailboxError:
            # The batch is already committed. Re-proposing on the next round is
            # visible and rejectable; losing the import would not be.
            log.warning("mailbox: processed %s but could not flag it; it may "
                        "be proposed again", fetched.uid)
    return result


async def _mark_needs_credential(session_factory, why: str) -> None:
    """
    Record a refused login on the row, when there is one.

    Nothing to write to when the environment supplied the credential — that is
    a redeploy to fix, and the log is where somebody with SSH will look.
    """
    async with session_factory() as session:
        row = await stored(session)
        if row is None:
            return
        row.status, row.last_error = "needs_credential", why[:500]
        await session.commit()
