"""
`/api/v1/llm_accounts` — linking a model provider that costs money (#127).

Two routes, and the interesting one is `POST`. It **validates the key before
storing it**, by listing models with it: a typo then fails while somebody is
still looking at the box they typed it into, rather than a week later as an
empty Magic Import queue with a `needs_link` account behind it and nothing
connecting the two.

**Not OAuth.** All three hosted providers (#128/#129/#130) are API-key
providers, so the `connect`/`callback` dance in `webapi/calendar_accounts.py` is
the wrong template — there is no browser redirect to carry, no state to bind and
no PKCE verifier. What is worth copying from there is the rest: ownership as a
404 rather than a 403, `configured()` driving what the UI offers, and the rule
that no credential is ever rendered back in any form.

**Parent-only.** Same reasoning as binding a task to a model in `webapi/llm.py`,
only more so: this one is a standing grant to spend the household's money, and
the key it stores outlives whoever pasted it.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..jsonapi import iso
from ..models import LLMAccount
from ..services import llm as llm_service
from ..webauth import (CAP_MANAGE_HOUSEHOLD, WebError, WebPrincipal, requires)

router = APIRouter(prefix="/api/v1", tags=["models"])


class LinkRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=32)
    #: Optional only because the local provider genuinely has none — its whole
    #: credential is a URL. `link_account` rejects an empty key for any provider
    #: whose `requires_credential` is true, which is all the hosted ones.
    api_key: Optional[str] = Field(default=None, max_length=400)
    #: Overrides the provider's default endpoint. Needed by the local provider
    #: and by anyone pointing a compatible connector at their own gateway.
    base_url: Optional[str] = Field(default=None, max_length=255)


class LLMAccountOut(BaseModel):
    """
    What the UI is allowed to know about a linked account.

    No key field appears here — not raw, not redacted, not the last four
    characters. A credential that is never rendered cannot leak through a
    screenshot, a log line or a browser extension, and a redacted one is still
    a rendered one.
    """
    id: int
    provider: str
    status: str
    last_error: Optional[str] = None
    base_url: Optional[str] = None
    linked_at: Optional[str] = None


class UnlinkedOut(BaseModel):
    deleted: bool
    #: Tasks that were pointing at this provider and are now unbound. Returned
    #: so the UI can say which features just went back to their non-model path,
    #: rather than leaving somebody to discover it.
    unbound_tasks: list[str] = Field(default_factory=list)


def _account_json(account: LLMAccount) -> dict:
    return {
        "id": account.id,
        "provider": account.provider,
        "status": account.status,
        "last_error": account.last_error,
        "base_url": account.base_url,
        "linked_at": iso(account.created_at),
    }


async def _owned(account_id: int, principal: WebPrincipal,
                 session: AsyncSession) -> LLMAccount:
    """
    The account, if it belongs to this household.

    Another household's is a 404 and never a 403 — the same rule as everywhere
    else here, and for the same reason: a 403 confirms the id exists.
    """
    account = await session.get(LLMAccount, account_id)
    if account is None or account.household_id != principal.household_id:
        raise WebError(404, f"No such model account: {account_id}.")
    return account


@router.post("/llm_accounts", status_code=201, response_model=LLMAccountOut)
async def link(
    body: LinkRequest,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Store a key for a provider, after checking the provider accepts it.

    422 covers every way this can be refused — an unknown or unbuilt provider, a
    missing key, a key the provider rejected, a provider we could not reach, and
    `SKYLIGHT_SECRET_KEY` being unset. They are one status because they are one
    outcome (nothing was stored); the message is what distinguishes them, and
    each one names its own fix.
    """
    try:
        account = await llm_service.link_account(
            session, household_id=principal.household_id,
            provider=body.provider, api_key=body.api_key,
            base_url=body.base_url)
    except llm_service.LLMConfigError as exc:
        raise WebError(422, str(exc), code="cannot_link")
    await session.commit()
    return _account_json(account)


@router.delete("/llm_accounts/{account_id}", response_model=UnlinkedOut)
async def unlink(
    account_id: int,
    principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    account = await _owned(account_id, principal, session)
    unbound = await llm_service.unlink_account(session, account=account)
    await session.commit()
    return {"deleted": True, "unbound_tasks": unbound}
