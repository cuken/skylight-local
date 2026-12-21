"""
`GET /hq/messages` — the sync / cache-invalidation channel.

Not just photos. The response `meta` carries the client's sync cursor and, more
importantly, `clear_cache` — the flag that tells the device its locally cached
data is stale and must be refetched.

While this returned 501 the device never learned anything had changed: a window
it had already cached (this week) kept rendering pre-edit data, while a window
it had never fetched (two months out) rendered correctly. That is what "the
weekly event didn't create future occurrences" actually was — the expansion was
right all along, the client just never re-read it. Observed 2026-08-07.

Envelope verified against a captured upstream response:
    {"data": [...], "meta": {"has_next", "next_sync_token",
                             "next_sync_after", "clear_cache"}}
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from collections import deque

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import current_frame
from ..config import settings
from ..db import get_session
from ..jsonapi import document, iso, resource
from . import photos
from .photos import DISNEY_ALBUM_KIND
from ..models import (
    Album, CalendarEvent, Category, Chore, Frame, ListItem, ListModel, Message,
    MealCategory, Recipe, Sitting,
)

router = APIRouter(prefix="/hq")
log = logging.getLogger("skylight_local")

# Entities whose changes should invalidate the device's cache.
#
# `Message` (i.e. photos) belongs here more than anything else does:
# `clear_cache` is declared ONLY on FrameMessagesResponse, so it is the photo
# cache flag. Without it, dropping new files in the media folder never told the
# device anything had changed and the slideshow kept showing the old set.
_WATCHED = (CalendarEvent, Category, Chore, ListModel, ListItem,
            MealCategory, Message, Recipe, Sitting)


async def household_version(session: AsyncSession, household_id: int) -> str:
    """
    A cheap change-stamp for the household.

    Counts plus latest-id per watched table. Any create or delete moves it; an
    in-place update moves it only if the row count changed, so writes also bump
    it explicitly via `touch()`.
    """
    parts: list[str] = []
    for model in _WATCHED:
        col = getattr(model, "household_id", None)
        q = select(func.count(), func.coalesce(func.max(model.id), 0))
        if col is not None:
            q = q.where(col == household_id)
        count, newest = (await session.execute(q)).one()
        parts.append(f"{model.__tablename__[:3]}{count}.{newest}")
    return "-".join(parts)


#: The segment of `household_version` that is actually about photos.
#:
#: `messages` is the only watched table whose rows are assets, and its part is
#: the only one whose movement should invalidate the device's photo cache.
_PHOTO_PREFIX = Message.__tablename__[:3]          # "mes"


def _photo_stamp(token: str) -> str:
    """
    The `mes<count>.<newest>` part of a version string, or "" if absent.

    Absent matters, and is handled by the caller rather than here: an empty
    result means "this token says nothing about photos", and the caller treats
    that as not-stale. A token from before this shipped, or one a client
    invented, must not be read as "photos changed" -- clearing is the
    destructive direction, because clearing is what makes the frame delete
    things.
    """
    for part in (token or "").split("-"):
        if part.startswith(_PHOTO_PREFIX):
            return part
    return ""


async def visible_messages(session: AsyncSession,
                           household_id: int) -> list[Message]:
    """
    The household's assets, newest first, minus those only in hidden albums.

    Extracted from `list_messages` so the phone app's `/api/…/messages` reads
    exactly the same rows through exactly the same filter (#257). It answers a
    question about the *household*, not about a frame, which is why it takes an
    id rather than a `Frame`.

    Ingest runs here too — see `ensure_ingested` — because both callers are
    endpoints a client polls, and a photo copied into the media folder should
    appear on the next poll rather than waiting for a screen nobody opens.
    """
    rows = (await session.execute(
        select(Message)
        .where(Message.household_id == household_id,
               Message.destroyed == False)  # noqa: E712
        .order_by(Message.created_at.desc())
        .limit(50)
    )).scalars().all()

    # Albums the household has switched off. The device filters by album too,
    # but a hidden album's photos should not be on the wire at all.
    #
    # **Except the screensaver album**, where the same flag means something
    # else. Upstream serves its premium screensaver album with
    # `exclude_from_slideshow: true` *and* still returns all of its assets
    # here — checked against the real service on 2026-08-15, which is the only way this was
    # ever going to be settled. The flag tells the client "do not deal these
    # into the photo rotation"; it does not mean "do not send them". Filtering
    # them out here would leave the frame with an album it has adopted as its
    # screensaver and no pictures to put in it.
    hidden = {
        str(a.id) for a in (await session.execute(
            select(Album).where(Album.household_id == household_id,
                                Album.exclude_from_slideshow == True,  # noqa: E712
                                Album.kind != DISNEY_ALBUM_KIND)
        )).scalars().all()
    }
    kept = []
    for m in rows:
        albums_of = [x for x in (m.album_ids or "").split(",") if x]
        if albums_of and hidden and set(albums_of) <= hidden:
            continue
        kept.append(m)
    return kept


async def ensure_ingested(session: AsyncSession, household_id: int) -> None:
    """Pick up anything dropped in the media folder. Never fatal."""
    try:
        from .photos import ensure_default_album, sync_media
        await ensure_default_album(session, household_id)
        await sync_media(session, household_id)
    except Exception:                     # a bad media dir must not break sync
        log.exception("media: ingest during a messages read failed")


@router.get("/messages")
async def list_messages(sync_token: str | None = None,
                        frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    # Scan the drop folder here, not only when albums are polled: this is the
    # endpoint the device hits constantly, so a photo copied in shows up on the
    # next poll instead of waiting for a screen the user may never open.
    await ensure_ingested(session, frame.household_id)

    version = await household_version(session, frame.household_id)

    # Rows and the hidden-album filter both live in `visible_messages` now, so
    # the phone app's own messages endpoint reads exactly the same set.
    rows = await visible_messages(session, frame.household_id)

    data = []
    for m in rows:
        albums_of = [x for x in (m.album_ids or "").split(",") if x]
        item = resource("message_state", m.id, {
            # asset_type/asset_url/from_email are bare (non-nullable) on
            # FrameMessagesResponse$Attributes -- a null fails the whole list.
            "asset_url": m.asset_url or "",
            # List<String> on the client, not numbers.
            "album_ids": [str(x) for x in albums_of],
            "caption": m.caption or "",
            "created_at": iso(m.created_at),
            "from_email": m.from_email or "",
            "asset_type": m.asset_type or "photo",
        })
        # FrameMessagesResponse$Data.meta is REQUIRED and carries a required
        # `sync_token`; the device echoes it back to /messages/{id}/acknowledge.
        #
        # It must be NUMERIC. The wire type is a String, but the mapper does
        # `Long.parseLong(syncToken)` (FrameMessagesExtensionsKt), so the
        # household version string ("cal2.2-cat1.1-...") threw
        # NumberFormatException and the photo was dropped on the floor -- the
        # device downloaded the image and then stored nothing. The row id is
        # numeric, unique and monotonic, which is what a cursor wants.
        #
        # The DOCUMENT-level next_sync_token is a plain String and is never
        # parsed this way, so it keeps carrying the version stamp.
        item["meta"] = {"sync_token": str(m.id)}
        data.append(item)

    # Only a *mismatched* cursor means stale. Do NOT treat a missing cursor as
    # stale: the client re-polls immediately after being told to clear, so a
    # cold-started client (which sends no token) gets clear_cache=true, clears,
    # re-polls with no token, and loops. Measured at 82 req/s before this was
    # reverted. `clear_cache` governs the photo/message cache only — it is
    # declared solely on FrameMessagesResponse and does not drive calendar
    # refetching, so widening it buys nothing anyway.
    #
    # **And compare only the photo part of the stamp.** `household_version`
    # spans nine tables, so a calendar event, a chore, a list item or a recipe
    # moved it — and every one of those was telling the frame to throw away its
    # *photo* cache. That is not a wasted round trip, it is destructive: a
    # frame that has cleared its photo cache reconciles against its own empty
    # database, concludes the household's pictures are gone, and reports them
    # deleted with `mark_as_destroyed`. That is the mechanism behind #112, and
    # it emptied this household's library twice — 25 of 25 photos between
    # 2026-08-22 and 2026-08-24, a handful at a time, each burst landing within
    # seconds of an unrelated write.
    #
    # `next_sync_token` still carries the whole stamp: it is opaque to the
    # device, which only stores it and echoes it back, and narrowing what we
    # *send* would break every other reader of that field.
    sent = _photo_stamp(sync_token or "")
    stale = bool(settings.force_clear_cache) or (
        sync_token is not None and sent != ""
        and sent != _photo_stamp(version))
    next_after = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
        minutes=settings.poll_interval_minutes)

    return document(data, meta={
        "has_next": False,
        "next_sync_token": version,
        "next_sync_after": iso(next_after),
        "clear_cache": stale,
    })


@router.post("/messages/{mid}/acknowledge/{sync_token}")
async def acknowledge(mid: int, sync_token: str,
                      frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    msg = await session.get(Message, mid)
    if msg is not None and msg.household_id == frame.household_id:
        msg.acknowledged_at = dt.datetime.now(dt.timezone.utc)
        msg.sync_token = sync_token
        await session.commit()
    return document(None, meta={"acknowledged": True})


#: Recent destroy *transitions*, per frame id, newest last (#112).
#:
#: In memory on purpose. This guards a burst, and a burst is measured in
#: seconds; a restart clearing it costs nothing, and the alternative is a write
#: to the database on the path of the very operation we are trying not to
#: amplify.
_destroys: dict[int, deque] = {}


def _burst_exceeded(frame_id: int) -> int:
    """
    Record one destroy and report how many are in the window.

    Counts only transitions -- the caller checks `msg.destroyed` first -- so
    the device re-asserting tombstones it already sent cannot trip the ceiling.
    That distinction is the whole reason this is safe to turn on: without it,
    a frame doing exactly what it is supposed to do on every poll would look
    identical to the runaway.
    """
    window = max(1, settings.destroy_burst_window_seconds)
    now = time.monotonic()
    seen = _destroys.setdefault(frame_id, deque())
    while seen and now - seen[0] > window:
        seen.popleft()
    seen.append(now)
    return len(seen)


@router.post("/messages/{mid}/mark_as_destroyed")
async def mark_destroyed(mid: int, frame: Frame = Depends(current_frame),
                         session: AsyncSession = Depends(get_session)):
    """The frame deleted a photo, from its own menu or from a multi-select."""
    # The row is only marked, not removed: `destroyed` is the frame's own
    # vocabulary, and `sync_media` keys on `asset_url`, so the row staying
    # behind is what stops the next reconcile from resurrecting a picture the
    # user just threw away.
    #
    # But the *file* has to leave the drop folder, which it did not until now.
    # A marked row plus a file still sitting in `media/` is a state nothing can
    # see out of: the asset is filtered out of every response, `sync_media`
    # skips it as already known, and the folder listing still shows a photo no
    # client will ever display. This household lost 23 of its 25 pictures that
    # way on 2026-08-07, and nothing anywhere recorded that it had happened.
    #
    # `.trash/` keeps them recoverable — moving them back and re-polling is the
    # whole undo.
    msg = await session.get(Message, mid)
    if msg is not None and msg.household_id == frame.household_id:
        # Only on the transition. The device re-sends this for assets it has
        # already deleted -- it re-asserts its own tombstones on later polls --
        # and moving the file on every one of those made deletion something
        # that happens repeatedly rather than once. Put a file back in the drop
        # folder by hand and the next poll took it away again, which reads as
        # the folder deleting your photos (observed 2026-08-21, hours after the
        # move-the-file behaviour shipped).
        #
        # Guarding on the flag makes the endpoint idempotent, which is what it
        # always claimed to be: `destroyed = True` twice was already a no-op.
        if not msg.destroyed:
            # The ceiling (#112). Checked before anything is moved or marked,
            # so a refusal leaves the asset exactly as it was.
            #
            # 429 rather than a quiet success: answering "done" without doing
            # it would leave the frame believing a photo is gone that is still
            # in every response, and the disagreement would never resolve. The
            # frame re-sends destroys it still believes in, so a genuine delete
            # caught by the ceiling lands on a later poll.
            limit = settings.destroy_burst_limit
            count = _burst_exceeded(frame.id)
            if limit and count > limit:
                log.error(
                    "messages: frame %s asked to destroy %d assets in %ds -- "
                    "over the ceiling of %d, refusing. A frame that has lost "
                    "its local cache reconciles by destroying the library "
                    "(#112); check the photos before clearing this.",
                    frame.name, count, settings.destroy_burst_window_seconds,
                    limit)
                raise HTTPException(429, detail={"errors": [
                    "Too many deletions at once; try again shortly."]})
            photos.trash_asset(msg.asset_url)
            msg.destroyed = True
            await session.commit()
    return document(None)

