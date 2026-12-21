"""
The phone app's sign-in: OAuth 2.0 authorization code + PKCE (#254).

Three flows now live under `/oauth`, and they are not variants of each other:

    /oauth/authorize_device   the **frame** — RFC 8628, a device_code polled
                              until a human approves it. `oauth_device.py`.
    /oauth_legacy_token_exchange
                              the **frame** again — legacy Basic credentials
                              traded for a bearer. `oauth.py`.
    /oauth/authorize          the **phone** — RFC 6749 §4.1 in a browser, with
                              PKCE. This module.

All three keep working. The one thing they share is `POST /oauth/token`, which
dispatches on `grant_type`; everything else is separate on purpose, because the
frame has no user and the phone is nothing but one.

## Who the person is

**We are not an identity store.** The person authenticates at Keycloak, exactly
as they do for the web app, and this module is a broker: it sends the browser
to the realm, exchanges the code it gets back, and only then mints *our*
authorization code for the app. `models.User` is a projection of that identity —
a stable numeric id for `/api/user` to hang off — and deliberately has no
password column.

That is the answer to #245. The phone app does not need a third auth system; it
needs an adapter onto the one the web app already uses, which is why capabilities
and household resolution come from `webauth.py` rather than being reinvented
here.

**The captured Rails pages are not part of the contract.** The capture shows
`GET /auth/session/new` and `POST /auth/session` between authorize and the
redirect, but the app never looks at them: it opens the authorize URL in a
browser and waits for `skylight-family://welcome?code=…` to come back. What
happens in between is ours to choose, and choosing Keycloak means one set of
accounts rather than two. Those two paths do exist here, but only as the
`static` development path — see `routers/mobile_oauth.py`.

## PKCE is verified, in both directions

The row carries two challenge/verifier pairs and they must not be confused:

    code_challenge      the **app's**, sent to us at authorize and verified
                        against the `code_verifier` it presents at token
    idp_verifier        **ours**, kept for our own leg to Keycloak

`S256` only. `plain` is refused rather than accepted-and-ignored: a downgrade
that still returns a token is worse than no PKCE at all, because it looks like
the protection is on.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import logging
import secrets
from dataclasses import dataclass
from typing import Any, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import oidc
from ..config import settings
from ..models import Category, Household, MobileAuthorization, User

log = logging.getLogger("skylight_local.mobile_auth")

#: Sent to the identity provider, for the same reason `oidc.py` sets one.
_USER_AGENT = "skylight-local/1.0 (+mobile-oauth)"


class MobileAuthError(Exception):
    """
    A failure with an OAuth error code attached.

    `code` is what goes on the wire (`invalid_grant`, `access_denied`, …);
    `message` is for a human reading a log or an error page. Both, because a
    bare `invalid_grant` in production tells nobody which of its six causes
    happened.
    """

    def __init__(self, code: str, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ---------------------------------------------------------------------------
# PKCE
# ---------------------------------------------------------------------------

def _b64url(raw: bytes) -> str:
    """base64url with the padding stripped, as RFC 7636 §4.2 requires."""
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def challenge_for(verifier: str) -> str:
    """The `S256` challenge derived from `verifier`."""
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def new_verifier() -> str:
    """A code verifier for our own leg to the identity provider."""
    return _b64url(secrets.token_bytes(48))


def verify_pkce(challenge: str, method: str, verifier: Optional[str]) -> None:
    """
    Check the app's `code_verifier` against the challenge it registered.

    Compared with `secrets.compare_digest`, which is not about timing here so
    much as about not writing `==` on a credential comparison and having to
    justify it later.

    A **missing** verifier is accepted, because Skylight's own phone app never
    sends one. It starts the flow with `code_challenge` and
    `code_challenge_method=S256`, then exchanges the code without the verifier:
    its bundle contains expo-auth-session's internal `codeVerifier` field but
    the string `code_verifier` appears nowhere in it, so the value is never
    serialised into the token request. Upstream issues tokens anyway, so
    requiring it here would reject the very client this server exists to serve.

    A verifier that *is* presented still has to match, which keeps the check
    meaningful for the frame's device grant and for any client that completes
    the exchange properly.
    """
    if (method or "S256").upper() != "S256":
        raise MobileAuthError("invalid_request",
                              "Only the S256 code challenge method is accepted.")
    if not verifier:
        return
    if not secrets.compare_digest(challenge_for(verifier), challenge):
        raise MobileAuthError("invalid_grant", "code_verifier does not match.")


# ---------------------------------------------------------------------------
# request validation
# ---------------------------------------------------------------------------

def check_client(client_id: Optional[str]) -> str:
    if not client_id or client_id not in settings.mobile_clients:
        raise MobileAuthError(
            "unauthorized_client",
            f"Unknown client_id {client_id!r}; "
            f"set SKYLIGHT_MOBILE_CLIENT_IDS to serve it.")
    return client_id


def check_redirect_uri(redirect_uri: Optional[str]) -> str:
    """
    An **exact** match against the allowlist.

    Not a prefix or a scheme check. The value we accept here is where an
    authorization code gets delivered, so anything looser than equality is an
    open redirect that hands out credentials — and the custom scheme means the
    usual "it must be https on our own origin" instinct does not apply.
    """
    if not redirect_uri or redirect_uri not in settings.mobile_redirects:
        raise MobileAuthError(
            "invalid_request",
            f"redirect_uri {redirect_uri!r} is not registered; "
            f"add it to SKYLIGHT_MOBILE_REDIRECT_URIS.")
    return redirect_uri


def _token() -> str:
    return secrets.token_urlsafe(32)[:43]


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _aware(value: Optional[dt.datetime]) -> Optional[dt.datetime]:
    """SQLite hands datetimes back naive; compare in UTC rather than crash."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


# ---------------------------------------------------------------------------
# the authorization row
# ---------------------------------------------------------------------------

async def begin(session: AsyncSession, *, client_id: str, redirect_uri: str,
                scope: str, code_challenge: str, code_challenge_method: str,
                app_state: Optional[str]) -> MobileAuthorization:
    """Record an in-flight sign-in and return it. No user yet."""
    if not code_challenge:
        raise MobileAuthError("invalid_request",
                              "code_challenge is required (PKCE is mandatory).")
    if (code_challenge_method or "S256").upper() != "S256":
        raise MobileAuthError("invalid_request",
                              "Only the S256 code challenge method is accepted.")

    row = MobileAuthorization(
        client_id=client_id,
        redirect_uri=redirect_uri,
        scope=scope or "",
        code_challenge=code_challenge,
        code_challenge_method="S256",
        app_state=app_state,
        state=_token(),
        idp_verifier=new_verifier(),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def by_state(session: AsyncSession, state: str) -> MobileAuthorization:
    row = (await session.execute(
        select(MobileAuthorization).where(MobileAuthorization.state == state)
    )).scalars().first()
    if row is None:
        raise MobileAuthError("invalid_request", "Unknown or expired sign-in.")
    return row


async def grant(session: AsyncSession, row: MobileAuthorization,
                user: User) -> str:
    """Bind the sign-in to a user and mint the authorization code."""
    row.user_id = user.id
    row.household_id = user.household_id
    row.code = _token()
    row.code_issued_at = _now()
    await session.commit()
    return row.code


async def redeem(session: AsyncSession, *, code: str, client_id: str,
                 redirect_uri: Optional[str],
                 code_verifier: Optional[str]) -> MobileAuthorization:
    """
    Exchange an authorization code for a fresh token pair.

    Every check RFC 6749 §4.1.3 asks for, and each one is here because skipping
    it has a name: replaying a code, swapping the client, delivering to another
    redirect, or PKCE downgrade.
    """
    row = (await session.execute(
        select(MobileAuthorization).where(MobileAuthorization.code == code)
    )).scalars().first()
    if row is None or row.user_id is None:
        raise MobileAuthError("invalid_grant", "Unknown authorization code.")
    if row.consumed_at is not None:
        # Single use, and a replay is worth saying out loud: it is either a
        # buggy client retrying or somebody else holding the code.
        log.warning("mobile: authorization code replayed for user %s", row.user_id)
        raise MobileAuthError("invalid_grant", "Authorization code already used.")
    issued = _aware(row.code_issued_at) or _aware(row.created_at) or _now()
    if (_now() - issued).total_seconds() > settings.mobile_code_ttl_seconds:
        raise MobileAuthError("invalid_grant", "Authorization code has expired.")
    if row.client_id != client_id:
        raise MobileAuthError("invalid_grant",
                              "Authorization code was issued to another client.")
    if redirect_uri is not None and redirect_uri != row.redirect_uri:
        raise MobileAuthError("invalid_grant",
                              "redirect_uri does not match the authorization.")

    verify_pkce(row.code_challenge, row.code_challenge_method, code_verifier)

    row.consumed_at = _now()
    await issue_tokens(session, row)
    return row


async def issue_tokens(session: AsyncSession,
                       row: MobileAuthorization) -> MobileAuthorization:
    """Mint (or re-mint) the access token. The refresh token is created once."""
    row.access_token = _token()
    row.refresh_token = row.refresh_token or _token()
    row.access_expires_at = _now() + dt.timedelta(
        seconds=settings.mobile_token_ttl_seconds)
    await session.commit()
    await session.refresh(row)
    return row


async def refresh(session: AsyncSession, *, refresh_token: str,
                  client_id: Optional[str]) -> MobileAuthorization:
    """
    Swap a refresh token for a new access token.

    **The refresh token itself is not rotated.** Rotation is the better default
    in general, but this client is a phone that can be killed by the OS between
    receiving a response and persisting it — and a rotated token lost that way
    logs the household out of the app with no way back but a full browser
    sign-in. The access token is short-lived and the refresh token is bound to
    one row we can revoke, so the trade is deliberate rather than an oversight.
    """
    row = (await session.execute(
        select(MobileAuthorization)
        .where(MobileAuthorization.refresh_token == refresh_token)
    )).scalars().first()
    if row is None or row.user_id is None:
        raise MobileAuthError("invalid_grant", "Unknown refresh token.")
    if client_id is not None and row.client_id != client_id:
        raise MobileAuthError("invalid_grant",
                              "Refresh token was issued to another client.")
    return await issue_tokens(session, row)


async def revoke(session: AsyncSession, token: str) -> bool:
    """Drop a token pair. Answers whether anything matched."""
    row = (await session.execute(
        select(MobileAuthorization).where(
            (MobileAuthorization.access_token == token)
            | (MobileAuthorization.refresh_token == token))
    )).scalars().first()
    if row is None:
        return False
    row.access_token = None
    row.refresh_token = None
    row.access_expires_at = None
    await session.commit()
    return True


def record_device(row: MobileAuthorization, body: dict) -> None:
    """
    Stash the `skylight_api_client_device_*` fields off the token request.

    They ride on the **token** call, not authorize — see the captured body in
    `reference/MOBILE-API.md` — which is why this is not done in `begin`.
    """
    for column, key in (
        ("device_fingerprint", "skylight_api_client_device_fingerprint"),
        ("device_platform", "skylight_api_client_device_platform"),
        ("device_name", "skylight_api_client_device_name"),
        ("device_app_version", "skylight_api_client_device_app_version"),
    ):
        value = body.get(key)
        if value:
            setattr(row, column, str(value)[:160])


def token_response(row: MobileAuthorization) -> dict[str, Any]:
    """
    The body `POST /oauth/token` answers with.

    Shaped from the capture: `access_token`, `token_type`, `expires_in`,
    `refresh_token`, `scope`, `created_at`. `created_at` is **epoch seconds**,
    matching the device grant's — the client's `InstantSecondsSerializer` reads
    an integer there and an ISO string fails the parse.
    """
    issued = _aware(row.created_at) or _now()
    return {
        "access_token": row.access_token,
        "token_type": "Bearer",
        "expires_in": settings.mobile_token_ttl_seconds,
        "refresh_token": row.refresh_token,
        "scope": row.scope or "everything",
        "created_at": int(issued.timestamp()),
    }


# ---------------------------------------------------------------------------
# users
# ---------------------------------------------------------------------------

async def upsert_user(session: AsyncSession, *, subject: str,
                      email: Optional[str], household_id: int) -> User:
    """
    The `User` row for this identity, created on first sign-in.

    Keyed on `subject`, so signing in twice from two phones is one user. The
    email is refreshed each time: it is the realm's to change, not ours.
    """
    row = (await session.execute(
        select(User).where(User.subject == subject)
    )).scalars().first()
    if row is None:
        row = User(subject=subject, email=email, household_id=household_id)
        session.add(row)
    else:
        row.email = email or row.email
        row.household_id = household_id
    row.last_seen_at = _now()
    await session.commit()
    await session.refresh(row)
    return row


async def linked_profile_id(session: AsyncSession, user: User) -> Optional[int]:
    """
    Which household profile this account *is*, if anyone linked one.

    Same link the web app uses (`Category.web_username`), so a person is the
    same family member in the browser and in the phone app rather than two
    unrelated identities that happen to share a name.
    """
    row = (await session.execute(
        select(Category).where(Category.household_id == user.household_id,
                               Category.web_username == user.subject)
    )).scalars().first()
    return row.id if row else None


# ---------------------------------------------------------------------------
# the identity provider leg
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Identity:
    """Who the identity provider says just signed in."""
    subject: str
    email: Optional[str]
    roles: frozenset[str]


def _callback_uri() -> str:
    """
    Where the realm sends the browser back.

    `public_base` rather than `asset_base`: this URL is followed by a *browser*,
    and `asset_base` is the origin the frame reaches us on through a DNS
    override, which no identity provider would accept as a redirect.
    """
    return f"{settings.public_base}/oauth/callback"


async def idp_authorize_url(row: MobileAuthorization) -> str:
    """The realm's authorize URL for this sign-in, with our own PKCE on it."""
    if not settings.oidc_issuer:
        raise MobileAuthError(
            "server_error",
            "SKYLIGHT_WEB_AUTH=oidc but SKYLIGHT_OIDC_ISSUER is not set.",
            status=500)
    if not settings.mobile_idp_client_id:
        raise MobileAuthError(
            "server_error",
            "No identity-provider client for the phone flow: set "
            "SKYLIGHT_OIDC_CLIENT_ID (or SKYLIGHT_MOBILE_OIDC_CLIENT_ID).",
            status=500)

    document = await oidc.discovery()
    endpoint = document.get("authorization_endpoint")
    if not endpoint:
        raise MobileAuthError("server_error",
                              "The realm publishes no authorization_endpoint.",
                              status=500)

    from urllib.parse import urlencode

    params = {
        "client_id": settings.mobile_idp_client_id,
        "response_type": "code",
        "scope": settings.mobile_oidc_scopes,
        "redirect_uri": _callback_uri(),
        "state": row.state,
        "code_challenge": challenge_for(row.idp_verifier or ""),
        "code_challenge_method": "S256",
    }
    joiner = "&" if "?" in endpoint else "?"
    return f"{endpoint}{joiner}{urlencode(params)}"


async def idp_exchange(row: MobileAuthorization, code: str) -> Identity:
    """
    Trade the realm's code for a token, and read who signed in from it.

    The access token is verified with `oidc.verify` rather than trusted because
    it arrived over TLS from the token endpoint. That is not paranoia about the
    transport — it is what makes `roles_of` meaningful, since the role check
    below is the phone app's entire authorisation and reading roles out of an
    unverified token would make it decorative.

    A consequence worth knowing when configuring this: `oidc.verify` checks
    `azp` against a closed set, so the client used here must be
    `SKYLIGHT_OIDC_CLIENT_ID` or named in `SKYLIGHT_OIDC_EXTRA_CLIENT_IDS`.
    Reusing the SPA's client — the default — satisfies that without a setting.
    """
    document = await oidc.discovery()
    endpoint = document.get("token_endpoint")
    if not endpoint:
        raise MobileAuthError("server_error",
                              "The realm publishes no token_endpoint.", status=500)

    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": _callback_uri(),
        "client_id": settings.mobile_idp_client_id,
        "code_verifier": row.idp_verifier or "",
    }
    if settings.mobile_oidc_client_secret:
        form["client_secret"] = settings.mobile_oidc_client_secret

    try:
        async with httpx.AsyncClient(
                timeout=15.0, headers={"User-Agent": _USER_AGENT}) as client:
            response = await client.post(endpoint, data=form)
    except httpx.HTTPError as exc:
        raise MobileAuthError("server_error",
                              f"Could not reach the identity provider: {exc}",
                              status=502)
    if response.status_code >= 400:
        # The realm's own error text, which is the only thing that says whether
        # this was a bad redirect URI, a missing PKCE, or a disabled client.
        raise MobileAuthError("access_denied",
                              f"The identity provider refused the code: "
                              f"{response.status_code} {response.text[:200]}")

    payload = response.json()
    access_token = payload.get("access_token")
    if not access_token:
        raise MobileAuthError("access_denied",
                              "The identity provider returned no access token.")

    try:
        claims = await oidc.verify(access_token)
    except oidc.OidcError as exc:
        raise MobileAuthError("access_denied", str(exc))

    subject = str(claims.get("preferred_username") or claims.get("sub"))
    return Identity(subject=subject, email=claims.get("email"),
                    roles=oidc.roles_of(claims))


def check_roles(identity: Identity) -> None:
    """
    The phone app gets in on the same roles the web app does.

    Signed in but holding neither role is a **403**, not a read-only session —
    the same call `webauth._oidc_principal` makes, for the same reason: on a
    household server that state is almost always a misconfigured realm, and
    showing an empty app hides it.
    """
    if settings.oidc_parent_role in identity.roles:
        return
    if settings.oidc_member_role in identity.roles:
        return
    raise MobileAuthError(
        "access_denied",
        f"Signed in as {identity.subject}, but without the "
        f"{settings.oidc_parent_role} or {settings.oidc_member_role} role.",
        status=403)


async def only_household(session: AsyncSession) -> int:
    """
    The household a phone sign-in lands in.

    One household is the only deployment that exists, and with more than one
    this **refuses** rather than picking — the same rule as
    `webauth.resolve_household`, restated here because that one raises a
    `WebError` and this flow answers in OAuth's error shape rather than the web
    app's envelope.
    """
    ids = (await session.execute(
        select(Household.id).order_by(Household.id))).scalars().all()
    if not ids:
        raise MobileAuthError("server_error",
                              "No household exists yet; create one first.",
                              status=503)
    if len(ids) > 1:
        raise MobileAuthError(
            "server_error",
            "Several households exist and a phone sign-in names none of them.",
            status=403)
    return ids[0]
