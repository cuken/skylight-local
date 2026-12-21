"""
Lists and list items on the web API.

A thin adapter over `services/lists.py`. Note the shape difference that
motivated a separate surface: `/hq` scopes lists by **frame name**
(`/hq/frames/{name}/lists`) because that is what the device asks for. A browser
has no frame, so these are household-scoped — the service takes a
`household_id` and each surface supplies its own.

This file used to carry its own copy of the position rules, and the two had
drifted: `/hq` keeps `position` contiguous *within a section* and renumbers what
it touches, while this one appended `max(position) + 1` across the whole list
and never renumbered. An item added here therefore took a position the panel had
already issued inside a section, and the next `/hq` mutation renumbered the
collision away underneath the browser (#51).
"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from .. import refresh
from ..config import settings
from ..db import get_session
from ..models import ListItem, ListModel
from ..services import amazon
from ..services import lists as svc
from ..webauth import (CAP_WRITE, WebError, WebPrincipal, current_household,
                       requires)

router = APIRouter(prefix="/api/v1", tags=["lists"])


def _fail(exc: Exception) -> WebError:
    """Domain error → this surface's error envelope."""
    if isinstance(exc, svc.ListNotFound):
        return WebError(404, str(exc))
    return WebError(422, str(exc))


class ListCreate(BaseModel):
    label: str = Field(min_length=1, max_length=160)
    kind: str = "shopping"
    color: str = "#6E9BE0"
    default_grocery_list: bool = False
    hide_on_device: bool = False


class ListUpdate(BaseModel):
    label: Optional[str] = Field(default=None, min_length=1, max_length=160)
    kind: Optional[str] = None
    color: Optional[str] = None
    position: Optional[int] = None
    default_grocery_list: Optional[bool] = None
    hide_on_device: Optional[bool] = None


class ItemCreate(BaseModel):
    label: str = Field(min_length=1, max_length=512)
    section: Optional[str] = None
    status: Optional[str] = None


class ItemUpdate(BaseModel):
    label: Optional[str] = Field(default=None, min_length=1, max_length=512)
    status: Optional[str] = None
    #: Explicit `null` moves the item out of its section, so this cannot use
    #: `exclude_none` — presence and value both carry meaning.
    section: Optional[str] = None


class ItemMove(BaseModel):
    """`after_item_id` is the item to follow; `null` means first in the section."""
    after_item_id: Optional[int] = None
    section: Optional[str] = None


class BulkIds(BaseModel):
    item_ids: list[int]


class BulkStatus(BaseModel):
    item_ids: list[int]
    status: str = "completed"


class BulkSection(BaseModel):
    item_ids: list[int]
    section: Optional[str] = None


def item_json(item: ListItem) -> dict:
    return {"id": item.id, "label": item.label, "status": item.status,
            "section": item.section, "position": item.position}


# ---------------------------------------------------------------------------
# response models (#87)
# ---------------------------------------------------------------------------

class ListItemOut(BaseModel):
    id: int
    label: str
    status: str
    section: Optional[str]
    position: int


class ListOut(BaseModel):
    id: int
    label: str
    kind: str
    #: `Mapped[str]` with a default on the model — not nullable, so declaring it
    #: optional here would have taught the client to handle a null that cannot
    #: happen. `tsc` said so the moment `Lists.tsx` passed it to `tint()`.
    color: str
    position: int
    default_grocery_list: bool
    hide_on_device: bool
    items: list[ListItemOut]
    #: The sections these items are in, alphabetically — the same derivation
    #: `/hq` puts in `meta.sections`, so a browser can render section headers
    #: without inferring them and disagreeing with the panel.
    sections: list[str]


class DeletedOut(BaseModel):
    deleted: int


class DeletedManyOut(BaseModel):
    deleted: list[int]


def list_json(row: ListModel, items: list[ListItem]) -> dict:
    """
    One list and its items.

    There used to be two of these: the listing carried `default_grocery_list`
    and `hide_on_device`, and `create_list` built its own dict without them — so
    the list you just made came back missing two fields the same list had when
    listed a moment later. `ListOut` caught it (#87), the same way `SittingOut`
    caught the missing `note`. One builder, so they cannot disagree again.
    """
    return {
        "id": row.id,
        "label": row.label,
        "kind": row.kind,
        "color": row.color,
        "position": row.position,
        "default_grocery_list": row.default_grocery_list,
        "hide_on_device": row.hide_on_device,
        "items": [item_json(i) for i in items],
        "sections": svc.sections_meta(items),
    }


async def _list_json(session: AsyncSession, row: ListModel) -> dict:
    return list_json(row, await svc.items_for(session, [row.id]))


async def _owned_list(session: AsyncSession, household_id: int,
                      list_id: int) -> ListModel:
    try:
        return await svc.owned_list(session, household_id, list_id)
    except svc.ListNotFound as exc:
        raise _fail(exc)


async def _owned_item(session: AsyncSession, household_id: int,
                      item_id: int) -> ListItem:
    try:
        return await svc.owned_item(session, household_id, item_id)
    except svc.ListNotFound as exc:
        raise _fail(exc)


def _changes(body: BaseModel, *, keep_none: tuple[str, ...] = ()) -> dict[str, Any]:
    """
    Only what the client actually sent.

    `keep_none` names the fields where an explicit `null` is a value rather than
    an omission — `section` being the one that matters, since sending it is how
    an item leaves a section.
    """
    sent = body.model_dump(exclude_unset=True)
    return {k: v for k, v in sent.items() if v is not None or k in keep_none}


# ---- lists ------------------------------------------------------------------

@router.get("/lists", response_model=list[ListOut])
async def list_lists(principal: WebPrincipal = Depends(current_household),
                     session: AsyncSession = Depends(get_session)) -> list[dict]:
    rows = await svc.lists_for(session, principal.household_id)
    by_list = await svc.items_by_list(session, rows)
    return [list_json(row, by_list[row.id]) for row in rows]


@router.get("/lists/{list_id}", response_model=ListOut)
async def get_list(list_id: int,
                   principal: WebPrincipal = Depends(current_household),
                   session: AsyncSession = Depends(get_session)) -> dict:
    """One list by id, so a detail route survives a reload with nothing cached."""
    row = await _owned_list(session, principal.household_id, list_id)
    return await _list_json(session, row)


@router.post("/lists", status_code=201, response_model=ListOut)
async def create_list(body: ListCreate,
                      principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                      session: AsyncSession = Depends(get_session)) -> dict:
    try:
        row = await svc.create_list(session, principal.household_id,
                                    body.model_dump())
    except svc.ListError as exc:
        raise _fail(exc)
    await refresh.list_changed(refresh.LIST_CREATED, row.id)
    return await _list_json(session, row)


@router.patch("/lists/{list_id}", response_model=ListOut)
async def update_list(list_id: int, body: ListUpdate,
                      principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                      session: AsyncSession = Depends(get_session)) -> dict:
    """
    Rename, recolour, reorder, hide, or nominate the grocery list.

    Nominating one clears any other — the service holds that invariant, because
    `add_recipe_to_grocery_list` resolves "the" grocery list by taking the first
    row that claims to be it.
    """
    row = await _owned_list(session, principal.household_id, list_id)
    try:
        await svc.update_list(session, row, _changes(body))
    except svc.ListError as exc:
        raise _fail(exc)
    await refresh.list_changed(refresh.LIST_UPDATED, row.id)
    return await _list_json(session, row)


@router.delete("/lists/{list_id}", response_model=DeletedOut)
async def delete_list(list_id: int,
                      principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                      session: AsyncSession = Depends(get_session)) -> dict:
    row = await _owned_list(session, principal.household_id, list_id)
    await svc.delete_list(session, row)
    await refresh.list_changed(refresh.LIST_DELETED, list_id)
    return {"deleted": list_id}


@router.post("/lists/{list_id}/clear_completed", response_model=ListOut)
async def clear_completed(list_id: int,
                          principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                          session: AsyncSession = Depends(get_session)) -> dict:
    """Drop every completed item, then close the gaps it left behind."""
    row = await _owned_list(session, principal.household_id, list_id)
    await svc.clear_completed(session, row)
    await refresh.list_changed(refresh.LIST_UPDATED, row.id)
    return await _list_json(session, row)


# ---- items ------------------------------------------------------------------
# The literal `items` paths are declared before `/lists/{list_id}`-shaped ones
# that could otherwise swallow them.

@router.post("/lists/items/bulk_destroy", response_model=DeletedManyOut)
async def bulk_destroy(body: BulkIds,
                       principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                       session: AsyncSession = Depends(get_session)) -> dict:
    """Delete several items at once, renumbering every section they leave."""
    lists = {(await _owned_item(session, principal.household_id, i)).list_id
             for i in body.item_ids}
    try:
        removed = await svc.destroy_items(session, principal.household_id,
                                          body.item_ids)
    except (svc.ListError, svc.ListNotFound) as exc:
        raise _fail(exc)
    for list_id in lists:
        await refresh.list_changed(refresh.LIST_UPDATED, list_id)
    return {"deleted": removed}


@router.post("/lists/items/bulk_section", response_model=list[ListItemOut])
async def bulk_section(body: BulkSection,
                       principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                       session: AsyncSession = Depends(get_session)) -> list[dict]:
    """Move several items into one section, in the order given."""
    try:
        items = await svc.move_items_to_section(
            session, principal.household_id, body.item_ids, body.section)
    except (svc.ListError, svc.ListNotFound) as exc:
        raise _fail(exc)
    for list_id in {i.list_id for i in items}:
        await refresh.list_changed(refresh.LIST_UPDATED, list_id)
    return [item_json(i) for i in items]


@router.post("/lists/items/bulk_status", response_model=list[ListItemOut])
async def bulk_status(body: BulkStatus,
                      principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                      session: AsyncSession = Depends(get_session)) -> list[dict]:
    """
    Tick several items off (or back on) at once.

    Exists for the Amazon hand-off (#135): you buy a cartful and check off
    exactly what was in it — never the items that did not make it, which are
    the whole reason anyone looks at that dialog twice.
    """
    try:
        items = await svc.set_status(session, principal.household_id,
                                     body.item_ids, body.status)
    except (svc.ListError, svc.ListNotFound) as exc:
        raise _fail(exc)
    for list_id in {i.list_id for i in items}:
        await refresh.list_changed(refresh.LIST_UPDATED, list_id)
    return [item_json(i) for i in items]


@router.post("/lists/items/{item_id}/move", response_model=ListItemOut)
async def move_item(item_id: int, body: ItemMove,
                    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                    session: AsyncSession = Depends(get_session)) -> dict:
    """
    Reorder within a section, or move into one at a chosen place.

    `after_item_id: null` means first. Omitting `section` keeps the item where it
    is (or adopts the anchor's); sending `null` takes it out of any section.
    """
    item = await _owned_item(session, principal.household_id, item_id)
    sent = body.model_dump(exclude_unset=True)
    try:
        await svc.move_item(
            session, principal.household_id, item,
            after_item_id=body.after_item_id,
            section=sent["section"] if "section" in sent else svc.KEEP)
    except (svc.ListError, svc.ListNotFound) as exc:
        raise _fail(exc)
    await refresh.list_changed(refresh.LIST_ITEM_UPDATED, item.list_id, item.id)
    return item_json(item)


@router.post("/lists/{list_id}/items", status_code=201, response_model=ListItemOut)
async def add_item(list_id: int, body: ItemCreate,
                   principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                   session: AsyncSession = Depends(get_session)) -> dict:
    await _owned_list(session, principal.household_id, list_id)
    try:
        item = await svc.add_item(session, list_id, body.model_dump())
    except svc.ListError as exc:
        raise _fail(exc)
    await refresh.list_changed(refresh.LIST_ITEM_CREATED, list_id, item.id)
    return item_json(item)


@router.patch("/lists/items/{item_id}", response_model=ListItemOut)
async def update_item(item_id: int, body: ItemUpdate,
                      principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                      session: AsyncSession = Depends(get_session)) -> dict:
    item = await _owned_item(session, principal.household_id, item_id)
    try:
        await svc.update_item(session, item, _changes(body, keep_none=("section",)))
    except svc.ListError as exc:
        raise _fail(exc)
    await refresh.list_changed(refresh.LIST_ITEM_UPDATED, item.list_id, item.id)
    return item_json(item)


@router.delete("/lists/items/{item_id}", response_model=DeletedOut)
async def delete_item(item_id: int,
                      principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                      session: AsyncSession = Depends(get_session)) -> dict:
    item = await _owned_item(session, principal.household_id, item_id)
    list_id = item.list_id
    await svc.delete_item(session, item)
    await refresh.list_changed(refresh.LIST_ITEM_DELETED, list_id, item_id)
    return {"deleted": item_id}


# ---------------------------------------------------------------------------
# Amazon hand-off (#122)
# ---------------------------------------------------------------------------

class AmazonItemOut(BaseModel):
    item_id: int
    label: str
    #: matched | no_match | blocked | error
    status: str
    asin: Optional[str] = None
    title: Optional[str] = None
    price: Optional[str] = None
    #: Always present when `status` is not `matched`, so the UI can offer a
    #: per-item escape hatch for everything the cart URL could not carry.
    add_url: Optional[str] = None
    detail: Optional[str] = None
    #: `search` when Amazon's own ranking picked it, `model` when the bound
    #: shopping-match model overrode that (#131). Declared here because a
    #: response model **drops** what it does not declare — silently, which
    #: this file has learned twice already.
    chosen_by: str = "search"
    confidence: Optional[float] = None
    why: Optional[str] = None


class AmazonHandoffOut(BaseModel):
    list_id: int
    #: Usually one. More than one when the list is long enough that a single
    #: URL would exceed what a browser will carry.
    cart_urls: list[str]
    matched: int
    unmatched: int
    #: False when ASIN lookup is off or refused — the UI should explain that
    #: only per-item links are available rather than implying a failure.
    search_enabled: bool
    items: list[AmazonItemOut]


class CartRequest(BaseModel):
    asins: list[str]


class CartOut(BaseModel):
    cart_urls: list[str]


@router.post("/lists/{list_id}/amazon/cart", response_model=CartOut)
async def amazon_cart(list_id: int, body: CartRequest,
                      principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                      session: AsyncSession = Depends(get_session)) -> dict:
    """
    Rebuild the cart URL for a subset of what was matched.

    Rejecting a bad match (#134) has to remove its ASIN from the cart link, or
    the correction is cosmetic and you buy the thing anyway. That could be done
    in the browser with string surgery, but it would mean a second implementation
    of ASIN numbering, the associate tag and the length splitting — and the two
    would drift, which is #83 again.

    No search happens here, so it is cheap enough to call on every rejection.
    """
    await _owned_list(session, principal.household_id, list_id)
    asins = [a.strip().upper() for a in body.asins]
    bad = [a for a in asins if not amazon.ASIN_RE.match(a)]
    if bad:
        raise WebError(422, f"Not an ASIN: {bad[0]}.", field="asins")
    if len(asins) > settings.amazon_max_items:
        raise WebError(422, f"At most {settings.amazon_max_items} items.",
                       field="asins")
    return {"cart_urls": amazon.cart_urls([(a, 1) for a in asins])}


@router.post("/lists/{list_id}/amazon", response_model=AmazonHandoffOut)
async def amazon_handoff(list_id: int,
                         principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                         session: AsyncSession = Depends(get_session)) -> dict:
    """
    Turn a list's pending items into an Amazon cart URL.

    Nothing is written and no credential is used: the response is a URL the
    household opens on a device where they are already signed in. Completed
    items are excluded — that is the shopping you already did.
    """
    row = await _owned_list(session, principal.household_id, list_id)
    handoff = await amazon.handoff_for_list(session, row)
    return {
        "list_id": row.id,
        "cart_urls": handoff.cart_urls,
        "matched": handoff.matched,
        "unmatched": handoff.unmatched,
        "search_enabled": handoff.search_enabled,
        "items": [vars(outcome) for outcome in handoff.items],
    }
