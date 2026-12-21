"""
`/api/v1/mailbox` — the Magic Import mailbox, editable rather than redeployed (#148).

Configuring it by environment variable meant that rotating an app password
Google had expired required editing a compose file, creating a Docker secret and
redeploying — a lot of ceremony for a credential that will genuinely need
rotating, and it put the fix in the hands of whoever has SSH rather than
whoever notices it is broken.

## Deployment-level, so one row

`inbound_mail.household_for_sender` looks up `inbound_senders` with no
household filter, so a single mailbox already serves every household and routes
by who sent the message. A per-household mailbox would break that routing for
no gain, so this is one row behind `CAP_MANAGE_HOUSEHOLD`.

## The password is validated, then encrypted, and never comes back

`PUT` logs in over **both** protocols before storing. A credential that can read
but not send breaks precisely the half of the feature nobody tests by hand —
the proposal reply — and it would break silently, hours later, in a background
poll. Failing at the point of entry is the whole point.

It is then stored through `crypto.py`, which refuses when no key is configured
rather than falling back to plaintext. This database is backed up regularly,
so a plaintext app password is not stored once; it is in every
snapshot from now on. And this one reads every message sent to the import
address and can send as that mailbox.
"""
from __future__ import annotations

import asyncio
import imaplib
import smtplib
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crypto
from ..config import settings
from ..db import get_session
from ..jsonapi import iso
from ..models import MailboxConfig, _now
from ..services import mailbox as mailbox_service
from ..webauth import (CAP_MANAGE_HOUSEHOLD, WebError, WebPrincipal,
                       current_household, requires)

router = APIRouter(prefix="/api/v1", tags=["magic import"])


class MailboxOut(BaseModel):
    configured: bool
    #: Where the settings came from, so the card can say that editing here will
    #: take over from the environment rather than silently shadowing it.
    source: str                       # stored | environment | none
    username: Optional[str] = None
    imap_host: Optional[str] = None
    imap_port: Optional[int] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    address: Optional[str] = None
    folder: Optional[str] = None
    enabled: bool = False
    status: Optional[str] = None
    last_error: Optional[str] = None
    last_polled_at: Optional[str] = None
    #: False means no credential can be stored at all — `crypto.py` refuses
    #: rather than writing plaintext, so the form should say so up front.
    credentials_encrypted: bool = False


class MailboxIn(BaseModel):
    username: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=255)
    imap_host: str = Field(default="imap.gmail.com", max_length=160)
    imap_port: int = Field(default=993, ge=1, le=65535)
    smtp_host: str = Field(default="smtp.gmail.com", max_length=160)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    address: Optional[str] = Field(default=None, max_length=255)
    folder: str = Field(default="INBOX", max_length=80)


def _json(row: Optional[MailboxConfig]) -> dict:
    env = mailbox_service.from_settings()
    encrypted = crypto.configured()
    if row is None:
        return {
            "configured": env is not None,
            "source": "environment" if env else "none",
            "username": env.username if env else None,
            "imap_host": env.imap_host if env else settings.mail_imap_host,
            "imap_port": env.imap_port if env else settings.mail_imap_port,
            "smtp_host": env.smtp_host if env else settings.mail_smtp_host,
            "smtp_port": env.smtp_port if env else settings.mail_smtp_port,
            "address": (env.mail_from if env else None),
            "folder": env.folder if env else settings.mail_folder,
            "enabled": env is not None,
            "credentials_encrypted": encrypted,
        }
    return {
        "configured": True, "source": "stored",
        "username": row.username, "imap_host": row.imap_host,
        "imap_port": row.imap_port, "smtp_host": row.smtp_host,
        "smtp_port": row.smtp_port, "address": row.address or row.username,
        "folder": row.folder, "enabled": row.enabled, "status": row.status,
        "last_error": row.last_error, "last_polled_at": iso(row.last_polled_at),
        "credentials_encrypted": encrypted,
    }


@router.get("/mailbox", response_model=MailboxOut)
async def get_mailbox(
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> dict:
    return _json(await mailbox_service.stored(session))


def _check_blocking(body: MailboxIn) -> None:
    """
    Log in over both protocols, or say which one refused.

    Both, because a credential that reads but cannot send breaks the proposal
    reply — the half nobody tests by hand — and it would fail silently in a
    background poll hours later.
    """
    try:
        client = imaplib.IMAP4_SSL(body.imap_host, body.imap_port)
        try:
            client.login(body.username, body.password)
            client.select(body.folder)
        finally:
            try:
                client.logout()
            except Exception:            # noqa: BLE001
                pass
    except imaplib.IMAP4.error as exc:
        raise WebError(
            422, f"IMAP refused that: {exc}. For Gmail this must be an app "
                 f"password, not the account password.",
            code="imap_failed") from exc
    except OSError as exc:
        raise WebError(422, f"Could not reach {body.imap_host}: {exc}",
                       code="imap_unreachable") from exc

    try:
        with smtplib.SMTP(body.smtp_host, body.smtp_port, timeout=20) as server:
            server.starttls()
            server.login(body.username, body.password)
    except smtplib.SMTPException as exc:
        raise WebError(
            422, f"IMAP worked but SMTP refused that: {exc}. Proposals could "
                 f"not be sent, so this is not saved.",
            code="smtp_failed") from exc
    except OSError as exc:
        raise WebError(422, f"Could not reach {body.smtp_host}: {exc}",
                       code="smtp_unreachable") from exc


@router.put("/mailbox", response_model=MailboxOut)
async def put_mailbox(
    body: MailboxIn,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    if not crypto.configured():
        raise WebError(
            422, "SKYLIGHT_SECRET_KEY is not set, so a mailbox password cannot "
                 "be stored. Set it and restart, rather than keeping this "
                 "credential in plaintext.",
            code="no_secret_key")

    await asyncio.to_thread(_check_blocking, body)

    row = await mailbox_service.stored(session)
    if row is None:
        row = MailboxConfig(username=body.username)
        session.add(row)
    row.username = body.username.strip()
    row.password = crypto.encrypt(body.password)
    row.imap_host, row.imap_port = body.imap_host.strip(), body.imap_port
    row.smtp_host, row.smtp_port = body.smtp_host.strip(), body.smtp_port
    row.address = (body.address or "").strip() or None
    row.folder = body.folder.strip() or "INBOX"
    row.enabled = True
    # It just logged in, so whatever was wrong before is not wrong now.
    row.status, row.last_error = "ok", None
    row.updated_at = _now()
    await session.commit()
    await session.refresh(row)
    return _json(row)


@router.delete("/mailbox", response_model=MailboxOut)
async def delete_mailbox(
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Stop using the stored mailbox. The allowlist is left alone — removing a
    credential is not a reason to forget who was allowed to use it.
    """
    row = await mailbox_service.stored(session)
    if row is not None:
        await session.delete(row)
        await session.commit()
    return _json(None)
