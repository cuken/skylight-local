"""
Web-app authentication — who the browser is, and what it may do.

Deliberately **not** part of `auth.py`. That module answers "which `Frame` sent
this request" for a device holding a 36-char token; this one answers "which
household is this person acting on, and with what authority" for a browser.
Different credentials, different lifetimes, different blast radius. Collapsing
them would end up putting a device token in a browser or a browser session on a
wall panel, and the panel has no per-user identity to hold anything against.

The provider is pluggable, selected by `SKYLIGHT_WEB_AUTH`:

    static   one shared secret in `SKYLIGHT_WEB_TOKEN`. Tests, local development,
             and the break-glass path for when the identity provider is down.
             Full authority — there is a single credential, so there is nobody
             to tell apart.
    oidc     Keycloak. Not implemented here; see the OIDC issue.

**Unconfigured means closed.** `static` with no secret set rejects every request
rather than admitting everyone. The opposite default fails open, and an
open household API on a LAN is not a failure anyone notices in time.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Optional

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import settings
from .db import get_session
from .models import Household

# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------

#: `/hq` answers `{"detail": {"errors": [...]}}` because that is what FastAPI
#: does with `HTTPException(detail={"errors": [...]})` and the device has been
#: parsing it for months. The web API has no such constraint and no reason to
#: inherit a shape that is half framework accident.
_DEFAULT_CODES = {
    400: "bad_request",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "too_large",
    415: "unsupported_media_type",
    422: "unprocessable",
    500: "internal_error",
    502: "upstream_error",
    503: "unavailable",
}


class WebError(HTTPException):
    """
    An error on the `/api/v1` surface.

    A distinct class rather than a path check in a global handler: registering a
    handler for `HTTPException` itself would rewrite every `/hq` error response
    and break the device. Scoping by type makes that impossible by construction.
    """

    def __init__(self, status_code: int, message: str, *,
                 code: Optional[str] = None, field: Optional[str] = None,
                 headers: Optional[dict[str, str]] = None) -> None:
        super().__init__(status_code, detail=message, headers=headers)
        self.message = message
        self.code = code or _DEFAULT_CODES.get(status_code, "error")
        self.field = field

    def payload(self) -> dict:
        body: dict[str, object] = {"code": self.code, "message": self.message}
        if self.field is not None:
            body["field"] = self.field
        return {"error": body}


async def web_error_handler(_request: Request, exc: WebError) -> JSONResponse:
    return JSONResponse(exc.payload(), status_code=exc.status_code,
                        headers=exc.headers)


# ---------------------------------------------------------------------------
# capabilities
# ---------------------------------------------------------------------------

#: The vocabulary the whole web API authorises against. Defined here, in the
#: foundation, so that every later router checks against the same names rather
#: than inventing one per feature. The role -> capability mapping belongs to the
#: OIDC provider; these are what it maps *onto*.
CAP_READ = "read"
CAP_WRITE = "write"                       # calendar, tasks, lists, meals
CAP_REDEEM = "redeem"                     # spend stars already earned
CAP_MANAGE_REWARDS = "manage_rewards"     # author or delete a reward
CAP_ADJUST_POINTS = "adjust_points"       # mint or destroy stars outright
CAP_MANAGE_HOUSEHOLD = "manage_household"  # frames, activation codes, and
                                           # profiles nobody has claimed

#: Override the ownership rule — manage a profile that belongs to somebody else.
#:
#: Deliberately **not** granted to the parent role. Ownership is not seniority:
#: a profile linked to an account carries that person's things, and soon their
#: connected Google/iCloud credentials. Being a parent does not make someone
#: else's calendar account yours to administer.
#:
#: Held only by the `static` break-glass credential, whose holder already has
#: the whole household by definition and needs to be able to repair a link that
#: has locked everyone out.
CAP_MANAGE_ANY_PROFILE = "manage_any_profile"

ALL_CAPABILITIES = frozenset({
    CAP_READ, CAP_WRITE, CAP_REDEEM,
    CAP_MANAGE_REWARDS, CAP_ADJUST_POINTS, CAP_MANAGE_HOUSEHOLD,
    CAP_MANAGE_ANY_PROFILE,
})

#: What the parent role gets: everything except the ownership override.
PARENT_CAPABILITIES = ALL_CAPABILITIES - {CAP_MANAGE_ANY_PROFILE}

#: What a non-parent gets. Mirrors the boundary the two device flags already
#: encode (`device_can_edit_rewards`, `device_can_adjust_points`): redeeming is
#: fine, authoring rewards and correcting balances are not.
MEMBER_CAPABILITIES = frozenset({CAP_READ, CAP_WRITE, CAP_REDEEM})


@dataclass(frozen=True)
class WebPrincipal:
    """Who is acting, on which household, with what authority."""
    household_id: int
    subject: str
    roles: frozenset[str] = frozenset()
    capabilities: frozenset[str] = ALL_CAPABILITIES
    #: The profile this account *is*, when one is linked. `None` is ordinary:
    #: the break-glass credential is nobody, and an account can exist before
    #: anyone links it to a family member.
    profile_id: Optional[int] = None

    def may(self, capability: str) -> bool:
        return capability in self.capabilities

    def owns(self, profile_id: Optional[int]) -> bool:
        return profile_id is not None and profile_id == self.profile_id


# ---------------------------------------------------------------------------
# household resolution
# ---------------------------------------------------------------------------

async def resolve_household(session: AsyncSession,
                            claim: Optional[int] = None) -> int:
    """
    Which household this principal acts on.

    One household is the only deployment that exists today, so an absent claim
    resolves to it. With more than one, **refuse** rather than pick: guessing
    would hand somebody another family's calendar, and there is no recovery from
    having done that quietly.
    """
    if claim is not None:
        exists = await session.get(Household, claim)
        if exists is None:
            raise WebError(403, "Not a household you may act on.",
                           code="unknown_household")
        return exists.id

    ids = (await session.execute(
        select(Household.id).order_by(Household.id)
    )).scalars().all()
    if not ids:
        raise WebError(503, "No household exists yet; create one first.",
                       code="no_household")
    if len(ids) > 1:
        raise WebError(403, "Several households exist and the credential names "
                            "none of them.", code="ambiguous_household")
    return ids[0]


# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------

#: Declared as a real security scheme rather than a bare `Header` so that the
#: OpenAPI document says the web API needs a bearer token. That is what puts the
#: **Authorize** button in `/docs`, and what lets the generated TypeScript
#: client know an endpoint is authenticated instead of discovering it at 401.
#: `auto_error=False` because we raise our own envelope, not FastAPI's.
bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="webBearer",
    description="Static token (SKYLIGHT_WEB_TOKEN), or a Keycloak access token.",
)


async def _linked_profile_id(session: AsyncSession, household_id: int,
                             subject: str) -> Optional[int]:
    """
    Which profile this account *is*, if any.

    Imported lazily: `services.profiles` reaches back into this module for the
    capability names, so a module-scope import would be circular.
    """
    from .services import profiles as svc

    row = await svc.profile_for_username(session, household_id, subject)
    return row.id if row else None


def _unauthenticated(message: str) -> WebError:
    return WebError(401, message, code="unauthenticated",
                    headers={"WWW-Authenticate": 'Bearer realm="skylight-local"'})


async def _static_principal(token: Optional[str],
                            session: AsyncSession) -> WebPrincipal:
    configured = (settings.web_static_token or "").strip()
    if not configured:
        # Closed, not open. Says which knob, because the alternative is someone
        # concluding the API is broken and reaching for a worse workaround.
        raise _unauthenticated(
            "Web API is not configured: set SKYLIGHT_WEB_TOKEN "
            "(or SKYLIGHT_WEB_AUTH=oidc).")
    if token is None:
        raise _unauthenticated("Authentication required.")
    if not secrets.compare_digest(token, configured):
        raise _unauthenticated("Invalid credentials.")
    household_id = await resolve_household(session)
    return WebPrincipal(
        household_id=household_id,
        subject="static",
        roles=frozenset({"static"}),
        capabilities=ALL_CAPABILITIES,        # includes the ownership override
        profile_id=await _linked_profile_id(session, household_id, "static"),
    )


async def _oidc_principal(token: Optional[str],
                          session: AsyncSession) -> WebPrincipal:
    """
    A Keycloak access token, verified locally. See `oidc.py`.

    Roles decide capabilities. Someone who authenticates successfully but holds
    **neither** role gets 403 rather than a read-only session: a household
    server is not a public site, and "signed in but entitled to nothing" is
    almost always a misconfigured realm rather than an intended state — better
    to say so than to show an empty app.
    """
    from . import oidc

    if not settings.oidc_issuer:
        raise WebError(500, "SKYLIGHT_WEB_AUTH=oidc but SKYLIGHT_OIDC_ISSUER "
                            "is not set.", code="misconfigured")
    if token is None:
        raise _unauthenticated("Authentication required.")

    try:
        claims = await oidc.verify(token)
    except oidc.OidcError as exc:
        raise _unauthenticated(str(exc))

    roles = oidc.roles_of(claims)
    if settings.oidc_parent_role in roles:
        capabilities = PARENT_CAPABILITIES
    elif settings.oidc_member_role in roles:
        capabilities = MEMBER_CAPABILITIES
    else:
        raise WebError(
            403,
            f"Signed in as {claims.get('preferred_username') or claims.get('sub')}, "
            f"but without the {settings.oidc_parent_role} or "
            f"{settings.oidc_member_role} role.",
            code="no_role")

    # A household claim if the realm sets one; otherwise the single household.
    claimed = claims.get("skylight_household")
    household_id = await resolve_household(
        session, int(claimed) if claimed not in (None, "") else None)

    subject = str(claims.get("preferred_username") or claims.get("sub"))
    return WebPrincipal(
        household_id=household_id,
        subject=subject,
        roles=roles,
        capabilities=capabilities,
        profile_id=await _linked_profile_id(session, household_id, subject),
    )


#: Provider name -> implementation. New providers register here and nothing
#: else changes; `current_household` is the only thing routers depend on.
PROVIDERS = {
    "static": _static_principal,
    "oidc": _oidc_principal,
}


async def current_household(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    session: AsyncSession = Depends(get_session),
) -> WebPrincipal:
    """Resolve the browser's principal, or raise. The web API's `current_frame`."""
    name = (settings.web_auth or "static").strip().lower()
    provider = PROVIDERS.get(name)
    if provider is None:
        raise WebError(500, f"Unknown SKYLIGHT_WEB_AUTH={name!r}; "
                            f"expected one of: {', '.join(sorted(PROVIDERS))}.",
                       code="misconfigured")
    # A non-bearer scheme (a frame's Basic credentials, say) yields None here,
    # which the providers treat as "no credential" -- so a device token buys
    # nothing on this surface.
    token = credentials.credentials if credentials else None
    return await provider(token, session)


def requires(*capabilities: str):
    """
    Dependency factory for capability-gated routes.

        @router.post("/rewards", dependencies=[Depends(requires(CAP_MANAGE_REWARDS))])

    Kept as a factory rather than an in-handler check so the requirement is
    visible in the route declaration, and so a handler cannot forget it.
    """
    async def dependency(
        principal: WebPrincipal = Depends(current_household),
    ) -> WebPrincipal:
        missing = [c for c in capabilities if not principal.may(c)]
        if missing:
            raise WebError(403, f"Requires {', '.join(sorted(missing))}.",
                           code="forbidden")
        return principal

    return dependency
