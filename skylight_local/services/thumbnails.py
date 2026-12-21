"""
Small copies of photos, made once and kept (#124).

**The problem.** The grid drew from the originals and leaned on `loading="lazy"`
to make that bearable. Every visible tile pulled a multi-megabyte JPEG to paint
it at about 150 pixels, and scrolling pulled more. Fine for hundreds of photos,
wrong for thousands — and it is the wall panel's bandwidth too, not only the
browser's.

**Generated on demand, never in a batch.** The first request for a size makes
it and every later one is a file read, so an existing library needs no
migration and no long job at startup. A cold grid pays once per photo; a warm
one pays nothing.

**EXIF orientation is applied, and that is not optional.** A phone writes the
pixels in sensor order and an `Orientation` tag saying how to turn them. Browsers
honour it for the original, so a thumbnail generated without it comes out
rotated relative to the photo beside it — which reads as a bug in the grid and
is genuinely horrible to track down later. `exif_transpose` bakes the rotation
into the pixels, after which the tag is meaningless and is dropped with the rest
of the metadata.

**Nothing here may fail a request.** Every error path returns the original
instead: a corrupt file, an unreadable format, a full disk. A photo that loads
slowly is a worse grid; a photo that 500s is a broken one.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

log = logging.getLogger("skylight_local")

#: The longest edge, in pixels, for each size the API offers.
#:
#: Two, deliberately. `grid` is drawn at ~150-200 CSS px and doubled for
#: high-density screens; `preview` is the lightbox. More variants would mean
#: more disk and more first-request misses for very little — and every size is
#: a size somebody has to decide the client should ask for.
SIZES: dict[str, int] = {"grid": 400, "preview": 1400}

#: Where the copies live: beside the originals, in a dot-folder.
#:
#: Inside `media_dir` rather than somewhere else because that directory is
#: already the mounted volume with room on it, and a cache that lands on the
#: container's writable layer is a cache that vanishes on every deploy.
#: Dot-prefixed so `sync_media`'s scan skips it — it only walks for known image
#: and video suffixes, but a folder full of JPEGs next to the drop folder is a
#: trap laid for the next person to widen that filter.
CACHE_DIR = ".thumbnails"

#: Re-encoded as JPEG whatever went in. The alternative is preserving PNG for
#: PNGs, which for a photograph means a thumbnail several times larger than the
#: JPEG of the same image — the opposite of the point.
QUALITY = 82


def cache_root(media_dir: Path) -> Path:
    return media_dir / CACHE_DIR


def cached_path(media_dir: Path, name: str, size: str) -> Path:
    """
    Where the copy for `name` at `size` lives.

    Mirrors the original's sub-path, so `disney/castle.jpg` does not collide
    with `castle.jpg`, and `.jpg` is appended rather than substituted so
    `a.png` and `a.jpg` stay distinct.
    """
    return cache_root(media_dir) / size / (name + ".jpg")


def _is_stale(thumb: Path, original: Path) -> bool:
    """
    True when the copy is missing or older than what it was made from.

    Compared by mtime rather than trusted blindly: `sync_media` keys on the
    filename, so replacing a photo in place keeps its row and its URL, and a
    cache that only checked existence would serve the old picture forever.
    """
    try:
        return thumb.stat().st_mtime < original.stat().st_mtime
    except FileNotFoundError:
        return True


def ensure(media_dir: Path, name: str, size: str) -> Optional[Path]:
    """
    The cached copy for `name`, making it if needed.

    Returns `None` to mean "serve the original", which is the answer for every
    case where a smaller file is not available or not worth it: an unknown
    size, a video, an image already smaller than the target, or any failure at
    all. Callers do not handle errors from this because it does not raise.
    """
    longest = SIZES.get(size)
    if longest is None:
        return None

    original = media_dir / name
    thumb = cached_path(media_dir, name, size)
    if not _is_stale(thumb, original):
        return thumb

    try:
        from PIL import Image, ImageOps
    except ImportError:                              # pragma: no cover
        log.warning("thumbnails: Pillow is unavailable")
        return None

    try:
        with Image.open(original) as image:
            # Already smaller than we would make it: shrinking buys nothing and
            # enlarging is strictly worse than the file we already have.
            if max(image.size) <= longest:
                return None

            image = ImageOps.exif_transpose(image)
            image.thumbnail((longest, longest), Image.LANCZOS)
            # Flattened onto white: a JPEG has no alpha, and the default is to
            # composite transparency onto black, which turns a PNG screenshot
            # with a transparent margin into a photo with a black border.
            if image.mode in ("RGBA", "LA", "P"):
                image = image.convert("RGBA")
                flat = Image.new("RGB", image.size, (255, 255, 255))
                flat.paste(image, mask=image.split()[-1])
                image = flat
            elif image.mode != "RGB":
                image = image.convert("RGB")

            thumb.parent.mkdir(parents=True, exist_ok=True)
            # Written beside the target and renamed, because two requests for a
            # cold thumbnail race: `os.replace` is atomic, so a reader sees
            # either the old file or a complete new one, never a half-written
            # JPEG. The loser of the race rewrites identical bytes, which costs
            # nothing worth avoiding.
            temp = thumb.with_suffix(f".jpg.{os.getpid()}.tmp")
            image.save(temp, "JPEG", quality=QUALITY, optimize=True)
            os.replace(temp, thumb)
            return thumb
    except Exception as exc:                         # noqa: BLE001 — see above
        log.info("thumbnails: %s at %s failed: %s: %s",
                 name, size, type(exc).__name__, exc)
        return None
