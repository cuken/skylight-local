"""
Photos — albums, media files, and the drop-folder ingest.

The delivery channel is `GET /hq/messages`, not a photos endpoint: in Skylight's
model a *message* IS a photo. `FrameService` makes that explicit — `likeAsset`
and `markAsDestroyed` are `hq/messages/{id}/like` and
`hq/messages/{id}/mark_as_destroyed`. That is also why the frame polls
`/hq/messages` forever: it is waiting for someone to send it a picture.

Upstream's photos live in object storage behind a CDN. Here they are files on
disk: drop images into `settings.media_dir` and `sync_media()` turns each one
into a `Message` row whose `asset_url` points back at `GET /media/{name}`.

The device must be able to *resolve* that URL, so it is built from
`settings.asset_base`, which defaults to the hostname the proxy already
rewrites to us rather than a LAN address that would need separate routing.
"""

from __future__ import annotations

import logging

import datetime as dt
import mimetypes
import os
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import assets, refresh
from ..auth import current_frame
from ..config import settings
from ..services import thumbnails
from ..db import get_session, sessionmaker
from ..jsonapi import document, resource
from ..models import Album, Frame, Household, Message
from ..reqbody import parse_body as _body

router = APIRouter()

log = logging.getLogger("skylight_local")

# What the device will actually render. HEIC is listed by the client but is not
# decodable by every build, so it is accepted and left to the device.
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic", ".heif"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v"}


#: A sub-folder of the drop folder whose contents become the *cinematic
#: screensaver* album rather than ordinary photos (#192).
#:
#: A folder rather than a flag on each asset, because the thing being expressed
#: is "these pictures are a set", and a folder is how a person says that to a
#: file server. Drop artwork in `media_dir/disney/` and the frame shows it as
#: its screensaver when the add-on is on; take the folder away and the feature
#: goes quiet with no rows to clean up.
DISNEY_SUBDIR = "disney"

#: The album `kind` the client looks for. Not ours to choose: `AlbumsFacade`
#: walks `GET /hq/frames/{name}/albums`, takes the first whose
#: `attributes.kind` equals this exact string, and hands its id to
#: `SetCalendarScreensaverAlbumIdUseCase`. Read out of the decompiled client,
#: which is the only place it is written down.
DISNEY_ALBUM_KIND = "disney"


def media_root() -> Path:
    return Path(settings.media_dir).expanduser()


def trash_root() -> Path:
    """
    Where a deleted picture goes.

    A subdirectory of the drop folder rather than a sibling, so a single
    bind-mount still holds everything, and `sync_media` cannot see it: that
    function only iterates `p.is_file()` over `media_dir`, so a directory is
    invisible to it.
    """
    return media_root() / ".trash"


def trash_asset(asset_url: Optional[str]) -> Optional[str]:
    """
    Move the file behind `asset_url` out of the drop folder.

    Deleting a photo has to move the file, not just the row. Leave the file
    where it is and the drop folder and the app disagree forever: `sync_media`
    reconciles on `asset_url`, sees a row it already knows, and skips it -- so
    the picture is neither shown nor re-ingested nor visible as deleted. It is
    simply gone with no evidence anywhere that anything happened. That is how
    23 of this household's 25 photos sat on disk for two weeks after the frame
    deleted them (found 2026-08-21).

    Returns the media-relative name it moved, or None if there was no file to
    move. Never raises: a delete that cannot tidy up is still a delete, and the
    row is the thing the clients read.
    """
    # `unsign_media` rather than a bare prefix strip: the URL now carries a
    # capability segment (`/media/{sig}/{name}`), and taking that for part of
    # the filename would look on disk for a file that is not there and quietly
    # decline to move anything.
    name = assets.unsign_media(asset_url or "")
    if not name:
        return None
    try:
        resolved = (media_root() / unquote(name)).resolve()
        resolved.relative_to(media_root().resolve())          # refuse traversal
        if not resolved.is_file():
            return None
        trash = trash_root()
        trash.mkdir(parents=True, exist_ok=True)
        # Keep the sub-folder in the name: `disney/castle.jpg` and a top-level
        # `castle.jpg` would otherwise collide and the second would win.
        resolved.replace(trash / name.replace("/", "__"))
    except (ValueError, OSError):
        log.exception("media: could not move %s aside", name)
        return None
    return name


def asset_url_for(name: str) -> str:
    """
    The URL for an asset, where `name` may contain a sub-folder.

    `safe="/"` so `disney/castle.jpg` stays one path and does not arrive as
    `disney%2Fcastle.jpg`, which the media route would not resolve.

    The path carries a capability segment -- see `assets.media_path`. It is a
    keyed MAC of `name`, so this stays a pure function of the filename and
    `sync_media` can go on reconciling by URL.
    """
    signed = assets.media_path(name)                  # /media/{sig}/{name}
    sig, _, rest = signed.removeprefix("/media/").partition("/")
    return f"{settings.asset_base}/media/{sig}/{quote(rest, safe='/')}"


def _asset_type(path: Path) -> str:
    return "video" if path.suffix.lower() in VIDEO_SUFFIXES else "photo"


async def sync_media(session: AsyncSession, household_id: int) -> list[Message]:
    """
    Reconcile the drop folder with the `messages` table.

    New files become assets; files that disappear have their rows dropped so the
    slideshow stops asking for a 404. Idempotent, so it is safe to run on every
    boot and from the refresh endpoint.
    """
    root = media_root()
    if not root.is_dir():
        return []

    def usable(p: Path) -> bool:
        # Hidden files are never photos, and a suffix check alone does not
        # exclude them: macOS AppleDouble sidecars are named `._IMG_1234.jpeg`,
        # so they carry a real image suffix and sail straight through. This bit
        # on 2026-08-08 — copying the library to the server with `tar` from a Mac
        # brought 25 of them along, ingest took them for photos, and the frame
        # showed 50 assets of which half were 4KB resource forks. `ls` hides
        # them too, so the drop folder looked correct the whole time.
        #
        # Same guard covers .DS_Store, Synology's @eaDir sidecars, and partial
        # uploads from clients that write `.name.ext` then rename.
        return (p.is_file() and not p.name.startswith(".")
                and p.suffix.lower() in (IMAGE_SUFFIXES | VIDEO_SUFFIXES))

    #: asset name -> file. The name carries the sub-folder for screensaver
    #: artwork (`disney/castle.jpg`), which is what routes it to its album and
    #: what the media route resolves.
    on_disk: dict[str, Path] = {
        p.name: p for p in sorted(root.iterdir()) if usable(p)
    }
    disney_dir = root / DISNEY_SUBDIR
    if disney_dir.is_dir():
        on_disk.update({
            f"{DISNEY_SUBDIR}/{p.name}": p
            for p in sorted(disney_dir.iterdir()) if usable(p)
        })

    rows = (await session.execute(
        select(Message).where(Message.household_id == household_id)
    )).scalars().all()
    known = {r.asset_url: r for r in rows}

    album = (await session.execute(
        select(Album)
        .where(Album.household_id == household_id,
               Album.kind != DISNEY_ALBUM_KIND)
        .order_by(Album.position, Album.id)
    )).scalars().first()
    disney_album = (
        await ensure_disney_album(session, household_id)
        if any(n.startswith(f"{DISNEY_SUBDIR}/") for n in on_disk) else None
    )

    created: list[Message] = []
    for name, path in on_disk.items():
        url = asset_url_for(name)
        if url in known:
            continue
        stat = path.stat()
        home = (disney_album if name.startswith(f"{DISNEY_SUBDIR}/") else album)
        m = Message(
            household_id=household_id,
            asset_url=url,
            asset_type=_asset_type(path),
            caption="",
            from_email="photos@localhost",
            album_ids=str(home.id) if home else "",
            created_at=dt.datetime.fromtimestamp(stat.st_mtime, dt.timezone.utc),
        )
        session.add(m)
        created.append(m)

    live = {asset_url_for(n) for n in on_disk}
    for url, row in known.items():
        if url not in live:
            await session.delete(row)

    if created or len(known) != len(live):
        await session.commit()
        # Tell the frames, which nothing did until now.
        #
        # `refresh.py` has carried `albums_changed` since it was confirmed
        # against a real device, and no caller ever sent it: photos appeared in
        # the drop folder, the API served them correctly, and the wall carried
        # on showing yesterday's set until the app happened to poll. Dropping
        # sixteen screensavers in and watching nothing happen is how that got
        # noticed — the endpoint was right and the picture was stale, which is
        # the most confusing pair of facts a feature can present.
        #
        # **Both statuses.** The album comes from `/hq/frames/{name}/albums`
        # and its pictures come from `/hq/messages`, so `ALBUMS` alone puts an
        # album on the wall with nothing inside it — observed exactly that way.
        #
        # Fired only when something actually changed, and `changed()` debounces
        # and never blocks, so an album poll that finds nothing new is silent
        # and a bulk import of forty photos is one delivery per status.
        await refresh.changed(refresh.MESSAGES, refresh.ALBUMS)
    for m in created:
        await session.refresh(m)
    return created


async def ensure_disney_album(session: AsyncSession, household_id: int) -> Album:
    """
    The album the frame adopts as its cinematic screensaver.

    Created only when there is artwork to put in it — see `_albums_document`
    for why an empty one is worse than none.

    The exclusion flag is **reconciled, not just set at creation**. A row made
    before that rule existed would otherwise keep the old value for ever, which
    is the usual way a fix ships and then does nothing on the one installation
    that already had the feature. The title is left alone once created: it is
    the household's to rename, and only the flag is load-bearing.
    """
    album = (await session.execute(
        select(Album).where(Album.household_id == household_id,
                            Album.kind == DISNEY_ALBUM_KIND)
    )).scalars().first()
    if album is not None and not album.exclude_from_slideshow:
        album.exclude_from_slideshow = True
        await session.commit()
        await session.refresh(album)
    if album is None:
        album = Album(household_id=household_id, title="Premium Screensavers",
                      kind=DISNEY_ALBUM_KIND, position=100,
                      # Upstream serves this album with `exclude_from_slideshow:
                      # true`, and the reason is visible the moment it is false:
                      # the artwork joins the ordinary photo rotation, so a
                      # family slideshow starts dealing screensaver frames
                      # between pictures of the children. It is the
                      # *screensaver* source, which the client selects by
                      # `kind` and not by browsing.
                      exclude_from_slideshow=True)
        session.add(album)
        await session.commit()
        await session.refresh(album)
    return album


async def ensure_default_album(session: AsyncSession, household_id: int) -> Album:
    album = (await session.execute(
        select(Album)
        .where(Album.household_id == household_id,
               # The screensaver album is never the default: it exists to be
               # picked out by `kind`, and letting it become "the first album"
               # would put the artwork in the ordinary photo slideshow.
               Album.kind != DISNEY_ALBUM_KIND)
        .order_by(Album.position, Album.id)
    )).scalars().first()
    if album is None:
        album = Album(household_id=household_id, title="Photos", kind="custom",
                      position=0)
        session.add(album)
        await session.commit()
        await session.refresh(album)
    return album


async def sync_all_households() -> int:
    """Boot-time ingest. Returns the number of new assets found."""
    if not media_root().is_dir():
        return 0
    total = 0
    async with sessionmaker()() as session:
        ids = (await session.execute(select(Household.id))).scalars().all()
        for hid in ids:
            await ensure_default_album(session, hid)
            total += len(await sync_media(session, hid))
    return total


# --------------------------------------------------------------------------
# media files
# --------------------------------------------------------------------------

@router.get("/media/{sig}/{name:path}", include_in_schema=False)
async def media(sig: str, name: str, size: Optional[str] = None):
    """
    Serve a photo.

    Still unauthenticated, and still for the original reason: the slideshow
    fetches these as plain image URLs and upstream serves them from a CDN with
    no device credentials, so there is nowhere to put a bearer token.

    What changed is that the URL now has to be *unguessable*, because it is the
    only thing standing between the public internet and the household's photo
    library. `sig` is a keyed MAC of `name` (`assets.media_signature`), checked
    in constant time below. Before it existed the URL was `/media/` plus the
    filename as dropped -- and phones name photos `IMG_4517.jpeg`, a four-digit
    space that sweeps in about eight minutes against an endpoint with no
    throttling. Two of this household's four photos fell out of a sixty-number
    range on the first try, EXIF GPS and all (2026-08-22).

    A bad signature is a **404, not a 403**: telling a caller that a name exists
    but is not correctly signed hands back exactly the enumeration oracle this
    is here to remove.

    `{name:path}` rather than a single segment, so screensaver artwork in
    `media_dir/disney/` is reachable. The confinement below is unchanged and is
    what makes that safe: the name is resolved and then required to be inside
    the root, which rejects `..` however it is spelled or encoded.
    """
    if not assets.media_signature_ok(sig, unquote(name)):
        raise HTTPException(404, detail={"errors": ["No such asset."]})
    root = media_root().resolve()
    try:
        path = (root / name).resolve()
        path.relative_to(root)                      # rejects .. traversal
    except (ValueError, OSError):
        raise HTTPException(404, detail={"errors": ["No such asset."]})
    if not path.is_file():
        raise HTTPException(404, detail={"errors": ["No such asset."]})

    # `?size=grid` asks for a small copy (#124). Falling back to the original
    # on *every* failure is the whole contract: an unknown size, a video, a
    # photo already smaller than the target, a corrupt file. A slow grid is
    # worse than a fast one; a grid that 500s is broken.
    #
    # Resolved after the traversal check, and from `name` rather than from
    # anything the caller sends, so the cache cannot be steered outside the
    # media root either.
    if size:
        small = thumbnails.ensure(root, name, size)
        if small is not None:
            return FileResponse(small, media_type="image/jpeg")

    kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=kind)


# --------------------------------------------------------------------------
# albums
# --------------------------------------------------------------------------

def album_resource(a: Album, photos: int, videos: int,
                   thumbnails: list[str]) -> dict:
    """
    `AlbumsResponse` attributes: title (required, non-null), then thumbnails,
    photos_count, videos_count, kind and exclude_from_slideshow.
    """
    return resource("album", a.id, {
        "title": a.title or "",
        "thumbnails": thumbnails,
        "photos_count": photos,
        "videos_count": videos,
        "kind": a.kind or "custom",
        "exclude_from_slideshow": bool(a.exclude_from_slideshow),
    })


def _guard(frame: Frame, name: str) -> None:
    """
    Advisory, like `frames.py` and `lists.py`. See the long note on the first of
    those: a device caches its name at bind time, so raising here made a rename
    permanently 404 the albums on a device with no way to learn the new name.
    """
    if frame.name != name:
        log.info("frame %s addressed itself as %r; using the token's frame",
                 frame.name, name)


async def _albums_document(session: AsyncSession, frame: Frame) -> dict:
    await ensure_default_album(session, frame.household_id)
    await sync_media(session, frame.household_id)

    albums = (await session.execute(
        select(Album)
        .where(Album.household_id == frame.household_id)
        .order_by(Album.position, Album.id)
    )).scalars().all()
    assets = (await session.execute(
        select(Message).where(Message.household_id == frame.household_id,
                              Message.destroyed == False)  # noqa: E712
        .order_by(Message.created_at.desc())
    )).scalars().all()

    household = await session.get(Household, frame.household_id)
    screensaver_on = bool(household and household.disney_screensaver)

    data = []
    for a in albums:
        mine = [m for m in assets
                if str(a.id) in (m.album_ids or "").split(",")]
        if a.kind == DISNEY_ALBUM_KIND and not (screensaver_on and mine):
            # Withheld on purpose, and both halves matter. The client adopts
            # the *first* album of this kind as its screensaver outright, so an
            # empty one replaces the family's photos with a blank screen — a
            # worse outcome than the feature simply not being on. And offering
            # it while the household has the add-on off would turn a setting
            # they did not enable into the thing on their wall.
            continue
        data.append(album_resource(
            a,
            photos=sum(1 for m in mine if m.asset_type != "video"),
            videos=sum(1 for m in mine if m.asset_type == "video"),
            thumbnails=[m.asset_url for m in mine[:4] if m.asset_url],
        ))
    return document(data)


@router.get("/hq/frames/{name}/albums")
async def list_albums(name: str, frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    _guard(frame, name)
    return await _albums_document(session, frame)


@router.patch("/hq/frames/{name}/albums/{album_id}")
@router.put("/hq/frames/{name}/albums/{album_id}")
async def update_album(name: str, album_id: int, request: Request,
                       frame: Frame = Depends(current_frame),
                       session: AsyncSession = Depends(get_session)):
    """`UpdateAlbumRequest` carries exactly one field: exclude_from_slideshow."""
    _guard(frame, name)
    album = await session.get(Album, album_id)
    if album is None or album.household_id != frame.household_id:
        raise HTTPException(404, detail={"errors": ["Unknown album."]})
    body = await _body(request)
    if "exclude_from_slideshow" in body:
        album.exclude_from_slideshow = bool(body["exclude_from_slideshow"])
    await session.commit()
    return await _albums_document(session, frame)


# --------------------------------------------------------------------------
# per-asset actions
# --------------------------------------------------------------------------

async def _owned_message(mid: int, frame: Frame,
                         session: AsyncSession) -> Optional[Message]:
    msg = await session.get(Message, mid)
    if msg is None or msg.household_id != frame.household_id:
        return None
    return msg


@router.post("/hq/messages/{mid}/like")
async def like_asset(mid: int, frame: Frame = Depends(current_frame),
                     session: AsyncSession = Depends(get_session)):
    msg = await _owned_message(mid, frame, session)
    if msg is not None:
        msg.liked = True
        await session.commit()
    return document(None)


@router.delete("/hq/messages/{mid}/like")
async def unlike_asset(mid: int, frame: Frame = Depends(current_frame),
                       session: AsyncSession = Depends(get_session)):
    msg = await _owned_message(mid, frame, session)
    if msg is not None:
        msg.liked = False
        await session.commit()
    return document(None)


# --------------------------------------------------------------------------
# local convenience
# --------------------------------------------------------------------------

@router.post("/admin/media/refresh", include_in_schema=False)
async def refresh_media(frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    """Re-scan the drop folder now instead of waiting for the next album poll."""
    await ensure_default_album(session, frame.household_id)
    created = await sync_media(session, frame.household_id)
    total = (await session.execute(
        select(Message).where(Message.household_id == frame.household_id)
    )).scalars().all()
    return {"added": len(created), "assets": len(total),
            "media_dir": str(media_root())}
