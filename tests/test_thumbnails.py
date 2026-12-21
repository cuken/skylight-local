"""
Photo thumbnails (#124).

The grid used to draw from the originals, so every tile pulled a multi-megabyte
JPEG to paint it at ~150px. These cover the two things that are easy to get
wrong and horrible to debug later: **EXIF orientation**, where a thumbnail comes
out rotated relative to the photo next to it and reads as a grid bug; and the
fallback contract, where anything that goes wrong must serve the original rather
than fail the request.
"""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from skylight_local.services import thumbnails


def signature_for(name: str) -> str:
    """The capability segment the media route now requires."""
    from skylight_local import assets
    return assets.media_signature(name)



def _write(path: Path, size=(1600, 1200), colour=(200, 60, 60), fmt="JPEG",
           exif: bytes | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", size, colour)
    if exif is not None:
        image.save(path, fmt, exif=exif)
    else:
        image.save(path, fmt)
    return path


def test_a_big_photo_gets_a_small_copy(tmp_path):
    _write(tmp_path / "big.jpg")
    made = thumbnails.ensure(tmp_path, "big.jpg", "grid")
    assert made is not None and made.is_file()
    with Image.open(made) as thumb:
        assert max(thumb.size) == thumbnails.SIZES["grid"]
    assert made.stat().st_size < (tmp_path / "big.jpg").stat().st_size


def test_the_copy_is_reused_not_remade(tmp_path):
    _write(tmp_path / "big.jpg")
    first = thumbnails.ensure(tmp_path, "big.jpg", "grid")
    stamp = first.stat().st_mtime_ns
    again = thumbnails.ensure(tmp_path, "big.jpg", "grid")
    assert again == first
    assert again.stat().st_mtime_ns == stamp, "regenerated when it should not"


def test_replacing_the_photo_replaces_the_copy(tmp_path):
    """
    `sync_media` keys on the filename, so a photo replaced in place keeps its
    row and its URL. A cache that only checked existence would serve the old
    picture forever.
    """
    original = _write(tmp_path / "big.jpg", colour=(200, 60, 60))
    made = thumbnails.ensure(tmp_path, "big.jpg", "grid")
    with Image.open(made) as t:
        was = t.convert("RGB").getpixel((10, 10))

    import os, time
    _write(original, colour=(20, 90, 200))
    os.utime(original, (time.time() + 10, time.time() + 10))

    again = thumbnails.ensure(tmp_path, "big.jpg", "grid")
    with Image.open(again) as t:
        now = t.convert("RGB").getpixel((10, 10))
    assert now != was, "served a copy of the photo that is no longer there"


def test_a_photo_already_small_is_left_alone(tmp_path):
    """Shrinking buys nothing and enlarging is worse than the original."""
    _write(tmp_path / "tiny.jpg", size=(120, 90))
    assert thumbnails.ensure(tmp_path, "tiny.jpg", "grid") is None


def test_an_unknown_size_serves_the_original(tmp_path):
    _write(tmp_path / "big.jpg")
    assert thumbnails.ensure(tmp_path, "big.jpg", "enormous") is None


def test_a_corrupt_file_never_raises(tmp_path):
    """A photo that loads slowly is a worse grid; one that 500s is broken."""
    (tmp_path / "broken.jpg").write_bytes(b"this is not a JPEG")
    assert thumbnails.ensure(tmp_path, "broken.jpg", "grid") is None


def test_a_missing_file_never_raises(tmp_path):
    assert thumbnails.ensure(tmp_path, "gone.jpg", "grid") is None


def test_a_video_is_not_opened(tmp_path):
    (tmp_path / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    assert thumbnails.ensure(tmp_path, "clip.mp4", "grid") is None


def test_a_subfolder_photo_does_not_collide(tmp_path):
    """`disney/castle.jpg` and `castle.jpg` are different photos."""
    _write(tmp_path / "castle.jpg", colour=(10, 10, 10))
    _write(tmp_path / "disney" / "castle.jpg", colour=(240, 240, 240))
    a = thumbnails.ensure(tmp_path, "castle.jpg", "grid")
    b = thumbnails.ensure(tmp_path, "disney/castle.jpg", "grid")
    assert a != b
    with Image.open(a) as ta, Image.open(b) as tb:
        assert ta.convert("RGB").getpixel((5, 5)) != tb.convert("RGB").getpixel((5, 5))


def test_the_cache_lives_in_a_dot_folder(tmp_path):
    """
    `sync_media` walks the drop folder for image suffixes. A visible folder of
    JPEGs beside the originals is a trap for whoever widens that filter next.
    """
    _write(tmp_path / "big.jpg")
    made = thumbnails.ensure(tmp_path, "big.jpg", "grid")
    assert thumbnails.CACHE_DIR.startswith(".")
    assert thumbnails.CACHE_DIR in made.parts


# ---- EXIF orientation, the one the issue calls out -------------------------

def _exif_with_orientation(value: int) -> bytes:
    image = Image.new("RGB", (10, 10))
    exif = image.getexif()
    exif[0x0112] = value          # Orientation
    return exif.tobytes()


def test_orientation_is_baked_into_the_pixels(tmp_path):
    """
    A phone writes pixels in sensor order plus a tag saying how to turn them.
    Browsers honour the tag on the original, so a thumbnail made without it is
    rotated *relative to the photo beside it* — which looks like a grid bug and
    is genuinely horrible to track down.

    Orientation 6 means "rotate 90°", so a landscape original must come out
    portrait.
    """
    _write(tmp_path / "rot.jpg", size=(1600, 1200),
           exif=_exif_with_orientation(6))
    made = thumbnails.ensure(tmp_path, "rot.jpg", "grid")
    with Image.open(made) as thumb:
        assert thumb.height > thumb.width, (
            "orientation was not applied — the thumbnail is landscape where "
            "the browser draws the original as portrait")


def test_an_upright_photo_is_not_turned(tmp_path):
    _write(tmp_path / "up.jpg", size=(1600, 1200),
           exif=_exif_with_orientation(1))
    made = thumbnails.ensure(tmp_path, "up.jpg", "grid")
    with Image.open(made) as thumb:
        assert thumb.width > thumb.height


def test_transparency_is_flattened_onto_white(tmp_path):
    """
    JPEG has no alpha and the default composite is onto *black*, which turns a
    screenshot with a transparent margin into one with a black border.
    """
    path = tmp_path / "clear.png"
    Image.new("RGBA", (1600, 1200), (255, 0, 0, 0)).save(path, "PNG")
    made = thumbnails.ensure(tmp_path, "clear.png", "grid")
    with Image.open(made) as thumb:
        assert thumb.convert("RGB").getpixel((5, 5)) == (255, 255, 255)


# ---- through the route -----------------------------------------------------

async def test_the_media_route_serves_a_small_copy(client, tmp_path, monkeypatch):
    from skylight_local.config import settings
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    _write(tmp_path / "big.jpg")

    full = await client.get(f"/media/{signature_for('big.jpg')}/big.jpg")
    small = await client.get(f"/media/{signature_for('big.jpg')}/big.jpg?size=grid")
    assert full.status_code == small.status_code == 200
    assert small.headers["content-type"] == "image/jpeg"
    assert len(small.content) < len(full.content), "no smaller than the original"


async def test_an_unknown_size_still_serves_the_photo(client, tmp_path, monkeypatch):
    """Never a 404 for a size somebody made up — that is a broken grid."""
    from skylight_local.config import settings
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    _write(tmp_path / "big.jpg")

    r = await client.get(f"/media/{signature_for('big.jpg')}/big.jpg?size=enormous")
    assert r.status_code == 200
    assert len(r.content) == (tmp_path / "big.jpg").stat().st_size


async def test_a_corrupt_photo_still_serves_something(client, tmp_path, monkeypatch):
    from skylight_local.config import settings
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    (tmp_path / "broken.jpg").write_bytes(b"not a JPEG at all")

    r = await client.get(
        f"/media/{signature_for('broken.jpg')}/broken.jpg?size=grid")
    assert r.status_code == 200
    assert r.content == b"not a JPEG at all"


@pytest.mark.parametrize("attempt", [
    "..%2F..%2Fetc%2Fpasswd",
    "../../etc/passwd",
    "....//....//etc/passwd",
])
async def test_asking_for_a_size_does_not_widen_the_path(client, tmp_path,
                                                         monkeypatch, attempt):
    """
    Adding `?size=` must not open a second way out of the drop folder.

    The guard runs on `name` before any of this, and the cache path is built
    from `name` rather than from anything else the caller sends. Asserted on
    the body rather than the status for the reason `test_photos.py` gives: the
    status differs by shape, because an encoded separator does not match
    `/media/{name}` at all and falls through to the catch-all.
    """
    from skylight_local.config import settings
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    r = await client.get(f"/media/{signature_for(attempt)}/{attempt}?size=grid")
    assert r.status_code != 200
    assert b"root:" not in r.content
