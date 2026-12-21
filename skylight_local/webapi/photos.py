"""
Photos and albums on the web API.

Until now a photo existed only if someone dropped a file into `media_dir`:
`sync_media` reconciled it into `messages`, assigned it to whichever album
sorted first, and that was the end of the story. Nothing could upload, create an
album, move an asset, edit a caption or delete a picture.

Three hazards shape this module, all of them consequences of the drop folder
being the source of truth:

* **Uploads race the reconcile.** `sync_media` deletes rows whose file has
  vanished and creates rows for files it finds, so a half-written upload can be
  ingested as a truncated image. Every write lands on a temp name in the same
  directory and is then `os.replace`d into position, which is atomic.

* **Filenames collide.** `sync_media` keys on `asset_url`, which is derived from
  the filename, so re-uploading `IMG_1234.jpg` would silently replace the
  existing asset. Stored names carry a random suffix.

* **Deleting must not resurrect.** Removing the row alone leaves the file on
  disk, and the next reconcile puts it straight back. Files move to
  `media_dir/.trash/` instead — `sync_media` only iterates `p.is_file()`, so a
  subdirectory is invisible to it, and a mistake stays recoverable.
"""
from __future__ import annotations

import secrets
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import assets
from ..config import settings
from ..db import get_session
from ..jsonapi import iso
from ..models import Album, Message
from ..routers.photos import (IMAGE_SUFFIXES, VIDEO_SUFFIXES, asset_url_for,
                              ensure_default_album, media_root,
                              sync_media, trash_asset, trash_root)
from ..webauth import (CAP_WRITE, WebError, WebPrincipal, current_household,
                       requires)

router = APIRouter(prefix="/api/v1", tags=["photos"])

MAX_UPLOAD_BYTES = 40 * 1024 * 1024

#: Sniffed, never trusted from the filename — `/media` is served
#: unauthenticated, so the extension is a claim, not evidence.
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)


def _sniff(head: bytes, original: str) -> Optional[str]:
    for magic, suffix in _MAGIC:
        if head.startswith(magic):
            return suffix
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    # ISO base media (MP4/MOV/M4V): "....ftyp" at offset 4.
    if head[4:8] == b"ftyp":
        suffix = Path(original).suffix.lower()
        return suffix if suffix in VIDEO_SUFFIXES else ".mp4"
    # HEIC is an ISO container too but some builds write a different brand;
    # accept it on the extension since the device decides whether it can
    # decode it anyway.
    if Path(original).suffix.lower() in {".heic", ".heif"}:
        return Path(original).suffix.lower()
    return None


# ---------------------------------------------------------------------------
# response models (#87)
# ---------------------------------------------------------------------------

class PhotoOut(BaseModel):
    id: int
    #: Relative — the browser is not on `asset_base`. See `assets.py`.
    url: str
    #: A small copy for the grid, or null when there is no point in one — a
    #: video, or a photo already smaller than the thumbnail (#124). Given
    #: explicitly rather than left for the client to construct, so the sizes
    #: stay a server decision and adding one does not need a client release.
    thumbnail_url: Optional[str] = None
    type: str
    caption: str
    liked: bool
    album_ids: list[int]
    created_at: str


class AlbumOut(BaseModel):
    id: int
    title: str
    kind: str
    position: int
    photos_count: int
    exclude_from_slideshow: bool


class RejectedOut(BaseModel):
    name: str
    reason: str


class UploadOut(BaseModel):
    uploaded: list[PhotoOut]
    #: Per-file, so one bad file in a multi-select does not fail the batch.
    rejected: list[RejectedOut]


class PhotoDeletedOut(BaseModel):
    deleted: int
    #: Where the file went, when it was moved aside rather than unlinked.
    trashed: Optional[str]


class DeletedOut(BaseModel):
    deleted: int


def _thumbnail_url(row: Message) -> Optional[str]:
    """
    The grid copy's URL, or None when a smaller file is not on offer.

    Only for photos: Pillow does not open an mp4, and a video tile already
    draws from its own poster frame. Null rather than a URL that would quietly
    serve the full original — the client can then keep using `url` knowingly
    instead of thinking it asked for a thumbnail and got one.
    """
    if row.asset_type != "photo":
        return None
    url = assets.relative(row.asset_url)
    return f"{url}?size=grid" if url else None


def photo_json(row: Message) -> dict:
    return {
        "id": row.id,
        # Relative, for the same reason avatars are: the browser is not on
        # `asset_base`. See `assets.py`.
        "url": assets.relative(row.asset_url),
        "thumbnail_url": _thumbnail_url(row),
        "type": row.asset_type,
        "caption": row.caption or "",
        "liked": bool(row.liked),
        "album_ids": [int(a) for a in (row.album_ids or "").split(",") if a.strip()],
        "created_at": iso(row.created_at),
    }


def album_json(row: Album, photos: int) -> dict:
    return {"id": row.id, "title": row.title, "kind": row.kind,
            "position": row.position, "photos_count": photos,
            "exclude_from_slideshow": bool(row.exclude_from_slideshow)}


async def _owned_photo(session: AsyncSession, household_id: int,
                       photo_id: int) -> Message:
    row = await session.get(Message, photo_id)
    if row is None or row.household_id != household_id:
        raise WebError(404, f"No such photo: {photo_id}.")
    return row


async def _owned_album(session: AsyncSession, household_id: int,
                       album_id: int) -> Album:
    row = await session.get(Album, album_id)
    if row is None or row.household_id != household_id:
        raise WebError(404, f"No such album: {album_id}.")
    return row


# ---------------------------------------------------------------------------
# photos
# ---------------------------------------------------------------------------

@router.get("/photos", response_model=list[PhotoOut])
async def list_photos(principal: WebPrincipal = Depends(current_household),
                      session: AsyncSession = Depends(get_session)) -> list[dict]:
    # Reconcile first, so a file dropped straight into the folder shows up here
    # as well as on the frame.
    await ensure_default_album(session, principal.household_id)
    await sync_media(session, principal.household_id)

    rows = (await session.execute(
        select(Message).where(Message.household_id == principal.household_id,
                              Message.destroyed == False)  # noqa: E712
        .order_by(Message.created_at.desc(), Message.id.desc())
    )).scalars().all()
    return [photo_json(r) for r in rows]


@router.post("/photos", status_code=201, response_model=UploadOut)
async def upload_photos(
    files: list[UploadFile] = File(...),
    album_id: Optional[int] = None,
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    album = (await _owned_album(session, principal.household_id, album_id)
             if album_id is not None
             else await ensure_default_album(session, principal.household_id))

    root = media_root()
    root.mkdir(parents=True, exist_ok=True)

    created: list[Message] = []
    rejected: list[dict] = []

    for upload in files:
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
        if not data:
            rejected.append({"name": upload.filename, "reason": "empty"})
            continue
        if len(data) > MAX_UPLOAD_BYTES:
            rejected.append({"name": upload.filename, "reason": "too large"})
            continue
        suffix = _sniff(data[:16], upload.filename or "")
        if suffix is None or suffix not in (IMAGE_SUFFIXES | VIDEO_SUFFIXES):
            rejected.append({"name": upload.filename, "reason": "not an image or video"})
            continue

        stem = Path(upload.filename or "photo").stem[:40] or "photo"
        name = f"{stem}-{secrets.token_hex(6)}{suffix}"

        # Same-directory temp + atomic rename: a reader (or `sync_media`) must
        # never observe a partially written file.
        temporary = root / f".{name}.part"
        temporary.write_bytes(data)
        temporary.replace(root / name)

        row = Message(
            household_id=principal.household_id,
            asset_url=asset_url_for(name),
            asset_type="video" if suffix in VIDEO_SUFFIXES else "photo",
            caption="",
            from_email="web@localhost",
            album_ids=str(album.id),
        )
        session.add(row)
        created.append(row)

    if created:
        await session.commit()
        for row in created:
            await session.refresh(row)

    return {"uploaded": [photo_json(r) for r in created], "rejected": rejected}


class PhotoUpdate(BaseModel):
    caption: Optional[str] = Field(default=None, max_length=2000)
    album_ids: Optional[list[int]] = None
    liked: Optional[bool] = None


@router.patch("/photos/{photo_id}", response_model=PhotoOut)
async def update_photo(photo_id: int, body: PhotoUpdate,
                       principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                       session: AsyncSession = Depends(get_session)) -> dict:
    row = await _owned_photo(session, principal.household_id, photo_id)
    changes = body.model_dump(exclude_unset=True)

    if changes.get("album_ids") is not None:
        for album_id in changes["album_ids"]:
            await _owned_album(session, principal.household_id, album_id)
        # Stored comma-separated, and the device reads these as **strings** —
        # do not "tidy" this into integers on the wire.
        row.album_ids = ",".join(str(a) for a in changes["album_ids"])
    if changes.get("caption") is not None:
        row.caption = changes["caption"]
    if changes.get("liked") is not None:
        row.liked = changes["liked"]

    await session.commit()
    await session.refresh(row)
    return photo_json(row)


@router.delete("/photos/{photo_id}", response_model=PhotoDeletedOut)
async def delete_photo(photo_id: int,
                       principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                       session: AsyncSession = Depends(get_session)) -> dict:
    """
    Remove the row and move the file out of the drop folder.

    Deleting the row alone is not enough: the file would still be on disk and
    the next reconcile would recreate the asset. Moving to `.trash/` removes it
    from the frame while keeping the only copy of the picture recoverable.
    """
    row = await _owned_photo(session, principal.household_id, photo_id)

    # Shared with the frame's `mark_as_destroyed`, which used to skip this step
    # and leave the file behind.
    name = trash_asset(row.asset_url)

    await session.delete(row)
    await session.commit()
    return {"deleted": photo_id, "trashed": name or None}


# ---------------------------------------------------------------------------
# albums
# ---------------------------------------------------------------------------

class AlbumCreate(BaseModel):
    title: str = Field(min_length=1, max_length=160)


class AlbumUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=160)
    exclude_from_slideshow: Optional[bool] = None
    position: Optional[int] = None


@router.get("/albums", response_model=list[AlbumOut])
async def list_albums(principal: WebPrincipal = Depends(current_household),
                      session: AsyncSession = Depends(get_session)) -> list[dict]:
    await ensure_default_album(session, principal.household_id)
    rows = (await session.execute(
        select(Album).where(Album.household_id == principal.household_id)
        .order_by(Album.position, Album.id)
    )).scalars().all()
    photos = (await session.execute(
        select(Message).where(Message.household_id == principal.household_id,
                              Message.destroyed == False)  # noqa: E712
    )).scalars().all()

    def count(album_id: int) -> int:
        return sum(1 for p in photos
                   if str(album_id) in (p.album_ids or "").split(","))

    return [album_json(a, count(a.id)) for a in rows]


@router.post("/albums", status_code=201, response_model=AlbumOut)
async def create_album(body: AlbumCreate,
                       principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                       session: AsyncSession = Depends(get_session)) -> dict:
    position = (await session.execute(
        select(func.coalesce(func.max(Album.position), -1) + 1)
        .where(Album.household_id == principal.household_id)
    )).scalar_one()
    row = Album(household_id=principal.household_id, title=body.title.strip(),
                kind="custom", position=position)
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return album_json(row, 0)


@router.patch("/albums/{album_id}", response_model=AlbumOut)
async def update_album(album_id: int, body: AlbumUpdate,
                       principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                       session: AsyncSession = Depends(get_session)) -> dict:
    row = await _owned_album(session, principal.household_id, album_id)
    for key, value in body.model_dump(exclude_unset=True, exclude_none=True).items():
        setattr(row, key, value)
    await session.commit()
    await session.refresh(row)
    return album_json(row, 0)


@router.delete("/albums/{album_id}", response_model=DeletedOut)
async def delete_album(album_id: int,
                       principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                       session: AsyncSession = Depends(get_session)) -> dict:
    """
    Delete an album, keeping its photos.

    Membership is a comma-separated field on the message, so the album id is
    stripped from every photo that carried it. Photos left in no album are
    still in the library — losing pictures because a folder was deleted would
    be the worst possible reading of "delete album".
    """
    row = await _owned_album(session, principal.household_id, album_id)

    remaining = (await session.execute(
        select(func.count()).select_from(Album)
        .where(Album.household_id == principal.household_id)
    )).scalar_one()
    if remaining <= 1:
        raise WebError(409, "The last album cannot be deleted.")

    for photo in (await session.execute(
        select(Message).where(Message.household_id == principal.household_id)
    )).scalars().all():
        ids = [a for a in (photo.album_ids or "").split(",")
               if a.strip() and a.strip() != str(album_id)]
        photo.album_ids = ",".join(ids)

    await session.delete(row)
    await session.commit()
    return {"deleted": album_id}
