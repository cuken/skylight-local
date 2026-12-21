"""
Lists and list items, for the frame.

Shape comes from the `GET /hq/frames/{frame}/lists` and
`GET /hq/frames/{frame}/lists/{id}` captures: `data` is `list` resources with a
`list_items` relationship, `included` carries the `list_item` resources, and
`meta.sections` names the sections. Both captures return `304` on repeat, so the
two reads are conditional-GET capable.

The write side has no capture (the flows are read-only), so request bodies
follow the client's own request schemas in `reference/api-schemas.json`
(`MoveListItemRequestParams`, `DeleteMultipleListItemsParams`,
`MoveItemsToSectionRequestParams`) and are otherwise plain attribute bodies.

**The rules themselves live in `services/lists.py`** — positions, sections,
renumbering, ownership — because the browser needs the same ones and the two
copies had already drifted (#51). What stays here is what is genuinely `/hq`:
the frame-name path scoping, the JSON:API envelope, and conditional GET.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import current_frame
from ..db import get_session
from ..http_cache import conditional
from ..jsonapi import document
from ..models import Frame, ListItem, ListModel
from ..serializers import list_item_resource, list_resource
from ..reqbody import parse_body
from ..services import amazon
from ..services import lists as svc

router = APIRouter(prefix="/hq")

log = logging.getLogger("skylight_local")


def _guard(frame: Frame, name: str) -> None:
    """
    The path name is **advisory**. The token is the credential.

    Same rule as `frames.py`, which is the point: that module dropped its 403
    when renaming a device was found to brick it, and this copy was left
    raising. So a rename kept working everywhere *except* lists, which went to
    403 permanently — the device caches its name at bind time and has nothing
    to re-learn a new one from.

    Both devices were in that state when this was found: the panel asking as
    `skylight-local-1111` against a frame the server had renamed to
    `skylight-pi5`, and the emulator as `skylight-local-0000`. Every list read
    and write 403'd, so the shopping list on the panel could not change at all —
    which had been mistaken for the push layer not working (#67, #104).

    The check protects nothing here for the same reason it protected nothing
    there: every handler below operates on `frame`, resolved from the token, and
    none looks a frame up by the path segment.
    """
    if frame.name != name:
        log.info("frame %s addressed itself as %r; using the token's frame",
                 frame.name, name)


async def _body(request: Request) -> dict:
    raw = await parse_body(request)
    if not isinstance(raw, dict):
        return {}
    # Tolerate both a flat body and a singular wrapper (`{"list_item": {...}}`).
    for wrapper in ("list", "list_item"):
        inner = raw.get(wrapper)
        if isinstance(inner, dict):
            return {**{k: v for k, v in raw.items() if k != wrapper}, **inner}
    return raw


def _fail(exc: Exception) -> HTTPException:
    """Domain error → the `{"errors": [...]}` body this surface returns."""
    code = 404 if isinstance(exc, svc.ListNotFound) else 422
    return HTTPException(code, detail={"errors": [str(exc)]})


async def _owned_list(lid: int, frame: Frame, session: AsyncSession) -> ListModel:
    try:
        return await svc.owned_list(session, frame.household_id, lid)
    except svc.ListNotFound as exc:
        raise _fail(exc)


async def _owned_item(iid: int, frame: Frame, session: AsyncSession) -> ListItem:
    try:
        return await svc.owned_item(session, frame.household_id, iid)
    except svc.ListNotFound as exc:
        raise _fail(exc)


async def _list_document(session: AsyncSession, lst: ListModel) -> dict:
    items = await svc.items_for(session, [lst.id])
    return document(
        list_resource(lst, [i.id for i in items]),
        included=[list_item_resource(i) for i in items],
        meta={"sections": svc.sections_meta(items)},
    )


# ---- lists ------------------------------------------------------------------

@router.get("/frames/{name}/lists")
async def index_lists(name: str, request: Request,
                      frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    lists = await svc.lists_for(session, frame.household_id)
    by_list = await svc.items_by_list(session, lists)
    items = [i for l in lists for i in by_list[l.id]]

    doc = document(
        [list_resource(l, [i.id for i in by_list[l.id]]) for l in lists],
        included=[list_item_resource(i) for i in items],
        # NO document-level `meta` here. An earlier guess added the union of
        # every list's sections; both sources of truth say otherwise:
        #   * the captured collection response is exactly {data, included}
        #   * the client models split -- GeneralListResponse (a single list)
        #     declares `meta` as a nullable ListMeta, while RetrieveListsResponse
        #     (this collection) declares only `data` and `included`.
        # `meta` stays on the single-list responses below, where it is real.
    )
    return conditional(doc, request)


@router.get("/frames/{name}/lists/{lid}")
async def show_list(name: str, lid: int, request: Request,
                    frame: Frame = Depends(current_frame),
                    session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    lst = await _owned_list(lid, frame, session)
    return conditional(await _list_document(session, lst), request)


@router.post("/frames/{name}/lists")
async def create_list(name: str, request: Request,
                      frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    try:
        lst = await svc.create_list(session, frame.household_id,
                                    await _body(request))
    except svc.ListError as exc:
        raise _fail(exc)
    return await _list_document(session, lst)


@router.patch("/frames/{name}/lists/{lid}")
@router.put("/frames/{name}/lists/{lid}")
async def update_list(name: str, lid: int, request: Request,
                      frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    lst = await _owned_list(lid, frame, session)
    try:
        await svc.update_list(session, lst, await _body(request))
    except svc.ListError as exc:
        raise _fail(exc)
    return await _list_document(session, lst)


@router.delete("/frames/{name}/lists/{lid}")
async def delete_list(name: str, lid: int, frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    lst = await _owned_list(lid, frame, session)
    await svc.delete_list(session, lst)
    return document(None)


@router.post("/frames/{name}/lists/{lid}/clear_completed")
async def clear_completed(name: str, lid: int, frame: Frame = Depends(current_frame),
                          session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    lst = await _owned_list(lid, frame, session)
    await svc.clear_completed(session, lst)
    return await _list_document(session, lst)


@router.post("/frames/{name}/lists/{lid}/amazon")
async def amazon_handoff(name: str, lid: int, frame: Frame = Depends(current_frame),
                         session: AsyncSession = Depends(get_session)):
    """
    The device half of #122: turn this list into an Amazon cart URL.

    Not an endpoint upstream has, so there is no capture to match and nothing
    in `api-schemas.json` to follow — it is ours, and the client will not call
    it until `skylight-client#17` lands. It exists now so that ticket is a UI
    change against a working server rather than both halves at once.

    Answers in the JSON:API envelope like every other `/hq` route, with the
    hand-off under `meta` because it is not a persisted resource: nothing here
    has an id, and inventing a `type` for a URL we computed would be lying
    about the shape of our own data.
    """
    _guard(frame, name)
    lst = await _owned_list(lid, frame, session)
    handoff = await amazon.handoff_for_list(session, lst)
    return document(None, meta={
        "list_id": str(lst.id),
        "cart_urls": handoff.cart_urls,
        "matched": handoff.matched,
        "unmatched": handoff.unmatched,
        "search_enabled": handoff.search_enabled,
        "items": [vars(outcome) for outcome in handoff.items],
    })


# ---- list items -------------------------------------------------------------
# Declared before `/list_items/{iid}` so the literal paths always win.

@router.post("/list_items/bulk_destroy")
async def bulk_destroy(request: Request, frame: Frame = Depends(current_frame),
                       session: AsyncSession = Depends(get_session)):
    """`DeleteMultipleListItemsParams` — `{"ids": [...]}`."""
    body = await _body(request)
    try:
        await svc.destroy_items(session, frame.household_id,
                                body.get("ids") or body.get("item_ids") or [])
    except (svc.ListError, svc.ListNotFound) as exc:
        raise _fail(exc)
    return document([])


@router.post("/list_items/bulk_update_section")
async def bulk_update_section(request: Request, frame: Frame = Depends(current_frame),
                              session: AsyncSession = Depends(get_session)):
    """
    `MoveItemsToSectionRequestParams` — `{"item_ids": [...], "section": "..."}`.

    Items land at the end of the target section in the order they were given.
    """
    body = await _body(request)
    try:
        items = await svc.move_items_to_section(
            session, frame.household_id,
            body.get("item_ids") or body.get("ids") or [], body.get("section"))
    except (svc.ListError, svc.ListNotFound) as exc:
        raise _fail(exc)
    return document([list_item_resource(i) for i in items])


# ---- nested item routes -----------------------------------------------------
# The real client addresses items *through* their list:
#   POST /hq/frames/{frame}/lists/{lid}/list_items
# rather than the flat /hq/list_items the schemas suggested. Observed against a
# live device 2026-08-07, which was getting a 501. Both spellings work; the
# nested one is authoritative because it is what the device actually sends.


@router.post("/frames/{name}/lists/{lid}/list_items")
async def create_item_nested(name: str, lid: int, request: Request,
                             frame: Frame = Depends(current_frame),
                             session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    lst = await _owned_list(lid, frame, session)
    try:
        item = await svc.add_item(session, lst.id, await _body(request))
    except svc.ListError as exc:
        raise _fail(exc)
    return document(list_item_resource(item))


@router.patch("/frames/{name}/lists/{lid}/list_items/{iid}")
@router.put("/frames/{name}/lists/{lid}/list_items/{iid}")
async def update_item_nested(name: str, lid: int, iid: int, request: Request,
                             frame: Frame = Depends(current_frame),
                             session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    await _owned_list(lid, frame, session)
    return await update_item(iid, request, frame, session)


@router.delete("/frames/{name}/lists/{lid}/list_items/{iid}")
async def delete_item_nested(name: str, lid: int, iid: int,
                             frame: Frame = Depends(current_frame),
                             session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    await _owned_list(lid, frame, session)
    item = await _owned_item(iid, frame, session)
    await svc.delete_item(session, item)
    return document(None)


@router.delete("/list_items/{iid}")
async def delete_item(iid: int, frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    """Single-item delete — only bulk_destroy existed before."""
    item = await _owned_item(iid, frame, session)
    await svc.delete_item(session, item)
    return document(None)


@router.post("/list_items")
async def create_item(request: Request, frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    body = await _body(request)
    if body.get("list_id") is None:
        raise HTTPException(422, detail={"errors": ["list_id is required."]})
    lst = await _owned_list(int(body["list_id"]), frame, session)
    try:
        item = await svc.add_item(session, lst.id, body)
    except svc.ListError as exc:
        raise _fail(exc)
    return document(list_item_resource(item))


@router.patch("/list_items/{iid}")
@router.put("/list_items/{iid}")
async def update_item(iid: int, request: Request, frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    item = await _owned_item(iid, frame, session)
    try:
        await svc.update_item(session, item, await _body(request))
    except svc.ListError as exc:
        raise _fail(exc)
    return document(list_item_resource(item))


@router.post("/list_items/{iid}/move")
async def move_item(iid: int, request: Request, frame: Frame = Depends(current_frame),
                    session: AsyncSession = Depends(get_session)):
    """
    `MoveListItemRequestParams` — `{"after_item_id": <id|null>, "section": ...}`.

    `after_item_id` is the item the moved item should follow; `null` (or absent)
    means "first in the section". An omitted `section` key keeps the item where
    it is, or adopts the anchor's section — sending `"section": null` explicitly
    moves it out of any section.
    """
    item = await _owned_item(iid, frame, session)
    body = await _body(request)
    try:
        await svc.move_item(
            session, frame.household_id, item,
            after_item_id=body.get("after_item_id"),
            section=body["section"] if "section" in body else svc.KEEP)
    except (svc.ListError, svc.ListNotFound) as exc:
        raise _fail(exc)
    return document(list_item_resource(item))
