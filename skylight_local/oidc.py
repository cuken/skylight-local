"""
Verifying Keycloak access tokens.

Split out of `webauth.py` so the trust decision — is this token real, and who
does it say you are — sits on its own and can be read in one sitting.

Verification is **local**: signature against the realm's JWKS, then the
registered claims. No introspection round trip per request, because that would
put the identity provider on the critical path of every API call and turn a
Keycloak hiccup into a household-wide outage.

Two things that are easy to get wrong and are therefore explicit here:

* **The algorithm is pinned to RS256.** Accepting whatever the token's own
  header asks for is how `alg: none` and HS256-signed-with-the-public-key
  attacks work. PyJWT will not do that unless asked; we do not ask.

* **`azp`, not just `aud`.** Keycloak's audience handling depends on realm and
  client scope configuration, and a token minted for a *different* client in
  the same realm can carry an audience that looks acceptable. `azp` names the
  client that actually obtained the token, so it is checked separately.
"""
from __future__ import annotations

import time
from typing import Any, Optional

import httpx
import jwt
from jwt import PyJWKSet

from .config import settings

#: Sent on every request to the identity provider.
#:
#: `auth.example.com` resolves to Cloudflare, so this traffic leaves the
#: LAN and comes back through a tunnel with a bot filter in front of it. That
#: filter rejects some default client agents outright -- `Python-urllib` gets a
#: 403 before Keycloak sees the request at all, while `python-httpx` is
#: currently allowed. Relying on that staying true is not a plan, so we name
#: ourselves rather than inherit whatever the HTTP library calls itself.
_USER_AGENT = "skylight-local/1.0 (+oidc)"

#: Cached JWKS, and when it was fetched. A key rotation recovers either when
#: the TTL lapses or immediately on seeing an unknown `kid` — whichever is
#: first, so a rotation does not lock the household out for the TTL.
_jwks: Optional[PyJWKSet] = None
_jwks_fetched_at: float = 0.0
_jwks_url: str = ""

#: The realm's discovery document, cached on the same TTL as the JWKS.
#:
#: Read by the phone app's browser flow (#254), which needs
#: `authorization_endpoint` and `token_endpoint` — verification alone only ever
#: needed `jwks_uri`. Cached because it is fetched on every sign-in and a realm
#: does not move between them.
_discovery: Optional[dict[str, Any]] = None
_discovery_fetched_at: float = 0.0


class OidcError(Exception):
    """Token rejected. The message is safe to show a caller."""


def _discovery_url() -> str:
    if not settings.oidc_issuer:
        raise OidcError("SKYLIGHT_OIDC_ISSUER is not set.")
    return f"{settings.oidc_issuer}/.well-known/openid-configuration"


async def _fetch_jwks(force: bool = False) -> PyJWKSet:
    """The realm's signing keys, cached."""
    global _jwks, _jwks_fetched_at, _jwks_url

    fresh = (_jwks is not None
             and not force
             and (time.monotonic() - _jwks_fetched_at) < settings.oidc_jwks_ttl)
    if fresh:
        return _jwks

    async with httpx.AsyncClient(
            timeout=10.0, headers={"User-Agent": _USER_AGENT}) as client:
        if not _jwks_url or force:
            # Named for what it is rather than `discovery`, which is now a
            # module-level function this would shadow inside this body.
            openid_config = await client.get(_discovery_url())
            openid_config.raise_for_status()
            _jwks_url = openid_config.json()["jwks_uri"]
        response = await client.get(_jwks_url)
        response.raise_for_status()

    _jwks = PyJWKSet.from_dict(response.json())
    _jwks_fetched_at = time.monotonic()
    return _jwks


def reset_cache() -> None:
    """Drop the cached JWKS and discovery. Used by tests, and after a
    configuration change."""
    global _jwks, _jwks_fetched_at, _jwks_url
    global _discovery, _discovery_fetched_at
    _jwks, _jwks_fetched_at, _jwks_url = None, 0.0, ""
    _discovery, _discovery_fetched_at = None, 0.0


async def discovery(force: bool = False) -> dict[str, Any]:
    """
    The realm's OpenID configuration, cached.

    `OidcError` rather than an `httpx` exception on failure, so a caller that
    already handles "the IdP said no" does not also have to handle "the IdP was
    unreachable" as a different kind of thing.
    """
    global _discovery, _discovery_fetched_at

    fresh = (_discovery is not None
             and not force
             and (time.monotonic() - _discovery_fetched_at) < settings.oidc_jwks_ttl)
    if fresh:
        return _discovery

    try:
        async with httpx.AsyncClient(
                timeout=10.0, headers={"User-Agent": _USER_AGENT}) as client:
            response = await client.get(_discovery_url())
            response.raise_for_status()
            document = response.json()
    except httpx.HTTPError as exc:
        raise OidcError(f"Could not reach the identity provider: {exc}")

    _discovery, _discovery_fetched_at = document, time.monotonic()
    return document


async def _signing_key(token: str):
    # Anything at all can arrive in an Authorization header -- a static token
    # from an older client, a truncated paste, a cookie. Parsing the header has
    # to fail as a rejection, not as an unhandled exception: the latter is a
    # 500, which reads as "the server is broken" rather than "log in again".
    try:
        kid = jwt.get_unverified_header(token).get("kid")
    except jwt.InvalidTokenError:
        raise OidcError("Malformed token.")
    for attempt in (False, True):                # second pass forces a refetch
        keys = await _fetch_jwks(force=attempt)
        for key in keys.keys:
            if key.key_id == kid:
                return key.key
    raise OidcError("Token signed by an unknown key.")


async def verify(token: str) -> dict[str, Any]:
    """
    Return the token's claims, or raise `OidcError`.

    Everything that could let an unacceptable token through is stated as an
    argument rather than left to a default.
    """
    try:
        key = await _signing_key(token)
    except httpx.HTTPError as exc:
        # The IdP being unreachable is not the caller's fault and must not read
        # as "your credentials are bad" — that sends someone off re-logging-in
        # to fix an outage.
        raise OidcError(f"Could not reach the identity provider: {exc}")

    options = {
        "require": ["exp", "iat", "iss", "sub"],
        "verify_signature": True,
        "verify_exp": True,
        "verify_iat": True,
        "verify_iss": True,
        # Audience is verified below only when one is configured; Keycloak
        # realms differ on whether the client id lands in `aud`.
        "verify_aud": bool(settings.oidc_audience),
    }
    try:
        claims = jwt.decode(
            token,
            key=key,
            algorithms=["RS256"],          # pinned; never read from the token
            issuer=settings.oidc_issuer,
            audience=settings.oidc_audience or None,
            options=options,
        )
    except jwt.ExpiredSignatureError:
        raise OidcError("Token has expired.")
    except jwt.InvalidIssuerError:
        raise OidcError("Token was issued by a different realm.")
    except jwt.InvalidAudienceError:
        raise OidcError("Token was not issued for this application.")
    except jwt.InvalidTokenError as exc:
        raise OidcError(f"Token rejected: {exc}")

    # `azp` names the client that obtained the token. A token minted for a
    # different client in the same realm can otherwise satisfy every check
    # above.
    #
    # More than one client is acceptable because a service account is a client:
    # it obtains its own token, so its `azp` is its own id, never the SPA's.
    # The set is still closed — `settings.accepted_client_ids` is empty only
    # when no client id is configured at all, which is the long-standing
    # "not checked" case rather than a new hole.
    accepted = settings.accepted_client_ids
    if accepted:
        azp = claims.get("azp")
        if azp is not None and azp not in accepted:
            raise OidcError("Token was issued to a different client.")

    return claims


def roles_of(claims: dict[str, Any]) -> frozenset[str]:
    """
    Realm roles, plus a client's own roles if the realm puts them there.

    Every accepted client is read, not just the SPA: a service account's roles
    can be mapped either way, and reading only one of the two places is how a
    correctly-granted credential still arrives with no capabilities.
    """
    found = set(claims.get("realm_access", {}).get("roles", []))
    resource = claims.get("resource_access", {})
    for client_id in settings.accepted_client_ids:
        found.update(resource.get(client_id, {}).get("roles", []))
    return frozenset(found)
