"""
`/oauth/authorize` — the phone app's browser sign-in (#254).

The frame's device grant is `oauth_device.py` and stays exactly as it is. This
adds the *other* OAuth flow the same server has to speak, because the phone app
uses the browser authorization-code grant with PKCE:

    GET  /oauth/authorize   client_id=skylight-mobile
                            redirect_uri=skylight-family://welcome
                            scope=everything
                            code_challenge_method=S256&code_challenge=…
         → 302 to whoever authenticates people here
    …person signs in…
    GET  /oauth/callback    (Keycloak's leg back to us)
         → 302 skylight-family://welcome?code=…
    POST /oauth/token       grant_type=authorization_code&code_verifier=…
         → {access_token, refresh_token, expires_in: 86400, …}

**The redirect target is a custom scheme**, not https, and this endpoint has to
be willing to send a browser there — that is how the app gets its code back.
`services.mobile_auth.check_redirect_uri` is what keeps that from being an open
redirect: an exact match against a configured allowlist, nothing looser.

## Two ways to authenticate, chosen by `SKYLIGHT_WEB_AUTH`

`oidc`   — broker to Keycloak. The person signs in to the realm they already
           use for the web app, and we exchange the code, verify the token and
           check the same roles. No second account, no password stored here.

`static` — the development and break-glass path: a small server-rendered form
           at `/auth/session/new` that accepts `SKYLIGHT_WEB_TOKEN` as the
           password. It exists so the whole PKCE flow can be driven end to end
           without a realm, which is what makes it testable.

The captured flow shows `GET /auth/session/new` and `POST /auth/session`
between authorize and the redirect, and those are the names used here — but the
app never reads those pages. It opens the authorize URL in a browser and waits
for the custom-scheme redirect, so what happens in between is ours to choose.
"""
from __future__ import annotations

import html
import logging
import secrets
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import get_session
from ..reqbody import parse_body
from ..services import mobile_auth as svc

router = APIRouter()

log = logging.getLogger("skylight_local.mobile_oauth")


def _oauth_error(exc: svc.MobileAuthError) -> JSONResponse:
    """
    An OAuth error at the top level, never nested under `detail`.

    Same lesson as `oauth_device._oauth_error`: a client reads `error` off the
    root of the body, and FastAPI's `HTTPException` rendering puts it one level
    down where nothing finds it.
    """
    return JSONResponse(status_code=exc.status,
                        content={"error": exc.code,
                                 "error_description": exc.message})


def _redirect_with(redirect_uri: str, params: dict[str, Optional[str]]):
    """302 to `redirect_uri`, carrying `params`. Custom schemes included."""
    clean = {k: v for k, v in params.items() if v is not None}
    joiner = "&" if "?" in redirect_uri else "?"
    url = f"{redirect_uri}{joiner}{urlencode(clean)}" if clean else redirect_uri
    # 302 rather than 307: the browser must issue a GET at the target, and the
    # target here is an app scheme rather than an HTTP resource anyway.
    return RedirectResponse(url, status_code=302)


def _static_login_enabled() -> bool:
    """
    Whether the built-in login form may serve.

    Gated on the `static` provider *and* a configured token. Under `oidc` this
    must not exist at all: it would be a password form on the public origin
    accepting the break-glass credential, which is precisely the thing that
    credential is supposed to be reachable only when someone deliberately
    switches the deployment back to it.
    """
    return (settings.web_auth or "static").strip().lower() == "static" \
        and bool((settings.web_static_token or "").strip())


# ---------------------------------------------------------------------------
# authorize
# ---------------------------------------------------------------------------

@router.get("/oauth/authorize", include_in_schema=False)
async def authorize(request: Request,
                    session: AsyncSession = Depends(get_session)):
    """
    Start a browser sign-in.

    Errors split in two, as RFC 6749 §4.1.2.1 requires and for a real reason:
    a bad `client_id` or `redirect_uri` is answered **here**, because redirecting
    to an unverified URI to report the problem is how a code ends up delivered
    somewhere it should not be. Everything else is reported by redirecting back
    to the (now verified) URI with `error=`, which is where the app looks.
    """
    q = request.query_params
    try:
        client_id = svc.check_client(q.get("client_id"))
        redirect_uri = svc.check_redirect_uri(q.get("redirect_uri"))
    except svc.MobileAuthError as exc:
        log.warning("mobile: refusing authorize — %s", exc.message)
        return _oauth_error(exc)

    app_state = q.get("state")
    response_type = (q.get("response_type") or "code").lower()
    if response_type != "code":
        return _redirect_with(redirect_uri, {
            "error": "unsupported_response_type",
            "error_description": "Only the authorization code flow is served.",
            "state": app_state})

    try:
        row = await svc.begin(
            session,
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=q.get("scope") or "everything",
            code_challenge=q.get("code_challenge") or "",
            code_challenge_method=q.get("code_challenge_method") or "S256",
            app_state=app_state,
        )
    except svc.MobileAuthError as exc:
        return _redirect_with(redirect_uri, {
            "error": exc.code, "error_description": exc.message,
            "state": app_state})

    if _static_login_enabled():
        return RedirectResponse(f"/auth/session/new?state={row.state}",
                                status_code=302)

    try:
        return RedirectResponse(await svc.idp_authorize_url(row), status_code=302)
    except svc.MobileAuthError as exc:
        log.error("mobile: cannot start the identity-provider leg — %s", exc.message)
        return _redirect_with(redirect_uri, {
            "error": exc.code, "error_description": exc.message,
            "state": app_state})


@router.get("/oauth/callback", include_in_schema=False)
async def callback(request: Request,
                   session: AsyncSession = Depends(get_session)):
    """
    Keycloak's leg back to us.

    Distinct from `/api/v1/calendar-accounts`' provider callbacks, which are
    about linking somebody's Google account; this one is about *being* somebody.
    """
    q = request.query_params
    state = q.get("state")
    if not state:
        return _oauth_error(svc.MobileAuthError(
            "invalid_request", "No state on the callback."))

    try:
        row = await svc.by_state(session, state)
    except svc.MobileAuthError as exc:
        return _oauth_error(exc)

    # The realm refused, or the person cancelled. Report it to the app rather
    # than showing a browser page it will never look at.
    if q.get("error"):
        return _redirect_with(row.redirect_uri, {
            "error": q.get("error"),
            "error_description": q.get("error_description"),
            "state": row.app_state})

    code = q.get("code")
    if not code:
        return _redirect_with(row.redirect_uri, {
            "error": "invalid_request",
            "error_description": "The identity provider returned no code.",
            "state": row.app_state})

    try:
        identity = await svc.idp_exchange(row, code)
        svc.check_roles(identity)
        household_id = await svc.only_household(session)
    except svc.MobileAuthError as exc:
        log.warning("mobile: sign-in refused — %s", exc.message)
        return _redirect_with(row.redirect_uri, {
            "error": exc.code, "error_description": exc.message,
            "state": row.app_state})

    user = await svc.upsert_user(session, subject=identity.subject,
                                 email=identity.email, household_id=household_id)
    issued = await svc.grant(session, row, user)
    log.info("mobile: %s signed in on household %s", user.subject, household_id)
    return _redirect_with(row.redirect_uri,
                          {"code": issued, "state": row.app_state})


# ---------------------------------------------------------------------------
# the built-in login form (`static` only)
# ---------------------------------------------------------------------------

_LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in — skylight-local</title>
<style>
  body {{ font: 16px/1.5 system-ui, sans-serif; margin: 0; display: grid;
         place-items: center; min-height: 100vh; background: #f6f7f9; }}
  form {{ background: #fff; padding: 2rem; border-radius: 12px; width: 20rem;
          box-shadow: 0 1px 3px rgba(0,0,0,.12); }}
  h1 {{ font-size: 1.1rem; margin: 0 0 1rem; }}
  label {{ display: block; margin: .75rem 0 .25rem; font-size: .85rem;
           color: #555; }}
  input {{ width: 100%; box-sizing: border-box; padding: .6rem;
           font-size: 16px; border: 1px solid #ccd; border-radius: 6px; }}
  button {{ margin-top: 1.25rem; width: 100%; padding: .7rem; font-size: 1rem;
            border: 0; border-radius: 6px; background: #2f6fd0; color: #fff; }}
  p.note {{ color: #777; font-size: .8rem; margin-top: 1rem; }}
  p.error {{ color: #b3261e; font-size: .85rem; margin: 0 0 .5rem; }}
</style></head><body>
<form method="post" action="/auth/session">
  <h1>Sign in to skylight-local</h1>
  {error}
  <input type="hidden" name="authenticity_token" value="{state}">
  <label for="email">Email</label>
  <input id="email" name="email" type="email" autocomplete="username">
  <label for="password">Password</label>
  <input id="password" name="password" type="password"
         autocomplete="current-password" required autofocus>
  <button type="submit">Sign in</button>
  <p class="note">Development sign-in. The password is
     <code>SKYLIGHT_WEB_TOKEN</code>.</p>
</form></body></html>
"""


def _login_page(state: str, error: Optional[str] = None) -> HTMLResponse:
    return HTMLResponse(_LOGIN_PAGE.format(
        state=html.escape(state, quote=True),
        error=f'<p class="error">{html.escape(error)}</p>' if error else ""))


@router.get("/auth/session/new", include_in_schema=False)
async def new_session(request: Request,
                      session: AsyncSession = Depends(get_session)):
    """The login form. Served only on the `static` provider."""
    if not _static_login_enabled():
        return _oauth_error(svc.MobileAuthError(
            "server_error",
            "No local login form: this deployment authenticates through its "
            "identity provider.", status=404))

    state = request.query_params.get("state") or ""
    try:
        await svc.by_state(session, state)
    except svc.MobileAuthError as exc:
        return _oauth_error(exc)
    return _login_page(state)


@router.post("/auth/session", include_in_schema=False)
async def create_session(request: Request,
                         session: AsyncSession = Depends(get_session)):
    """
    Check the password and hand the app its code.

    **No session cookie.** The captured service sets one and 302s back to
    `/oauth/authorize`; we complete the authorization here instead, because the
    only reason for the round trip is to serve a *second* authorize request from
    a session — and the sign-in we are completing is already identified by the
    `state` carried on the form. One less thing holding a credential.

    The password is compared with `secrets.compare_digest` inside
    `webauth`-shaped semantics: an unconfigured token means closed, not open.
    """
    if not _static_login_enabled():
        return _oauth_error(svc.MobileAuthError(
            "server_error",
            "No local login form: this deployment authenticates through its "
            "identity provider.", status=404))

    body = await parse_body(request, coerce_values=False)
    state = str(body.get("authenticity_token") or "")
    try:
        row = await svc.by_state(session, state)
    except svc.MobileAuthError as exc:
        return _oauth_error(exc)

    supplied = str(body.get("password") or "")
    if not secrets.compare_digest(supplied,
                                  (settings.web_static_token or "").strip()):
        # Re-render rather than redirect: there is nowhere to redirect to that
        # is not either the app (which would receive a code) or a page with the
        # password still in the URL.
        return _login_page(state, "That password was not accepted.")

    # The email is what a person types, so it is what the identity is keyed on
    # when supplied — that lets the `static` path exercise profile linking
    # (`Category.web_username`) exactly as the realm path does. With no email it
    # falls back to `static`, the same subject `webauth` uses for this provider.
    email = (str(body.get("email") or "").strip() or None)
    try:
        household_id = await svc.only_household(session)
    except svc.MobileAuthError as exc:
        return _oauth_error(exc)

    user = await svc.upsert_user(session, subject=email or "static",
                                 email=email, household_id=household_id)
    issued = await svc.grant(session, row, user)
    return _redirect_with(row.redirect_uri,
                          {"code": issued, "state": row.app_state})


# ---------------------------------------------------------------------------
# revoke
# ---------------------------------------------------------------------------

@router.post("/oauth/revoke", include_in_schema=False)
async def revoke(request: Request,
                 session: AsyncSession = Depends(get_session)):
    """
    RFC 7009. Answers 200 whether or not the token existed, which the spec
    requires — telling a caller that a token *was* real is an oracle.
    """
    body = await parse_body(request, coerce_values=False)
    token = str(body.get("token") or "")
    if token:
        await svc.revoke(session, token)
    return JSONResponse({}, status_code=200)


# ---------------------------------------------------------------------------
# grants, called from `oauth_device.oauth_token`
# ---------------------------------------------------------------------------

async def token_grant(body: dict, session: AsyncSession) -> JSONResponse:
    """
    The `authorization_code` and `refresh_token` grants.

    Lives here rather than in `oauth_device.py` so that module stays about the
    frame; `oauth_device.oauth_token` dispatches to it on `grant_type`, because
    both flows genuinely share one token endpoint and the client picks which by
    what it sends.
    """
    grant_type = str(body.get("grant_type") or "")
    client_id = body.get("client_id")

    try:
        if grant_type == "authorization_code":
            row = await svc.redeem(
                session,
                code=str(body.get("code") or ""),
                client_id=svc.check_client(client_id),
                redirect_uri=body.get("redirect_uri"),
                code_verifier=body.get("code_verifier"),
            )
        elif grant_type == "refresh_token":
            row = await svc.refresh(
                session,
                refresh_token=str(body.get("refresh_token") or ""),
                client_id=str(client_id) if client_id else None,
            )
        else:                                    # unreachable; the caller checks
            raise svc.MobileAuthError("unsupported_grant_type",
                                      f"Unsupported grant_type {grant_type!r}.")
    except svc.MobileAuthError as exc:
        log.warning("mobile: token refused (%s) — %s", grant_type, exc.message)
        return _oauth_error(exc)

    svc.record_device(row, body)
    await session.commit()
    return JSONResponse(svc.token_response(row))


def is_mobile_grant(body: dict) -> bool:
    """Whether `POST /oauth/token` should be answered by this module."""
    return str(body.get("grant_type") or "") in (
        "authorization_code", "refresh_token")


__all__ = ["router", "token_grant", "is_mobile_grant"]
