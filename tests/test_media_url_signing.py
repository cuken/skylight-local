"""
Media URLs are capability URLs.

`GET /media/...` takes no credentials and cannot be made to: the slideshow
fetches these as plain image URLs, exactly as it does from Skylight's CDN, and
the device has nowhere to hang a bearer token. So the URL itself is the
capability, and everything here is about that being true and staying true.

The hole this closes was real, not theoretical. Until 2026-08-22 the path was
`/media/` plus the filename as dropped, which made the drop folder's own names
the access-control list. Phones name photos `IMG_4517.jpeg` -- a four-digit
space, against an endpoint with no throttling in front of it. Sweeping a
sixty-number range found two of this household's four photos in three seconds,
with EXIF GPS intact.
"""
from __future__ import annotations

import sqlite3

import pytest

from skylight_local import assets
from skylight_local.config import settings


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch, tmp_path):
    """A known key, so signatures are reproducible inside a test."""
    monkeypatch.setattr(settings, "media_url_key", "test-key-not-a-secret")
    monkeypatch.setattr(assets, "_key_cache", None)
    yield
    monkeypatch.setattr(assets, "_key_cache", None)


def test_the_signature_is_stable_for_a_name():
    """
    The same file must always get the same URL.

    Not cosmetic: `sync_media` reconciles the drop folder against the messages
    table by `asset_url`, so a signature that varied per call would make every
    photo look new on every poll.
    """
    assert assets.media_signature("beach.png") == assets.media_signature("beach.png")
    assert assets.media_path("beach.png") == "/media/%s/beach.png" % (
        assets.media_signature("beach.png"),)


def test_different_names_get_different_signatures():
    assert assets.media_signature("a.png") != assets.media_signature("b.png")


def test_the_signature_covers_the_whole_path():
    """
    A sub-folder is part of what is signed.

    Otherwise `disney/castle.png` and `castle.png` would share a signature, and
    one valid URL would unlock the other name.
    """
    assert assets.media_signature("disney/castle.png") != \
        assets.media_signature("castle.png")


def test_a_signature_from_another_key_does_not_verify(monkeypatch):
    mine = assets.media_signature("beach.png")
    monkeypatch.setattr(settings, "media_url_key", "a-different-key")
    monkeypatch.setattr(assets, "_key_cache", None)
    assert not assets.media_signature_ok(mine, "beach.png")


def test_unsign_accepts_both_forms():
    """
    `unsign_media` has to read old rows as well as new ones.

    The start-up migration depends on it: it reads whatever is in the table and
    writes back the signed form, which only works if the unsigned form still
    parses. It is also what makes that migration idempotent.
    """
    signed = f"{settings.asset_base}{assets.media_path('beach.png')}"
    assert assets.unsign_media(signed) == "beach.png"
    assert assets.unsign_media(f"{settings.asset_base}/media/beach.png") == "beach.png"
    assert assets.unsign_media(
        f"{settings.asset_base}{assets.media_path('disney/castle.png')}"
    ) == "disney/castle.png"


def test_a_name_that_merely_looks_signed_is_not_mistaken_for_one():
    """
    A file genuinely called `<16 chars>/thing.png` must not be misread.

    `unsign_media` only strips the first segment when it *verifies*, so a
    coincidence of length cannot silently rename an asset.
    """
    name = "abcdefghijklmnop/thing.png"          # 16-char first segment
    assert assets.unsign_media(f"{settings.asset_base}/media/{name}") == name


def test_startup_signs_urls_written_before_this_existed(tmp_path, monkeypatch):
    """
    The migration rewrites rows in place.

    Without it, shipping the signed route would 404 every photo already in the
    database -- which is the frame's whole slideshow.
    """
    from sqlalchemy import create_engine, text
    from skylight_local.db import _sign_media_urls
    from skylight_local.models import Base

    path = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{path}", future=True)
    Base.metadata.create_all(engine)
    cols = ("id, household_id, asset_url, asset_type, destroyed, liked, "
            "created_at")
    with engine.begin() as conn:
        conn.execute(text(
            f"INSERT INTO messages ({cols}) VALUES "
            "(1, 1, :u, 'photo', 0, 0, CURRENT_TIMESTAMP)"),
            {"u": f"{settings.asset_base}/media/IMG_4517.jpeg"})
        # An externally hosted asset is not ours to sign.
        conn.execute(text(
            f"INSERT INTO messages ({cols}) VALUES "
            "(2, 1, 'https://example.com/elsewhere.jpg', 'photo', 0, 0, "
            "CURRENT_TIMESTAMP)"))

    with engine.begin() as conn:
        _sign_media_urls(conn)
    rows = dict(sqlite3.connect(path).execute(
        "SELECT id, asset_url FROM messages").fetchall())

    assert rows[1] == f"{settings.asset_base}{assets.media_path('IMG_4517.jpeg')}"
    assert rows[2] == "https://example.com/elsewhere.jpg"

    # Idempotent: running it again changes nothing.
    with engine.begin() as conn:
        _sign_media_urls(conn)
    again = dict(sqlite3.connect(path).execute(
        "SELECT id, asset_url FROM messages").fetchall())
    assert again == rows


def test_a_generated_key_survives_a_restart(tmp_path, monkeypatch):
    """
    With nothing configured, the key is generated once and kept.

    A key that changed on every boot would 404 every asset the frame had
    already cached, which is the failure this fallback exists to avoid.
    """
    monkeypatch.setattr(settings, "media_url_key", "")
    monkeypatch.setattr(settings, "secret_key", "")
    monkeypatch.setattr(settings, "database_url",
                        f"sqlite+aiosqlite:///{tmp_path}/skylight.db")
    monkeypatch.setattr(assets, "_key_cache", None)
    first = assets.media_signature("beach.png")

    assert (tmp_path / "media_url.key").is_file()
    monkeypatch.setattr(assets, "_key_cache", None)          # simulate a restart
    assert assets.media_signature("beach.png") == first
