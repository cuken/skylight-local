"""
`GET /api/v1/auth/config` — how to sign in.

**Deliberately unauthenticated**, and deliberately the only such route on
`/api/v1`: the browser cannot authenticate until it knows where to go, so this
is the one thing it must be able to read first. Everything here is public by
nature — an issuer URL and a public client id, both of which appear in the
address bar during login.

It exists so the SPA is not built against a particular realm. The same bundle
works in development against the static provider and in production against
Keycloak, and switching is a redeploy of the server rather than a rebuild of
the front end.
"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel
from fastapi import APIRouter

from ..config import settings

router = APIRouter(prefix="/api/v1", tags=["auth"])


class AuthConfigOut(BaseModel):
    """
    Unauthenticated, so the optional halves are mutually exclusive by mode:
    `oidc` fills the issuer/client/role fields, `static` fills `hint`. Never
    says whether a secret is set — that would be a free oracle for "is this
    deployment open?".
    """
    mode: str
    issuer: Optional[str] = None
    client_id: Optional[str] = None
    parent_role: Optional[str] = None
    member_role: Optional[str] = None
    hint: Optional[str] = None



@router.get("/auth/config", response_model=AuthConfigOut,
            response_model_exclude_none=True)
async def auth_config() -> dict:
    mode = (settings.web_auth or "static").strip().lower()
    body: dict[str, object] = {"mode": mode}

    if mode == "oidc":
        body["issuer"] = settings.oidc_issuer
        body["client_id"] = settings.oidc_client_id
        # Named so the sign-in screen can tell someone which role they are
        # missing, rather than showing a bare 403.
        body["parent_role"] = settings.oidc_parent_role
        body["member_role"] = settings.oidc_member_role
    else:
        # Never leak whether a secret is set to an unauthenticated caller --
        # that is a free oracle for "is this deployment open?".
        body["hint"] = "Enter the household access token."

    return body
