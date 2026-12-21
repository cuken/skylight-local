"""
External calendar sources — CRUD plus a manual sync.

Upstream has no capture for these endpoints; the only trace of the resource in
`reference/` is the empty `source_calendars` / `source_calendar_categorizations`
relationships on `category_detail`, which fixes the type name and nothing else.
So the paths follow the issue and the shape follows our columns — see
`serializers.source_calendar_resource` for what came from where.

Parsing and reconciliation live in `skylight_local/ingest.py`; this module is
the HTTP skin over it, plus ownership checks.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import current_frame
from ..db import get_session
from ..ingest import (FETCH_SCHEMES, PROVIDERS, Fetcher, FetchError, IcsError,
                      drop_event, fetch_ics, normalise_url, set_event_category)
from ..providers.base import NeedsReauth, ProviderError, supports_writeback
from ..services import calendar_sync
from ..jsonapi import document
from ..models import CalendarEvent, Category, Frame, Household, SourceCalendar
from ..serializers import category_resource, source_calendar_resource
from ..reqbody import parse_body

router = APIRouter(prefix="/hq")

DIRECTIONS = ("one_way", "two_way")

#: Providers that are only meaningful with a feed URL — the rest are OAuth
#: account links whose URL we may not know yet.
URL_REQUIRED = ("webcal", "ics", "caldav")


def ics_fetcher() -> Fetcher:
    """
    Injected so tests can serve fixture ICS text instead of reaching the network.

    A dependency rather than a module global: `app.dependency_overrides` is
    per-app, and the test suite builds a fresh app per test.
    """
    return fetch_ics


# ---- helpers ----------------------------------------------------------------

async def _body(request: Request) -> dict:
    """Accept a flat body or the JSON:API envelope the client sends elsewhere."""
    raw = await parse_body(request)
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("data"), dict):
        raw = raw["data"]
    merged = dict(raw)
    if isinstance(raw.get("attributes"), dict):
        merged.update(raw["attributes"])
    return merged


async def _owned(sid: int, frame: Frame, session: AsyncSession) -> SourceCalendar:
    sc = await session.get(SourceCalendar, sid)
    if sc is None or sc.household_id != frame.household_id:
        raise HTTPException(404, detail={"errors": ["Source calendar not found."]})
    return sc


async def _owned_category(cid, frame: Frame, session: AsyncSession) -> int:
    try:
        value = int(cid)
    except (TypeError, ValueError):
        raise HTTPException(422, detail={"errors": [f"Bad category id: {cid!r}."]})
    cat = await session.get(Category, value)
    if cat is None or cat.household_id != frame.household_id:
        raise HTTPException(404, detail={"errors": [f"Category {value} not found."]})
    return value


def _check_provider(provider) -> str:
    value = str(provider or "").strip().lower()
    if value not in PROVIDERS:
        raise HTTPException(422, detail={"errors": [
            f"`provider` must be one of: {', '.join(PROVIDERS)}."]})
    return value


def _check_direction(direction, sc: Optional[SourceCalendar] = None,
                     provider: Optional[str] = None) -> str:
    """
    Validate `direction` — and, for `two_way`, that there is a write path.

    `two_way` used to mean "mark the imported events editable", with nothing
    writing anything back: you could change an event and watch the next sync
    revert it. Now it means the change is pushed, so it is only accepted where
    something can push it, and refusing is the honest answer rather than a
    promise that quietly is not kept.
    """
    value = str(direction or "one_way").strip().lower()
    if value not in DIRECTIONS:
        raise HTTPException(422, detail={"errors": [
            f"`direction` must be one of: {', '.join(DIRECTIONS)}."]})
    if value == "two_way":
        name = provider or (sc.provider if sc else None)
        linked = bool(sc and sc.calendar_account_id and sc.remote_id)
        if not (supports_writeback(name) and linked):
            raise HTTPException(422, detail={"errors": [
                f"`two_way` is not available for `{name}`: changes cannot be "
                f"written back, so an edit would be silently reverted on the "
                f"next sync. Connect the account from the web app first."]})
    return value


def _check_url(url, provider: str) -> Optional[str]:
    value = (url or "").strip() or None
    if value is None:
        if provider in URL_REQUIRED:
            raise HTTPException(422, detail={"errors": [
                f"`url` is required for provider `{provider}`."]})
        return None
    if not value.lower().startswith(FETCH_SCHEMES):
        raise HTTPException(422, detail={"errors": [
            "`url` must be http://, https://, webcal:// or webcals://."]})
    return value


async def _rows(frame: Frame, session: AsyncSession) -> list[SourceCalendar]:
    return list((await session.execute(
        select(SourceCalendar)
        .where(SourceCalendar.household_id == frame.household_id)
        .order_by(SourceCalendar.id)
    )).scalars().all())


async def _included(rows: list[SourceCalendar], frame: Frame,
                    session: AsyncSession) -> list[dict]:
    ids = {sc.category_id for sc in rows if sc.category_id}
    if not ids:
        return []
    cats = (await session.execute(
        select(Category)
        .where(Category.household_id == frame.household_id, Category.id.in_(ids))
        .order_by(Category.position, Category.id)
    )).scalars().all()
    return [category_resource(c) for c in cats]


async def _default_tz(frame: Frame, session: AsyncSession) -> str:
    household = await session.get(Household, frame.household_id)
    return frame.timezone or (household.timezone if household else None) or "UTC"


# ---- endpoints --------------------------------------------------------------

@router.get("/source_calendars")
async def list_source_calendars(frame: Frame = Depends(current_frame),
                                session: AsyncSession = Depends(get_session)):
    rows = await _rows(frame, session)
    return document([source_calendar_resource(sc) for sc in rows],
                    included=await _included(rows, frame, session))


@router.post("/source_calendars")
async def create_source_calendar(request: Request,
                                 frame: Frame = Depends(current_frame),
                                 session: AsyncSession = Depends(get_session)):
    body = await _body(request)
    provider = _check_provider(body.get("provider"))
    sc = SourceCalendar(
        household_id=frame.household_id,
        provider=provider,
        url=_check_url(body.get("url"), provider),
        email=(str(body["email"]).strip() or None) if body.get("email") else None,
        direction=_check_direction(body.get("direction"), provider=provider),
        default_for_new_events=bool(body.get("default_for_new_events", False)),
    )
    if body.get("category_id") is not None:
        sc.category_id = await _owned_category(body["category_id"], frame, session)

    session.add(sc)
    await session.flush()
    if sc.default_for_new_events:
        await _clear_defaults(sc.id, frame, session)
    await session.commit()
    await session.refresh(sc)
    return document(source_calendar_resource(sc))


@router.patch("/source_calendars/{sid}")
@router.put("/source_calendars/{sid}")
async def update_source_calendar(sid: int, request: Request,
                                 frame: Frame = Depends(current_frame),
                                 session: AsyncSession = Depends(get_session)):
    sc = await _owned(sid, frame, session)
    body = await _body(request)

    if "provider" in body:
        sc.provider = _check_provider(body["provider"])
    if "direction" in body:
        sc.direction = _check_direction(body["direction"], sc)
    if "url" in body:
        sc.url = _check_url(body["url"], sc.provider)
    if "email" in body:
        sc.email = (str(body["email"]).strip() or None) if body["email"] else None
    if "category_id" in body:
        sc.category_id = (await _owned_category(body["category_id"], frame, session)
                          if body["category_id"] is not None else None)
        # Category lives on the source, so a re-point has to reach the events it
        # already imported; otherwise they keep the old profile until a re-sync.
        await _recategorise(sc, session)
    if "default_for_new_events" in body:
        sc.default_for_new_events = bool(body["default_for_new_events"])
        if sc.default_for_new_events:
            await _clear_defaults(sc.id, frame, session)

    await session.commit()
    await session.refresh(sc)
    return document(source_calendar_resource(sc))


@router.delete("/source_calendars/{sid}")
async def delete_source_calendar(sid: int, frame: Frame = Depends(current_frame),
                                 session: AsyncSession = Depends(get_session)):
    """
    Remove a source and everything it imported.

    Imported rows are `editable=False` — they hold no local edits — so leaving
    them behind would strand un-deletable events pointing at a source that no
    longer exists.
    """
    sc = await _owned(sid, frame, session)
    rows = (await session.execute(
        select(CalendarEvent).where(CalendarEvent.source_calendar_id == sc.id)
    )).scalars().all()
    for row in rows:
        await drop_event(row, session)
    await session.flush()
    await session.delete(sc)
    await session.commit()
    return document(None)


@router.post("/source_calendars/set_default_for_new_events")
async def set_default_for_new_events(request: Request,
                                     frame: Frame = Depends(current_frame),
                                     session: AsyncSession = Depends(get_session)):
    """
    Choose which source new locally created events belong to.

    At most one per household, so this is a set-one/clear-the-rest operation.
    A null id clears the flag entirely.
    """
    body = await _body(request)
    raw = body.get("source_calendar_id", body.get("id", ...))
    if raw is ...:
        raise HTTPException(422, detail={"errors": ["`source_calendar_id` is required."]})

    if raw is None:
        await _clear_defaults(None, frame, session)
    else:
        try:
            target = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(404, detail={"errors": ["Source calendar not found."]})
        sc = await _owned(target, frame, session)
        await _clear_defaults(sc.id, frame, session)
        sc.default_for_new_events = True

    await session.commit()
    rows = await _rows(frame, session)
    return document([source_calendar_resource(sc) for sc in rows],
                    included=await _included(rows, frame, session))


@router.post("/source_calendars/{sid}/sync")
async def sync_source(sid: int, frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session),
                      fetcher: Fetcher = Depends(ics_fetcher)):
    """
    Fetch the feed and reconcile it into `calendar_events`.

    Counts come back in `meta`. Failures are split deliberately: a feed we
    couldn't retrieve is 502 (not our fault, retry), a feed we retrieved but
    can't parse is 422 (the configured URL is wrong).
    """
    sc = await _owned(sid, frame, session)

    try:
        # Dispatch on how the source is configured, not on its provider name: a
        # linked account syncs through its provider, a feed URL through the ICS
        # path, and the panel's button works either way.
        result = await calendar_sync.sync(
            session, sc, fetcher=fetcher,
            default_tz=await _default_tz(frame, session))
    except calendar_sync.SyncNotPossible as exc:
        await session.rollback()
        raise HTTPException(422, detail={"errors": [str(exc)]})
    except NeedsReauth as exc:
        await session.commit()
        raise HTTPException(422, detail={"errors": [str(exc)]})
    except IcsError as exc:
        await session.rollback()
        raise HTTPException(422, detail={"errors": [f"Could not parse feed: {exc}"]})
    except (FetchError, ProviderError) as exc:
        await session.rollback()
        raise HTTPException(502, detail={"errors": [f"Could not fetch feed: {exc}"]})

    await session.commit()
    await session.refresh(sc)
    doc = document(source_calendar_resource(sc))
    doc["meta"] = result.as_meta()
    if sc.url:
        doc["meta"]["url"] = normalise_url(sc.url)
    return doc


# ---- shared mutations -------------------------------------------------------

async def _clear_defaults(keep: Optional[int], frame: Frame,
                          session: AsyncSession) -> None:
    for row in await _rows(frame, session):
        if row.id != keep and row.default_for_new_events:
            row.default_for_new_events = False
    await session.flush()


async def _recategorise(sc: SourceCalendar, session: AsyncSession) -> None:
    rows = (await session.execute(
        select(CalendarEvent).where(CalendarEvent.source_calendar_id == sc.id)
    )).scalars().all()
    for row in rows:
        await set_event_category(row, sc.category_id, session)
    await session.flush()
