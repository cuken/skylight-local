"""
`/api/v1/inbound_senders` — who may email documents into a household (#138).

Until now this table had no UI, so allowing an address meant a hand-written
`INSERT`. That is the difference between a feature that is deployed and one that
is usable, and it is the last thing standing between "forward a flyer" and
"draft events appear".

## Why an allowlist at all, given a submission only proposes

Nothing an emailed submission does reaches the calendar: it creates a batch of
proposals somebody still has to approve. So this is not a security boundary in
the way the reply token is — it is there so a stranger who learns the address
cannot fill the household's review queue with rubbish, and so we do not spend
GPU time reading whatever arrives.

The reply path is governed by `import_batches.reply_token`, **not** by this
list, and deliberately: `From:` is a suggestion, so treating a matching sender
as authority would turn this into a list of addresses worth spoofing.

## Exact addresses only

No wildcards, no domain matching. "Anyone at gmail.com" is a very different
grant from "these four people", and the shape of the input should not make the
first one a typo away from the second.
"""
from __future__ import annotations

import re
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import get_session
from ..jsonapi import iso
from ..models import InboundSender
from ..webauth import (CAP_MANAGE_HOUSEHOLD, WebError, WebPrincipal,
                       current_household, requires)

router = APIRouter(prefix="/api/v1", tags=["magic import"])

#: Deliberately permissive about the local part and strict about the shape.
#: Validating an address properly is famously not worth it — the real check is
#: whether mail from it ever arrives.
ADDRESS = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")

#: A Signal account identity: an ACI (UUID) or, for envelopes that still carry
#: one, an E.164 number.
#:
#: **The UUID is the normal case.** Signal identifies accounts by ACI and
#: `sourceNumber` comes back null on ordinary inbound messages, so an allowlist
#: holding only phone numbers matches nothing. Both are accepted because an
#: envelope may supply either, and `inbound_signal.household_for` tries every
#: identity it was given.
SIGNAL_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SIGNAL_E164 = re.compile(r"^\+[1-9]\d{6,14}$")

CHANNELS = ("email", "signal")


class SenderOut(BaseModel):
    id: int
    address: str
    label: Optional[str] = None
    channel: str = "email"
    created_at: Optional[str] = None


class SendersOut(BaseModel):
    senders: list[SenderOut]
    #: Where documents are sent. Shown in the UI because an allowlist is
    #: useless to somebody who does not know the address it guards.
    import_address: Optional[str] = None
    #: False when no mailbox is configured, so the screen can say the feature is
    #: not switched on rather than implying an empty list is the only problem.
    mail_enabled: bool = False


class SenderIn(BaseModel):
    address: str = Field(min_length=3, max_length=255)
    label: Optional[str] = Field(default=None, max_length=120)
    #: email | signal. Defaults to email so every existing caller is unchanged.
    channel: str = Field(default="email", max_length=16)


def _json(row: InboundSender) -> dict:
    return {"id": row.id, "address": row.address, "label": row.label,
            "channel": row.channel or "email", "created_at": iso(row.created_at)}


def _check(channel: str, address: str) -> str:
    """
    Validate an identity for its channel, and return it normalised.

    Per channel rather than one rule: an address and a Signal ACI have nothing
    in common, and a single permissive check would let a typo'd email be
    accepted as a Signal identity and then silently never match anything.
    """
    if channel == "email":
        if not ADDRESS.match(address):
            raise WebError(422, f"{address!r} is not an email address.",
                           code="bad_address")
        if "+" in address.split("@")[0]:
            # A subaddress would never match: `parse_message` compares the
            # envelope sender, and nobody sends *from* a plus address. Saying
            # so beats accepting a row that silently never matches anything.
            raise WebError(
                422, "Use the plain address without a +tag — mail is matched "
                     "on who it was sent from, and that is never a "
                     "subaddress.", code="bad_address")
        return address

    if SIGNAL_UUID.match(address) or SIGNAL_E164.match(address):
        return address
    raise WebError(
        422, f"{address!r} is not a Signal account. Use the sender's UUID — "
             f"have them message the bot and read `sourceUuid` off the "
             f"receive payload — or their number in E.164.",
        code="bad_address")


@router.get("/inbound_senders", response_model=SendersOut)
async def list_senders(
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> dict:
    rows = (await session.execute(
        select(InboundSender)
        .where(InboundSender.household_id == principal.household_id)
        .order_by(InboundSender.address)
    )).scalars()
    return {
        "senders": [_json(r) for r in rows],
        "import_address": settings.mail_from or None,
        "mail_enabled": settings.mail_enabled,
    }


@router.post("/inbound_senders", status_code=201, response_model=SenderOut)
async def add_sender(
    body: SenderIn,
    # Who may put things in front of the whole household is a household-level
    # decision, the same as which model reads their photos.
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    channel = (body.channel or "email").strip().lower()
    if channel not in CHANNELS:
        raise WebError(422, f"Unknown channel {body.channel!r}.",
                       code="bad_channel")
    address = _check(channel, (body.address or "").strip().lower())

    existing = (await session.execute(
        select(InboundSender).where(
            InboundSender.household_id == principal.household_id,
            InboundSender.channel == channel,
            InboundSender.address == address)
    )).scalar_one_or_none()
    if existing is not None:
        # Idempotent rather than a 409: the UI should not have to know whether
        # somebody already added their partner's address.
        return _json(existing)

    row = InboundSender(household_id=principal.household_id, address=address,
                        channel=channel,
                        label=(body.label or "").strip() or None)
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return _json(row)


@router.delete("/inbound_senders/{sender_id}", status_code=204)
async def remove_sender(
    sender_id: int,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> None:
    row = await session.get(InboundSender, sender_id)
    # Another household's is a 404, never a 403 — same rule as everywhere.
    if row is None or row.household_id != principal.household_id:
        raise WebError(404, f"No such sender: {sender_id}.")
    await session.delete(row)
    await session.commit()
