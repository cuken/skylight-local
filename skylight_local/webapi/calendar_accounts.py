"""
Linking external calendar accounts, from the web app.

**Parent-only, all of it.** Connecting an account grants this server standing
access to somebody's calendar — and, for a two-way source, the ability to change
it. That is not a "write" in the sense the calendar screen means, so it hangs off
`manage_household` alongside profiles and frames rather than off `write`.

The callback is the one unauthenticated route here, and deliberately so: it is
the *provider* redirecting a browser back, and that browser carries no bearer
token. The credential on that request is the state parameter — single-use, short
TTL, bound to the household and the principal that started it, and paired with a
PKCE verifier the browser never saw.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import get_session
from ..jsonapi import iso
from ..models import CalendarAccount, Category, OAuthState, SourceCalendar
from ..providers import base as providers
from ..services import calendar_accounts as accounts
from ..webauth import (CAP_MANAGE_HOUSEHOLD, CAP_READ, CAP_WRITE, WebError,
                       WebPrincipal, current_household, requires)

log = logging.getLogger("skylight_local")

router = APIRouter(prefix="/api/v1", tags=["calendar accounts"])


# ---- response models (#87) -------------------------------------------------

class RemoteCalendarOut(BaseModel):
    remote_id: str
    name: str
    color: Optional[str]
    primary: bool
    access_role: Optional[str]
    can_write: bool
    imported: bool
    source_calendar_id: Optional[int]


class CalendarAccountOut(BaseModel):
    id: int
    provider: str
    email: Optional[str]
    display_name: Optional[str]
    status: str
    last_error: Optional[str]
    needs_reauth: bool
    calendars: int
    connected_at: Optional[str]
    owner_profile_id: Optional[int]
    #: Whether *this caller* may touch it, not a property of the account.
    manageable: bool


class ProviderOut(BaseModel):
    provider: str
    available: bool
    unavailable_reason: Optional[str]
    supports_writeback: bool


class ProvidersOut(BaseModel):
    providers: list[ProviderOut]
    credentials_encrypted: bool


class AccountsOut(BaseModel):
    accounts: list[CalendarAccountOut]


class AuthorizeOut(BaseModel):
    authorize_url: str
    state: str
    expires_in: int


class RemoteCalendarsOut(BaseModel):
    calendars: list[RemoteCalendarOut]


class ImportedSourceOut(BaseModel):
    id: int
    remote_id: str
    direction: str
    category_id: Optional[int]
    color: Optional[str]


class ImportedOut(BaseModel):
    source_calendars: list[ImportedSourceOut]


class DisconnectedOut(BaseModel):
    disconnected: int
    source_calendars_removed: int


#: Where the browser lands when the handshake finishes and nothing better was
#: asked for. Relative, and validated as such — see `_safe_return`.
DEFAULT_RETURN = "/app/calendars"


class ConnectRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=32)
    #: Where to send the browser afterwards. Must be a path on this origin.
    return_to: Optional[str] = None
    #: Which address they mean, so the provider can skip its account chooser.
    #: A hint only — they can still pick a different one, so nothing downstream
    #: may assume the account that comes back is this one.
    login_hint: Optional[str] = Field(default=None, max_length=160)


class CalendarSelection(BaseModel):
    remote_id: str = Field(min_length=1, max_length=255)
    category_id: Optional[int] = None
    name: Optional[str] = None
    color: Optional[str] = None
    direction: str = "one_way"


class LinkRequest(BaseModel):
    calendars: list[CalendarSelection] = Field(min_length=1)


def _with(target: str, query: str) -> str:
    """
    Append a query string, joining correctly.

    `return_to` may already carry one — the UI puts the chosen sync direction
    there — and blindly appending `?` would produce a second question mark and a
    URL that parses to nothing useful.
    """
    return f"{target}{'&' if '?' in target else '?'}{query}"


def _safe_return(value: Optional[str]) -> str:
    """
    A same-origin path, or the default.

    An absolute URL here would make this an open redirect hanging off an
    endpoint that anyone can reach — the callback is unauthenticated by
    necessity. Only a rooted path is accepted, and `//host` is rejected because
    browsers read it as protocol-relative and follow it off-site.
    """
    if not value or not value.startswith("/") or value.startswith("//"):
        return DEFAULT_RETURN
    return value


def _account_json(account: CalendarAccount, calendars: int = 0,
                  manageable: bool = True) -> dict:
    """
    What the UI is allowed to know.

    No token field appears here in any form. Not raw, not redacted, not a
    prefix — a credential that is never rendered cannot be leaked by a screenshot,
    a log line or a browser extension.
    """
    return {
        "id": account.id,
        "provider": account.provider,
        "email": account.email,
        "display_name": account.display_name,
        "status": account.status,
        "last_error": account.last_error,
        "needs_reauth": account.status == accounts.STATUS_NEEDS_REAUTH,
        "calendars": calendars,
        "connected_at": iso(account.created_at),
        "owner_profile_id": account.owner_profile_id,
        # Visible to the whole household, administrable only by its owner. The
        # UI needs both facts: hiding it entirely would make the calendar's
        # events look like they came from nowhere.
        "manageable": manageable,
    }


async def _owned(account_id: int, principal: WebPrincipal,
                 session: AsyncSession) -> CalendarAccount:
    """
    The account, if this principal may administer it.

    Another household's is a 404 — never a 403, which would confirm the id
    exists. Somebody else's *within* the household is a 403, because there the
    existence is not a secret (it shows in the list) and only the authority is
    withheld; saying "not found" about a row they can see would just look broken.
    """
    account = await session.get(CalendarAccount, account_id)
    if account is None or account.household_id != principal.household_id:
        raise WebError(404, f"No such calendar account: {account_id}.")
    if not accounts.may_manage(principal, account):
        raise WebError(
            403, f"That {account.provider} account belongs to somebody else. "
                 f"Being a parent is authority over the household, not over a "
                 f"person's calendar credentials.",
            code="not_your_account")
    return account


# ---- providers on offer -----------------------------------------------------

@router.get("/calendar_providers", response_model=ProvidersOut)
async def list_providers(
    principal: WebPrincipal = Depends(current_household),
) -> dict:
    """
    What can be connected, and what is missing before it can be.

    `configured` is surfaced rather than hidden so the UI can grey out Google
    with a reason instead of offering a button that fails at the consent screen.
    """
    out = []
    for name, provider in sorted(providers.REGISTRY.items()):
        problem = provider.configured()
        out.append({
            "provider": name,
            "available": problem is None,
            "unavailable_reason": problem,
            "supports_writeback": provider.supports_writeback,
        })
    return {"providers": out,
            "credentials_encrypted": bool(settings.secret_key)}


# ---- the handshake ----------------------------------------------------------

@router.post("/calendar_accounts/connect", response_model=AuthorizeOut)
async def connect(
    body: ConnectRequest,
    # Deliberately not parent-only. Connecting *your own* calendar is a thing
    # you do to yourself, and the account that results is yours — the ownership
    # rule below is what keeps it that way. Requiring a parent would mean either
    # nobody else can sync their calendar, or a parent holds everyone's
    # credentials, and the second is the outcome that rule exists to prevent.
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    try:
        url, state = await accounts.start_connect(
            session,
            household_id=principal.household_id,
            provider_name=body.provider,
            subject=principal.subject,
            return_to=_safe_return(body.return_to),
            login_hint=(body.login_hint or "").strip() or None)
    except accounts.AccountError as exc:
        raise WebError(422, str(exc), code="cannot_connect")
    await session.commit()
    return {"authorize_url": url, "state": state,
            "expires_in": int(accounts.STATE_TTL.total_seconds())}


@router.get("/calendar_accounts/callback", include_in_schema=False)
async def callback(
    state: str = Query(default=""),
    code: str = Query(default=""),
    error: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    """
    The provider sending the browser back. Unauthenticated by necessity.

    Always a redirect, never JSON: a person is looking at this, in a tab, and a
    raw error envelope is not an answer to "did that work?". The outcome rides
    on the query string for the SPA to render.
    """
    # Read where to land *before* redeeming: `complete_connect` consumes the
    # state row, and by then there is nothing left to ask.
    return_to = DEFAULT_RETURN
    if state:
        row = (await session.execute(
            select(OAuthState).where(OAuthState.state == state)
        )).scalar_one_or_none()
        if row is not None:
            return_to = _safe_return(row.return_to)

    if error:
        log.info("calendar connect: provider returned error=%s", error)
        return RedirectResponse(_with(return_to, "calendar_connect=denied"),
                                status_code=303)

    if not state or not code:
        return RedirectResponse(_with(return_to, "calendar_connect=invalid"),
                                status_code=303)

    try:
        account = await accounts.complete_connect(session, state=state, code=code)
    except accounts.AccountError as exc:
        await session.commit()      # the state was consumed; keep that
        log.warning("calendar connect failed: %s", exc)
        return RedirectResponse(_with(return_to, "calendar_connect=failed"),
                                status_code=303)
    except providers.ProviderError as exc:
        await session.commit()
        log.warning("calendar connect rejected by provider: %s", exc)
        return RedirectResponse(_with(return_to, "calendar_connect=refused"),
                                status_code=303)

    await session.commit()
    return RedirectResponse(
        _with(return_to, f"calendar_connect=ok&account={account.id}"), status_code=303)


# ---- linked accounts --------------------------------------------------------

@router.get("/calendar_accounts", response_model=AccountsOut)
async def list_accounts(
    principal: WebPrincipal = Depends(requires(CAP_READ)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    rows = (await session.execute(
        select(CalendarAccount)
        .where(CalendarAccount.household_id == principal.household_id)
        .order_by(CalendarAccount.id)
    )).scalars().all()
    counts = dict((await session.execute(
        select(SourceCalendar.calendar_account_id, func.count(SourceCalendar.id))
        .where(SourceCalendar.household_id == principal.household_id)
        .group_by(SourceCalendar.calendar_account_id)
    )).all())
    return {"accounts": [
        _account_json(a, counts.get(a.id, 0), accounts.may_manage(principal, a))
        for a in rows]}


@router.get("/calendar_accounts/{account_id}/calendars", response_model=RemoteCalendarsOut)
async def discover(
    account_id: int,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    What this account exposes, and which of them we already import.

    Connecting must never silently subscribe to all sixteen of somebody's Google
    calendars — the picker is the point, and `imported` is what lets it show
    ticked boxes rather than offering duplicates.
    """
    account = await _owned(account_id, principal, session)
    try:
        remote = await accounts.list_remote_calendars(session, account)
    except providers.NeedsReauth as exc:
        await session.commit()          # persist the status flip
        raise WebError(409, str(exc), code="needs_reauth")
    except providers.ProviderError as exc:
        raise WebError(502, f"Could not read calendars: {exc}",
                       code="provider_error")
    await session.commit()

    existing = {row.remote_id: row for row in (await session.execute(
        select(SourceCalendar).where(
            SourceCalendar.calendar_account_id == account.id)
    )).scalars().all()}

    # Refresh the stored labels while we have the authoritative ones in hand.
    # Renaming a calendar in Google is ordinary, and without this our copy of
    # the name is fixed at whatever it was on the day it was linked — so the
    # list would keep showing a name that no longer exists anywhere else.
    renamed = False
    for cal in remote:
        row = existing.get(cal.remote_id)
        if row is None:
            continue
        if row.display_name != cal.name or (cal.color and row.color != cal.color):
            row.display_name, row.color = cal.name, cal.color or row.color
            renamed = True
    if renamed:
        await session.commit()

    provider = providers.get(account.provider)
    return {"calendars": [{
        "remote_id": cal.remote_id,
        "name": cal.name,
        "color": cal.color,
        "primary": cal.primary,
        "access_role": cal.access_role,
        # Both must hold for a two-way source to be offered: the provider has to
        # implement write-back at all, and this particular calendar has to be one
        # the account may write to. A shared read-only calendar is the common case.
        "can_write": bool(cal.writable and provider
                          and provider.supports_writeback),
        "imported": cal.remote_id in existing,
        "source_calendar_id": getattr(existing.get(cal.remote_id), "id", None),
    } for cal in remote]}


@router.post("/calendar_accounts/{account_id}/calendars", status_code=201, response_model=ImportedOut)
async def link(
    account_id: int, body: LinkRequest,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Import the chosen calendars, one `source_calendar` each."""
    account = await _owned(account_id, principal, session)
    provider = providers.get(account.provider)

    remote = {cal.remote_id: cal for cal in await accounts.list_remote_calendars(
        session, account)}
    existing = {row.remote_id: row for row in (await session.execute(
        select(SourceCalendar).where(
            SourceCalendar.calendar_account_id == account.id)
    )).scalars().all()}

    created = []
    for choice in body.calendars:
        upstream = remote.get(choice.remote_id)
        if upstream is None:
            raise WebError(422, f"{account.provider} has no calendar "
                                f"{choice.remote_id!r} on this account.",
                           field="remote_id")
        if choice.category_id is not None:
            category = await session.get(Category, choice.category_id)
            if category is None or category.household_id != principal.household_id:
                raise WebError(404, f"No such profile: {choice.category_id}.",
                               field="category_id")

        direction = _check_direction(choice.direction, provider, upstream)
        row = existing.get(choice.remote_id)
        if row is None:
            row = SourceCalendar(household_id=principal.household_id,
                                 provider=account.provider,
                                 calendar_account_id=account.id,
                                 remote_id=choice.remote_id,
                                 email=account.email)
            session.add(row)
        row.direction = direction
        row.display_name = choice.name or upstream.name
        row.category_id = choice.category_id
        row.color = choice.color or upstream.color
        row.enabled = True
        # A calendar that has never synced has no cursor, so the first round is a
        # full enumeration — which is what a first import has to be.
        row.sync_token = None
        await session.flush()
        created.append(row)

    await session.commit()
    return {"source_calendars": [{
        "id": row.id, "remote_id": row.remote_id, "direction": row.direction,
        "category_id": row.category_id, "color": row.color,
    } for row in created]}


def _check_direction(value: str, provider, upstream) -> str:
    """
    The `two_way` resolution.

    It used to mean "set `editable=True`, let somebody change an imported event,
    then silently revert it on the next sync". Now it means the change is pushed
    — so it may only be set where there is something to push it through, and
    saying no here is the honest answer rather than an unkept promise.
    """
    direction = (value or "one_way").strip().lower()
    if direction not in ("one_way", "two_way"):
        raise WebError(422, "`direction` must be `one_way` or `two_way`.",
                       field="direction")
    if direction == "two_way":
        if provider is None or not provider.supports_writeback:
            raise WebError(
                422, "This provider cannot write changes back, so `two_way` "
                     "would let an edit be made and then silently reverted.",
                field="direction")
        if not upstream.writable:
            raise WebError(
                422, f"You have {upstream.access_role or 'read-only'} access to "
                     f"{upstream.name!r}, so edits cannot be saved to it.",
                field="direction")
    return direction


@router.delete("/calendar_accounts/{account_id}", response_model=DisconnectedOut)
async def disconnect(
    account_id: int,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Unlink, revoking upstream and removing what it imported.

    The imported events go with it. They are `editable=False` and hold no local
    edits, so keeping them would leave un-deletable rows pointing at an account
    that no longer exists — the same reasoning `delete_source_calendar` already
    follows.
    """
    account = await _owned(account_id, principal, session)
    removed = await accounts.disconnect(session, account)
    await session.commit()
    return {"disconnected": account_id, "source_calendars_removed": removed}
