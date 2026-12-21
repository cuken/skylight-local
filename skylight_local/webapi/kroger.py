"""
Harris Teeter on the web API (#137).

A thin adapter over `services/kroger.py`. Connecting is an OAuth handshake, so
the callback is the one unauthenticated route here — the browser arrives back
from Kroger carrying nothing of ours but the single-use `state`, exactly as the
calendar callback does.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..db import get_session
from ..models import Household, ListItem, ListModel
from ..services import kroger as svc
from ..services import lists as lists_svc
from ..webauth import (CAP_MANAGE_HOUSEHOLD, CAP_WRITE, WebError, WebPrincipal,
                       current_household, requires)

router = APIRouter(prefix="/api/v1", tags=["grocery"])

#: Where the browser lands after connecting. The lists screen rather than
#: settings, because that is where the button that started this lives — and the
#: next step (choosing a store) is in the same dialog.
DEFAULT_RETURN = "/app/lists"


def _fail(exc: Exception) -> WebError:
    """Domain error → this surface's envelope, with the status that fits."""
    if isinstance(exc, svc.NotConnected):
        return WebError(409, str(exc), code="not_connected")
    if isinstance(exc, svc.NoStoreChosen):
        return WebError(409, str(exc), code="no_store")
    if isinstance(exc, svc.NeedsReauth):
        return WebError(409, str(exc), code="needs_reauth")
    return WebError(502, str(exc))


# ---- response models --------------------------------------------------------

class StoreOut(BaseModel):
    location_id: str
    name: Optional[str]
    address: Optional[str]


class StatusOut(BaseModel):
    """Everything the button needs to decide what to render."""
    #: False when the server has no Kroger credentials at all, in which case the
    #: UI says so rather than offering a connect that cannot work.
    configured: bool
    connected: bool
    #: `active` | `needs_reauth` | null when not connected.
    status: Optional[str]
    store_id: Optional[str]
    store_name: Optional[str]


class AuthorizeOut(BaseModel):
    authorize_url: str


class SentItemOut(BaseModel):
    item_id: int
    label: str
    #: matched | no_match | error | skipped. A partial result is the normal
    #: case, so each item carries its own outcome (#122's lesson).
    status: str
    upc: Optional[str] = None
    title: Optional[str] = None
    size: Optional[str] = None
    price: Optional[str] = None
    detail: Optional[str] = None
    #: How many were added. Read off the label — "milk x2" is two cartons.
    quantity: int = 1
    #: Which search term actually found it, when that is not the whole label.
    #: A match arrived at by dropping "(at least 1 ripe)" should be explicable
    #: rather than mysterious.
    #:
    #: Declared because a response model **drops** what it does not declare —
    #: silently, exactly as `SittingOut` once dropped `note` (#87). Both of
    #: these were added to the payload and vanished until they were declared
    #: here, which is how this file learned the lesson twice.
    matched_on: Optional[str] = None
    #: `catalogue` when the search ranking picked it, `model` when the bound
    #: shopping-match model overrode that (#131). Surfaced rather than hidden:
    #: a household that can see *why* a jar was chosen can correct it, and one
    #: that cannot just finds the wrong thing in the cart.
    chosen_by: str = "catalogue"
    #: The model's confidence, when it chose. Absent for catalogue picks.
    confidence: Optional[float] = None
    #: Its one-line reason, when it chose.
    why: Optional[str] = None
    #: Set when the match does not have the size or percentage the label asked
    #: for — "1% Milk 1gal" against a store with no 1% gallon. Shown rather
    #: than hidden: the review step is where a household says no (#161).
    caution: Optional[str] = None


class MatchedOut(BaseModel):
    """What the list means at this store. Nothing has been bought or sent."""
    store: str
    items: list[SentItemOut]


class Pick(BaseModel):
    upc: str = Field(min_length=1, max_length=32)
    quantity: int = Field(default=1, ge=1, le=24)


class BasketIn(BaseModel):
    #: Exactly what to add — the matches the household kept. Sent explicitly
    #: rather than re-derived, so what lands in the cart is what was on screen.
    picks: list[Pick]


class SentOut(BaseModel):
    added: int
    cart_url: str


class StoreChoice(BaseModel):
    location_id: str = Field(min_length=1, max_length=24)
    name: Optional[str] = Field(default=None, max_length=160)


class DisconnectedOut(BaseModel):
    disconnected: bool


# ---- connecting -------------------------------------------------------------

@router.get("/kroger/status", response_model=StatusOut)
async def status(principal: WebPrincipal = Depends(current_household),
                 session: AsyncSession = Depends(get_session)) -> dict:
    household = await session.get(Household, principal.household_id)
    account = await svc.account_for(session, principal.household_id,
                                    required=False)
    return {
        "configured": svc.configured(),
        "connected": account is not None,
        "status": account.status if account else None,
        "store_id": household.kroger_location_id if household else None,
        "store_name": household.kroger_location_name if household else None,
    }


@router.post("/kroger/connect", response_model=AuthorizeOut)
async def connect(return_to: Optional[str] = None,
                  principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
                  session: AsyncSession = Depends(get_session)) -> dict:
    try:
        url = await svc.begin_connect(session, principal.household_id,
                                      principal.subject, return_to)
    except svc.KrogerError as exc:
        raise _fail(exc)
    await session.commit()
    return {"authorize_url": url}


@router.get("/kroger/callback", include_in_schema=False)
async def callback(state: str = "", code: str = "", error: str = "",
                   session: AsyncSession = Depends(get_session)):
    """
    Where Kroger sends the browser back.

    Unauthenticated by necessity: the browser returns from a third party. The
    `state` row is the credential, it is single-use, and it carries the
    household — so a leaked callback cannot attach a cart to somebody else.
    """
    # `/app/...`, not `/...`: the SPA is served under `/app` (vite `base`), and
    # anything else falls through to the `/hq` passthrough, which answers
    # `{"errors": ["Not implemented locally: /settings"]}`. The account is
    # connected by this point, so the only casualty is the landing page — which
    # makes it look like the whole sign-in failed. Same shape as
    # `calendar_accounts.DEFAULT_RETURN`.
    landing = f"{settings.public_base}{DEFAULT_RETURN}"
    if error:
        return RedirectResponse(f"{landing}?kroger=denied", status_code=303)
    try:
        await svc.complete_connect(session, state=state, code=code)
    except svc.KrogerError as exc:
        await session.commit()          # the state row is spent either way
        log_safe = str(exc)[:120].replace("\n", " ")
        return RedirectResponse(f"{landing}?kroger=failed&reason={log_safe}",
                                status_code=303)
    await session.commit()
    return RedirectResponse(f"{landing}?kroger=connected", status_code=303)


@router.delete("/kroger", response_model=DisconnectedOut)
async def disconnect(principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
                     session: AsyncSession = Depends(get_session)) -> dict:
    account = await svc.account_for(session, principal.household_id,
                                    required=False)
    if account is not None:
        await session.delete(account)
        await session.commit()
    return {"disconnected": account is not None}


# ---- choosing the store -----------------------------------------------------

@router.get("/kroger/stores", response_model=list[StoreOut])
async def stores(zip_code: str,
                 principal: WebPrincipal = Depends(current_household),
                 session: AsyncSession = Depends(get_session)) -> list[dict]:
    """
    Harris Teeter stores near a ZIP.

    Runs on our own credentials, not the household's — a catalogue lookup needs
    nobody's consent, so the picker works before anything is connected.
    """
    try:
        return await svc.find_stores(zip_code)
    except svc.KrogerError as exc:
        raise _fail(exc)


@router.put("/kroger/store", response_model=StatusOut)
async def choose_store(body: StoreChoice,
                       principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
                       session: AsyncSession = Depends(get_session)) -> dict:
    """
    Remember which Harris Teeter this household shops at.

    A store id, not an address: price, size and availability are per-location on
    Kroger's API, so the store is the setting rather than something derived from
    one.
    """
    household = await session.get(Household, principal.household_id)
    if household is None:
        raise WebError(404, "No such household.")
    household.kroger_location_id = body.location_id
    household.kroger_location_name = body.name
    await session.commit()
    return await status(principal, session)


# ---- the hand-off -----------------------------------------------------------

@router.post("/lists/{list_id}/harristeeter", response_model=MatchedOut)
async def match_for_harris_teeter(
    list_id: int,
    modality: str = "PICKUP",
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Work out what a list means at the household's store. **Nothing is sent.**

    Only the unchecked items: a ticked item is one you already have, and
    sending it is how a cart quietly grows a second of everything.

    This used to write the cart itself. It does not any more, because a Kroger
    cart is real and Skylight will not reach into somebody's shopping to undo a
    bad guess — so the household sees the matches, drops what is wrong, and
    `POST .../harristeeter/cart` sends what is left. Same shape as Amazon, where
    the first call resolves the list and the second builds the cart (#122/#134).
    """
    if modality not in ("PICKUP", "DELIVERY"):
        raise WebError(422, "`modality` must be PICKUP or DELIVERY.",
                       field="modality")
    try:
        await lists_svc.owned_list(session, principal.household_id, list_id)
    except lists_svc.ListNotFound as exc:
        raise WebError(404, str(exc))

    items = [row for row in (await session.execute(
        select(ListItem).where(ListItem.list_id == list_id)
        .order_by(ListItem.position, ListItem.id)
    )).scalars().all() if row.status != "completed"]
    if not items:
        raise WebError(422, "Everything on this list is already checked off.")

    try:
        result = await svc.match_list(session, principal.household_id, items)
    except svc.KrogerError as exc:
        await session.commit()      # a `needs_reauth` flag must survive the error
        raise _fail(exc)
    await session.commit()
    return result


@router.post("/lists/{list_id}/harristeeter/cart", response_model=SentOut)
async def send_to_harris_teeter(
    list_id: int,
    body: BasketIn,
    modality: str = "PICKUP",
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Add the kept matches to the household's cart. The one call that spends.

    The list id is checked but not read: what goes in the cart is what the
    household approved, sent back verbatim. Re-matching here would mean the
    cart could differ from what was on screen, which is the one thing a review
    step exists to prevent.
    """
    if modality not in ("PICKUP", "DELIVERY"):
        raise WebError(422, "`modality` must be PICKUP or DELIVERY.",
                       field="modality")
    try:
        await lists_svc.owned_list(session, principal.household_id, list_id)
    except lists_svc.ListNotFound as exc:
        raise WebError(404, str(exc))

    if not body.picks:
        raise WebError(422, "Nothing was kept, so there is nothing to add.",
                       code="empty_basket")

    try:
        result = await svc.add_basket(
            session, principal.household_id,
            [pick.model_dump() for pick in body.picks], modality)
    except svc.KrogerError as exc:
        await session.commit()
        raise _fail(exc)
    await session.commit()
    return result
