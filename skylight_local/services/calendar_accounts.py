"""
Linking, holding and using an external calendar account.

Everything that knows a credential is a credential lives here. Routers get an
account row and a list of calendars; they never see a token, and there is no
code path that returns one through either API — not raw, not redacted, not
"just the last four".

The one piece of real subtlety is `with_token`. An access token lasts an hour,
so a 401 is ordinary rather than exceptional, and every caller would otherwise
have to know that and remember to refresh, persist and retry. It happens once,
here, and callers just say what they wanted to do.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import logging
import secrets
from typing import Awaitable, Callable, Optional, TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crypto
from ..config import settings
from ..models import (CalendarAccount, CalendarEvent, OAuthState, SourceCalendar)
from ..providers import base as providers

log = logging.getLogger("skylight_local")

T = TypeVar("T")

#: How long a connect handshake may sit unfinished. Long enough to read a
#: consent screen and find a password manager; short enough that an abandoned
#: attempt is not a redeemable credential tomorrow.
STATE_TTL = dt.timedelta(minutes=15)

STATUS_ACTIVE = "active"
STATUS_NEEDS_REAUTH = "needs_reauth"
STATUS_REVOKED = "revoked"


class AccountError(RuntimeError):
    """A connect/disconnect problem worth showing the person who caused it."""


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _aware(value: Optional[dt.datetime]) -> Optional[dt.datetime]:
    """SQLite hands back naive datetimes; compare in UTC or not at all."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=dt.timezone.utc)


def redirect_uri() -> str:
    """
    Where the provider sends the browser back.

    Built from `public_base`, **not** `asset_base`. The latter is the origin the
    *device* resolves to us through a DNS override — it is literally
    `app.ourskylight.com` — and handing that to Google as a redirect target
    would be both rejected and embarrassing.
    """
    return f"{settings.public_base}/api/v1/calendar_accounts/callback"


# ---- the connect handshake --------------------------------------------------

def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


async def start_connect(session: AsyncSession, *, household_id: int,
                        provider_name: str, subject: Optional[str] = None,
                        return_to: Optional[str] = None,
                        login_hint: Optional[str] = None) -> tuple[str, str]:
    """Mint a single-use state and return `(authorization_url, state)`."""
    provider = providers.get(provider_name)
    if provider is None:
        raise AccountError(f"Unknown calendar provider: {provider_name!r}.")
    problem = provider.configured()
    if problem:
        raise AccountError(problem)
    if not crypto.configured():
        # Refuse *before* sending anyone to a consent screen. Discovering at the
        # callback that we cannot store what we were just given means the user
        # has already granted access to a server that then throws it away.
        raise AccountError(
            "SKYLIGHT_SECRET_KEY is not set, so the credential could not be "
            "stored. Refusing to start a connection that cannot be completed.")

    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(32)
    session.add(OAuthState(
        state=state,
        household_id=household_id,
        subject=subject,
        provider=provider.name,
        code_verifier=verifier,
        redirect_uri=redirect_uri(),
        return_to=return_to,
        expires_at=_now() + STATE_TTL,
    ))
    await session.flush()
    return provider.authorize_url(state=state, redirect_uri=redirect_uri(),
                                  code_challenge=challenge,
                                  login_hint=login_hint), state


async def complete_connect(session: AsyncSession, *, state: str,
                           code: str) -> CalendarAccount:
    """
    Redeem a state and a code for a stored account.

    The state is consumed here whatever happens next, so a replayed callback
    cannot mint a second account — or, worse, attach one to a household chosen
    by whoever replayed it.
    """
    row = (await session.execute(
        select(OAuthState).where(OAuthState.state == state)
    )).scalar_one_or_none()
    if row is None:
        raise AccountError("Unknown or already-used sign-in state.")
    if row.consumed_at is not None:
        raise AccountError("That sign-in link has already been used.")
    if _aware(row.expires_at) < _now():
        raise AccountError("That sign-in link expired. Start again.")

    row.consumed_at = _now()
    await session.flush()

    provider = providers.get(row.provider)
    if provider is None:
        raise AccountError(f"Unknown calendar provider: {row.provider!r}.")

    tokens = await provider.exchange(code=code, redirect_uri=row.redirect_uri,
                                     code_verifier=row.code_verifier)
    account = None
    if tokens.external_id:
        # Reconnecting the same login updates the row rather than growing a
        # second account, which would double every calendar in the picker and
        # silently double-sync anything already imported.
        account = (await session.execute(
            select(CalendarAccount).where(
                CalendarAccount.household_id == row.household_id,
                CalendarAccount.provider == provider.name,
                CalendarAccount.external_id == tokens.external_id)
        )).scalars().first()
    if account is None:
        account = CalendarAccount(household_id=row.household_id,
                                  provider=provider.name)
        session.add(account)

    # Whoever completed the handshake owns it, if they have a profile. Resolved
    # here rather than carried on the state row so that a link made *during* the
    # handshake still counts — and so the owner is whoever actually consented,
    # not whoever happened to press the button.
    from . import profiles as profiles_svc

    owner = await profiles_svc.profile_for_username(
        session, row.household_id, row.subject)
    if owner is not None:
        account.owner_profile_id = owner.id

    account.external_id = tokens.external_id or account.external_id
    account.email = tokens.email or account.email
    account.display_name = tokens.display_name or account.display_name
    account.scopes = tokens.scopes or account.scopes
    account.status = STATUS_ACTIVE
    account.last_error = None
    _store_tokens(account, tokens.access_token, tokens.refresh_token,
                  tokens.expires_at)
    await session.flush()
    return account


def _store_tokens(account: CalendarAccount, access: Optional[str],
                  refresh: Optional[str], expires_at: Optional[dt.datetime]) -> None:
    """Encrypt and set. `refresh=None` keeps the existing one — see `refresh()`."""
    account.access_token = crypto.encrypt(access)
    if refresh:
        account.refresh_token = crypto.encrypt(refresh)
    account.token_expires_at = expires_at
    account.updated_at = _now()


# ---- using an account -------------------------------------------------------

async def access_token(session: AsyncSession, account: CalendarAccount, *,
                       force_refresh: bool = False) -> str:
    """
    A usable access token, refreshing and persisting if it has expired.

    Raises `NeedsReauth` — after flipping the account — when the refresh token
    itself is dead. That status is what stops the scheduler retrying.
    """
    if account.status == STATUS_NEEDS_REAUTH:
        raise providers.NeedsReauth(
            f"{account.provider} account {account.email or account.id} needs to "
            f"be reconnected.")

    expires = _aware(account.token_expires_at)
    fresh_enough = (account.access_token and not force_refresh
                    and (expires is None or expires > _now()))
    if fresh_enough:
        return crypto.decrypt(account.access_token)

    stored_refresh = crypto.decrypt(account.refresh_token)
    if not stored_refresh:
        await mark_needs_reauth(session, account,
                                "No refresh token is stored for this account.")
        raise providers.NeedsReauth("No refresh token; reconnect the account.")

    provider = providers.get(account.provider)
    if provider is None:
        raise AccountError(f"Unknown calendar provider: {account.provider!r}.")
    try:
        tokens = await provider.refresh(refresh_token=stored_refresh)
    except providers.NeedsReauth as exc:
        await mark_needs_reauth(session, account, str(exc))
        raise

    _store_tokens(account, tokens.access_token, tokens.refresh_token,
                  tokens.expires_at)
    if account.status != STATUS_ACTIVE:
        account.status = STATUS_ACTIVE
        account.last_error = None
    await session.flush()
    return tokens.access_token


async def with_token(session: AsyncSession, account: CalendarAccount,
                     call: Callable[[str], Awaitable[T]]) -> T:
    """
    Run `call(access_token)`, refreshing once if the token turns out to be dead.

    One retry, never a loop: a second 401 after a fresh token means something
    other than expiry, and retrying a rejected credential in a loop is exactly
    what gets an account rate-limited.
    """
    token = await access_token(session, account)
    try:
        return await call(token)
    except providers.TokenExpired:
        token = await access_token(session, account, force_refresh=True)
        return await call(token)


def may_manage(principal, account: CalendarAccount) -> bool:
    """
    May this principal administer this linked account?

    Two cases, and **stricter than `services.profiles.may_manage` on purpose**:

    1. **It is theirs.** The person who connected it, whatever their role.
    2. **Nobody claimed it.** Connected before any profile was linked, so it
       belongs to the household and ordinary `manage_household` applies.

    Anything else is refused — including for a parent, and **including the
    break-glass credential**, which is the one place this diverges from the
    profile rule.

    Why the divergence. The `static` override exists so a broken profile link
    can be repaired, and a profile is household data. A linked account is not:
    it is a standing grant to one person's calendar, and the operations it
    guards use that grant. Discovery in particular enumerates the calendars its
    owner deliberately chose *not* to import, which a shared secret has no
    business reading.

    That leaves no recovery path for an account whose owner is gone — so there
    is no such account: deleting a profile disconnects what it owned
    (`profiles.delete_profile`). The stuck state this override would have
    existed to fix cannot arise.

    Reading the *events* it imports is a separate question and stays open. The
    calendar on the wall is shared on purpose.
    """
    from ..webauth import CAP_MANAGE_HOUSEHOLD

    if account.owner_profile_id is not None:
        return principal.owns(account.owner_profile_id)
    return principal.may(CAP_MANAGE_HOUSEHOLD)


async def mark_needs_reauth(session: AsyncSession, account: CalendarAccount,
                            message: str) -> None:
    account.status = STATUS_NEEDS_REAUTH
    account.last_error = message[:500]
    account.updated_at = _now()
    await session.flush()
    log.warning("calendar account %s (%s) needs reauth: %s",
                account.id, account.provider, message)


async def list_remote_calendars(session: AsyncSession,
                                account: CalendarAccount) -> list[providers.RemoteCalendar]:
    provider = providers.get(account.provider)
    if provider is None:
        raise AccountError(f"Unknown calendar provider: {account.provider!r}.")
    return await with_token(
        session, account, lambda token: provider.list_calendars(access_token=token))


# ---- disconnecting ----------------------------------------------------------

async def disconnect(session: AsyncSession, account: CalendarAccount) -> int:
    """
    Revoke upstream, drop the credentials, and remove what the account imported.

    Imported events are `editable=False` and hold no local edits, so leaving
    them would strand un-deletable rows pointing at an account that no longer
    exists — the same reasoning as `delete_source_calendar`.

    Returns the number of source calendars removed.
    """
    from ..ingest import drop_event                     # local: ingest imports us

    provider = providers.get(account.provider)
    token = crypto.decrypt(account.refresh_token) or crypto.decrypt(account.access_token)
    if provider is not None and token:
        await provider.revoke(token=token)

    sources = (await session.execute(
        select(SourceCalendar).where(
            SourceCalendar.calendar_account_id == account.id)
    )).scalars().all()
    for source in sources:
        events = (await session.execute(
            select(CalendarEvent).where(CalendarEvent.source_calendar_id == source.id)
        )).scalars().all()
        for event in events:
            await drop_event(event, session)
        await session.flush()
        await session.delete(source)

    await session.flush()
    await session.delete(account)
    await session.flush()
    return len(sources)
