"""
Serving profile pictures.

Sibling of `photos.py`'s `/media/{name}`, and unauthenticated for the same
reason: the device renders `avatar_url` as a plain image URL with no
credentials, exactly as it does slideshow assets. Uploading is the web app's
job (`webapi/profiles.py`); this only hands the bytes back.
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from ..config import settings

router = APIRouter()

#: Content types we state ourselves rather than ask `mimetypes` for.
#:
#: `mimetypes` reads the host's own table, and a slim container image does not
#: carry one — `.webp` came back as `application/octet-stream` on the CI runner
#: while resolving correctly on a developer's Mac. That is not cosmetic here:
#: the device fetches a celebration with an image loader, and an image loader
#: is entitled to believe the Content-Type it is given.
_MEDIA_TYPES = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
}


def _media_type(path: Path) -> str:
    return (_MEDIA_TYPES.get(path.suffix.lower())
            or mimetypes.guess_type(path.name)[0]
            or "application/octet-stream")


def avatar_root() -> Path:
    return Path(settings.avatar_dir).expanduser()


@router.get("/avatars/{name}", include_in_schema=False)
async def avatar(name: str):
    root = avatar_root().resolve()
    try:
        path = (root / name).resolve()
        path.relative_to(root)                      # rejects .. traversal
    except (ValueError, OSError):
        raise HTTPException(404, detail={"errors": ["No such avatar."]})
    if not path.is_file():
        raise HTTPException(404, detail={"errors": ["No such avatar."]})
    return FileResponse(path, media_type=_media_type(path))


def animation_root() -> Path:
    return Path(settings.animation_dir).expanduser()


@router.get("/animations/{name}", include_in_schema=False)
async def animation(name: str):
    """
    A premium reward-celebration frame, fetched by the device's image loader.

    Unauthenticated for the same reason as `/avatars/{name}`: the device pulls
    `asset_url` with a plain image request. Kept on its own path and its own
    directory so that an avatar upload can never land here and a celebration
    can never be served as somebody's face.
    """
    root = animation_root().resolve()
    try:
        path = (root / name).resolve()
        path.relative_to(root)                      # rejects .. traversal
    except (ValueError, OSError):
        raise HTTPException(404, detail={"errors": ["No such animation."]})
    if not path.is_file():
        raise HTTPException(404, detail={"errors": ["No such animation."]})
    return FileResponse(path, media_type=_media_type(path))
