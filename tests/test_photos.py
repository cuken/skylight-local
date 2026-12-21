"""
Photos: the drop folder, media serving, albums, and assets on /hq/messages.

A photo IS a message upstream -- FrameService exposes `likeAsset` and
`markAsDestroyed` as `hq/messages/{id}/like` and `.../mark_as_destroyed` -- so
the slideshow is fed by GET /hq/messages, not by a photos endpoint.
"""

import pytest

from skylight_local.config import settings

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d494844520000000100000001080600000"
    "01f15c4890000000a49444154789c6360000002000100" "05fe02fea7"
    "35819b0000000049454e44ae426082")


def signature_for(name: str) -> str:
    """The capability segment the media route now requires."""
    from skylight_local import assets
    return assets.media_signature(name)


def media_path_of(url: str) -> str:
    """The `/media/...` part of an absolute asset URL."""
    return url[url.index("/media/"):]


@pytest.fixture
def media_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    monkeypatch.setattr(settings, "asset_base", "https://app.ourskylight.com")
    return tmp_path


def drop(media_dir, name="beach.png"):
    p = media_dir / name
    p.write_bytes(PNG)
    return p


async def test_dropped_file_becomes_a_slideshow_asset(client, bound, media_dir):
    name, _t, hdr = bound
    drop(media_dir)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)   # triggers ingest

    doc = (await client.get("/hq/messages", headers=hdr)).json()
    assert len(doc["data"]) == 1
    a = doc["data"][0]["attributes"]
    # The name is still the tail; a capability segment sits in front of it.
    assert a["asset_url"].endswith("/beach.png")
    assert media_path_of(a["asset_url"]) == "/media/%s/beach.png" % (
        signature_for("beach.png"),)
    assert a["asset_type"] == "photo"


async def test_every_asset_carries_the_required_item_meta(client, bound, media_dir):
    """
    FrameMessagesResponse$Data.meta is REQUIRED and holds a required
    `sync_token` -- the device echoes it to /messages/{id}/acknowledge. Omitting
    it fails the whole response; latent until photos existed.
    """
    _n, _t, hdr = bound
    drop(media_dir)
    await client.get(f"/hq/frames/{_n}/albums", headers=hdr)
    for item in (await client.get("/hq/messages", headers=hdr)).json()["data"]:
        assert item["meta"]["sync_token"], "each asset needs meta.sync_token"


async def test_non_nullable_attributes_are_never_null(client, bound, media_dir):
    """asset_type/asset_url/from_email are bare (non-nullable) on the client."""
    _n, _t, hdr = bound
    drop(media_dir)
    await client.get(f"/hq/frames/{_n}/albums", headers=hdr)
    a = (await client.get("/hq/messages", headers=hdr)).json()["data"][0]["attributes"]
    for key in ("asset_type", "asset_url", "from_email", "caption", "created_at"):
        assert a[key] is not None, f"{key} must never be null"


async def test_media_is_served_and_unauthenticated(client, bound, media_dir):
    """The slideshow fetches these as plain image URLs, with no credentials."""
    name, _t, hdr = bound
    drop(media_dir)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    signed = f"/media/{signature_for('beach.png')}/beach.png"
    r = await client.get(signed)                      # deliberately no headers
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content == PNG


async def test_the_unsigned_media_path_is_gone(client, bound, media_dir):
    """
    The filename alone must not fetch a photo.

    This endpoint takes no credentials -- it cannot, the slideshow has nowhere
    to put them -- so the URL is the capability. While the path was `/media/`
    plus the filename as dropped, the drop folder's own names were the whole
    access-control list, and phones name photos `IMG_4517.jpeg`: a four-digit
    space, unthrottled, about eight minutes to sweep. Fine on the LAN, the
    entire library once published.
    """
    name, _t, hdr = bound
    drop(media_dir)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    r = await client.get("/media/beach.png")
    assert r.status_code != 200
    assert r.content != PNG


async def test_a_wrong_signature_is_indistinguishable_from_a_missing_file(
        client, bound, media_dir):
    """
    A bad signature answers 404, the same as a name that is not there.

    Anything else is an enumeration oracle: a 403 on a real name and a 404 on a
    made-up one tells an attacker the filename was right and only the signature
    was wrong, which is most of what the signature was hiding.
    """
    name, _t, hdr = bound
    drop(media_dir)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    wrong = await client.get("/media/%s/beach.png" % ("a" * 16))
    absent = await client.get("/media/%s/nosuchfile.png" % ("a" * 16))
    assert wrong.status_code == absent.status_code == 404
    assert wrong.json() == absent.json()


@pytest.mark.parametrize("attempt", [
    "..%2F..%2Fetc%2Fpasswd",     # encoded separators: never matches the route
    "../../etc/passwd",           # literal: normalised, then confined
    "....//....//etc/passwd",
])
async def test_media_path_cannot_escape_the_drop_folder(client, media_dir, attempt):
    """
    The property that matters is that nothing outside the drop folder is ever
    served. The status differs by shape -- an encoded separator does not match
    `/media/{name}` at all and falls through to the catch-all -- so assert on
    the body, not the code.
    """
    r = await client.get(f"/media/{signature_for(attempt)}/{attempt}")
    assert r.status_code != 200
    assert b"root:" not in r.content


async def test_removing_a_file_removes_the_asset(client, bound, media_dir):
    """Otherwise the slideshow keeps requesting a 404 forever."""
    name, _t, hdr = bound
    p = drop(media_dir)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    assert len((await client.get("/hq/messages", headers=hdr)).json()["data"]) == 1

    p.unlink()
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    assert (await client.get("/hq/messages", headers=hdr)).json()["data"] == []


async def test_album_counts_and_thumbnails(client, bound, media_dir):
    name, _t, hdr = bound
    drop(media_dir, "a.png"); drop(media_dir, "b.png")
    doc = (await client.get(f"/hq/frames/{name}/albums", headers=hdr)).json()
    attrs = doc["data"][0]["attributes"]
    assert attrs["photos_count"] == 2
    assert attrs["videos_count"] == 0
    assert len(attrs["thumbnails"]) == 2
    assert attrs["exclude_from_slideshow"] is False


async def test_excluding_an_album_hides_its_photos(client, bound, media_dir):
    """`UpdateAlbumRequest` carries exactly one field: exclude_from_slideshow."""
    name, _t, hdr = bound
    drop(media_dir)
    doc = (await client.get(f"/hq/frames/{name}/albums", headers=hdr)).json()
    aid = doc["data"][0]["id"]

    r = await client.patch(f"/hq/frames/{name}/albums/{aid}", headers=hdr,
                           json={"exclude_from_slideshow": True})
    assert r.status_code == 200
    assert r.json()["data"][0]["attributes"]["exclude_from_slideshow"] is True
    assert (await client.get("/hq/messages", headers=hdr)).json()["data"] == []


async def test_like_and_unlike(client, bound, media_dir):
    name, _t, hdr = bound
    drop(media_dir)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    mid = (await client.get("/hq/messages", headers=hdr)).json()["data"][0]["id"]
    assert (await client.post(f"/hq/messages/{mid}/like", headers=hdr)).status_code == 200
    assert (await client.delete(f"/hq/messages/{mid}/like", headers=hdr)).status_code == 200


async def test_destroyed_assets_leave_the_slideshow(client, bound, media_dir):
    name, _t, hdr = bound
    drop(media_dir)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    mid = (await client.get("/hq/messages", headers=hdr)).json()["data"][0]["id"]
    await client.post(f"/hq/messages/{mid}/mark_as_destroyed", headers=hdr)
    assert (await client.get("/hq/messages", headers=hdr)).json()["data"] == []


async def test_video_files_are_typed_as_video(client, bound, media_dir):
    name, _t, hdr = bound
    (media_dir / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    a = (await client.get("/hq/messages", headers=hdr)).json()["data"][0]["attributes"]
    assert a["asset_type"] == "video"


async def test_unrelated_files_are_ignored(client, bound, media_dir):
    name, _t, hdr = bound
    (media_dir / "notes.txt").write_text("not a photo")
    (media_dir / ".DS_Store").write_bytes(b"\x00")
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    assert (await client.get("/hq/messages", headers=hdr)).json()["data"] == []


async def test_item_sync_token_is_numeric(client, bound, media_dir):
    """
    The wire type is a String, but the client runs it through
    `Long.parseLong(syncToken)` in FrameMessagesExtensionsKt. A non-numeric
    token (the household version stamp, "cal2.2-cat1.1-...") throws
    NumberFormatException and the asset is silently dropped -- the device
    downloads the image, then stores nothing and the Photos tab stays blank.
    """
    name, _t, hdr = bound
    drop(media_dir)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    for item in (await client.get("/hq/messages", headers=hdr)).json()["data"]:
        token = item["meta"]["sync_token"]
        assert token.lstrip("-").isdigit(), f"must parse as a Long, got {token!r}"
        int(token)


async def test_album_ids_are_strings(client, bound, media_dir):
    """`Attributes.getAlbumIds()` returns List<String>, not a list of numbers."""
    name, _t, hdr = bound
    drop(media_dir)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    ids = (await client.get("/hq/messages", headers=hdr)
           ).json()["data"][0]["attributes"]["album_ids"]
    assert ids and all(isinstance(x, str) for x in ids), ids


async def test_document_sync_token_stays_the_version_stamp(client, bound):
    """
    Only the PER-ITEM token is parsed as a Long. The document-level
    next_sync_token is a plain String and must keep carrying the version, or
    change-detection breaks.
    """
    _n, _t, hdr = bound
    meta = (await client.get("/hq/messages", headers=hdr)).json()["meta"]
    assert not meta["next_sync_token"].isdigit()


async def test_new_photos_invalidate_the_device_cache(client, bound, media_dir):
    """
    `clear_cache` is declared ONLY on FrameMessagesResponse -- it is the photo
    cache flag. Adding a photo must move the version stamp, or the device is
    never told and the slideshow keeps showing the old set.
    """
    _n, _t, hdr = bound
    drop(media_dir, "one.png")
    first = (await client.get("/hq/messages", headers=hdr)).json()["meta"]
    token = first["next_sync_token"]

    # same token back -> nothing changed
    r = await client.get(f"/hq/messages?sync_token={token}", headers=hdr)
    assert r.json()["meta"]["clear_cache"] is False

    drop(media_dir, "two.png")
    r = await client.get(f"/hq/messages?sync_token={token}", headers=hdr)
    meta = r.json()["meta"]
    assert meta["clear_cache"] is True, "a new photo must invalidate the cache"
    assert meta["next_sync_token"] != token


async def test_messages_picks_up_the_drop_folder_itself(client, bound, media_dir):
    """
    The device polls /hq/messages constantly but may never open the Photos
    screen, so ingest cannot depend on the albums endpoint being hit.
    """
    _n, _t, hdr = bound
    drop(media_dir, "later.png")
    doc = (await client.get("/hq/messages", headers=hdr)).json()   # no album call
    assert [x["attributes"]["asset_url"].rsplit("/", 1)[-1]
            for x in doc["data"]] == ["later.png"]


async def test_hidden_sidecar_files_are_not_photos(client, bound, media_dir):
    """
    A suffix check alone is not enough: macOS AppleDouble sidecars are named
    `._IMG_1234.jpeg`, so they carry a real image suffix.

    Copying the library to the server with `tar` from a Mac brought 25 of these
    along on 2026-08-08. Ingest took them for photos and the frame showed 50
    assets, half of them 4KB resource forks that render as broken images — and
    because `ls` hides dotfiles, the drop folder looked correct throughout.
    """
    name, _t, hdr = bound
    drop(media_dir, "beach.png")
    drop(media_dir, "._beach.png")          # AppleDouble sidecar
    drop(media_dir, ".DS_Store.png")        # and anything else hidden
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)   # triggers ingest

    doc = (await client.get("/hq/messages", headers=hdr)).json()
    names = [a["attributes"]["asset_url"].rsplit("/", 1)[-1] for a in doc["data"]]
    assert names == ["beach.png"]


# ---------------------------------------------------------------------------
# the cinematic screensaver album (#192)
# ---------------------------------------------------------------------------

async def _screensaver(on: bool) -> None:
    from sqlalchemy import select
    from skylight_local import db as dbmod
    from skylight_local.models import Household
    async with dbmod.sessionmaker()() as s:
        household = (await s.execute(select(Household))).scalars().first()
        household.disney_screensaver = on
        await s.commit()


def drop_disney(media_dir, name="castle.png"):
    folder = media_dir / "disney"
    folder.mkdir(exist_ok=True)
    p = folder / name
    p.write_bytes(PNG)
    return p


async def _albums(client, hdr, name):
    doc = (await client.get(f"/hq/frames/{name}/albums", headers=hdr)).json()
    return {a["attributes"]["kind"]: a for a in doc["data"]}


async def test_artwork_in_the_disney_folder_becomes_the_screensaver_album(
        client, bound, media_dir):
    """
    The contract is the client's, not ours: `AlbumsFacade` walks the albums,
    takes the first whose `kind` is exactly `disney`, and hands its id to
    `SetCalendarScreensaverAlbumIdUseCase`. Read out of the decompiled app.
    """
    name, _t, hdr = bound
    await _screensaver(True)
    drop(media_dir, "family.png")
    drop_disney(media_dir, "castle.png")

    albums = await _albums(client, hdr, name)
    assert "disney" in albums
    assert albums["disney"]["attributes"]["photos_count"] == 1
    # …and the family photo did not land in it.
    assert albums["custom"]["attributes"]["photos_count"] == 1

    # Matched against the real service, which serves this album with
    # `exclude_from_slideshow: true`. With it false the artwork joins the
    # ordinary rotation and the family slideshow deals screensaver frames
    # between pictures of the children.
    assert albums["disney"]["attributes"]["exclude_from_slideshow"] is True
    assert albums["custom"]["attributes"]["exclude_from_slideshow"] is False
    assert albums["disney"]["attributes"]["title"] == "Premium Screensavers"


async def test_the_screensaver_album_is_withheld_while_the_add_on_is_off(
        client, bound, media_dir):
    """Offering it would put artwork on a wall nobody asked to change."""
    name, _t, hdr = bound
    await _screensaver(False)
    drop_disney(media_dir, "castle.png")

    assert "disney" not in await _albums(client, hdr, name)


async def test_an_empty_screensaver_album_is_withheld_even_when_enabled(
        client, bound, media_dir):
    """
    The client adopts the first `disney` album outright, so an empty one
    replaces the family's photos with a blank screen — worse than the feature
    simply being off.
    """
    name, _t, hdr = bound
    await _screensaver(True)
    drop(media_dir, "family.png")

    albums = await _albums(client, hdr, name)
    assert "disney" not in albums
    assert "custom" in albums


async def test_screensaver_artwork_is_served_from_its_subfolder(client, bound,
                                                                media_dir):
    """
    The asset URL carries the folder, so `/media/{name}` has to accept a path.
    Its confinement is unchanged — see the traversal tests above, which still
    pass against the wider route.
    """
    name, _t, hdr = bound
    await _screensaver(True)
    drop_disney(media_dir, "castle.png")
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)   # triggers ingest

    doc = (await client.get("/hq/messages", headers=hdr)).json()
    url = next(a["attributes"]["asset_url"] for a in doc["data"])
    assert url.endswith("/disney/castle.png"), url
    assert media_path_of(url) == "/media/%s/disney/castle.png" % (
        signature_for("disney/castle.png"),), url

    served = await client.get(media_path_of(url))
    assert served.status_code == 200
    assert served.content == PNG


async def test_excluded_screensaver_artwork_is_still_sent_to_the_frame(
        client, bound, media_dir):
    """
    The one place `exclude_from_slideshow` does *not* mean "keep it off the
    wire". Upstream serves its premium screensaver album with the flag true and
    still returns every one of its assets on `/hq/messages` — checked against the
    real service on 2026-08-15.

    The flag tells the client not to deal these into the photo rotation. Filter
    them out and the frame adopts an album as its screensaver and has no
    pictures to put in it — which looks exactly like the feature being broken.
    """
    name, _t, hdr = bound
    await _screensaver(True)
    drop(media_dir, "family.png")
    drop_disney(media_dir, "castle.png")

    albums = await _albums(client, hdr, name)
    assert albums["disney"]["attributes"]["exclude_from_slideshow"] is True

    doc = (await client.get("/hq/messages", headers=hdr)).json()
    names = {a["attributes"]["asset_url"].rsplit("/", 1)[-1] for a in doc["data"]}
    assert names == {"family.png", "castle.png"}


async def test_an_album_the_household_hid_is_still_kept_off_the_wire(
        client, bound, media_dir):
    """
    The rule the exemption above must not have broken: a *user-hidden* album's
    photos genuinely should not be sent.
    """
    from sqlalchemy import select
    from skylight_local import db as dbmod
    from skylight_local.models import Album

    name, _t, hdr = bound
    drop(media_dir, "family.png")
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)   # ingest

    async with dbmod.sessionmaker()() as s:
        album = (await s.execute(
            select(Album).where(Album.kind != "disney"))).scalars().first()
        album.exclude_from_slideshow = True
        await s.commit()

    doc = (await client.get("/hq/messages", headers=hdr)).json()
    assert doc["data"] == []


async def test_new_photos_tell_the_frame_about_themselves(client, bound,
                                                          media_dir, monkeypatch):
    """
    Nothing pushed after ingest until now: photos appeared in the drop folder,
    the API served them correctly, and the wall carried on showing the old set
    until the app happened to poll.

    **Both statuses matter.** The album comes from `/albums` and its pictures
    from `/hq/messages`, so `albums_changed` alone puts an album on the wall
    with nothing in it — which is exactly what a real frame did.
    """
    from skylight_local import refresh

    sent: list[tuple] = []

    async def capture(*statuses, data=None):
        sent.append(statuses)

    monkeypatch.setattr(refresh, "changed", capture)

    name, _t, hdr = bound
    drop(media_dir, "family.png")
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)   # triggers ingest

    assert sent, "ingest must tell the frame something changed"
    pushed = set(sent[0])
    assert refresh.ALBUMS in pushed
    assert refresh.MESSAGES in pushed


async def test_an_album_poll_that_finds_nothing_new_is_silent(client, bound,
                                                              media_dir,
                                                              monkeypatch):
    """
    The frame polls albums constantly; a push per poll would be a push storm
    that also wakes every other frame in the household.
    """
    from skylight_local import refresh

    name, _t, hdr = bound
    drop(media_dir, "family.png")
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)   # first ingest

    sent: list[tuple] = []

    async def capture(*statuses, data=None):
        sent.append(statuses)

    monkeypatch.setattr(refresh, "changed", capture)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)   # nothing new
    assert sent == []


async def test_removing_the_artwork_takes_the_album_offer_away(client, bound,
                                                               media_dir):
    """A folder emptied is the way to turn this off; no rows to go and clean."""
    name, _t, hdr = bound
    await _screensaver(True)
    drop(media_dir, "family.png")
    castle = drop_disney(media_dir, "castle.png")
    assert "disney" in await _albums(client, hdr, name)

    castle.unlink()
    assert "disney" not in await _albums(client, hdr, name)


async def test_animation_route_serves_and_refuses_traversal(client, tmp_path, monkeypatch):
    """
    Sibling of `/avatars/{name}`, and unauthenticated for the same reason: the
    device fetches `asset_url` with a plain image request. Its own directory,
    so an uploaded avatar can never be served as a celebration or vice versa.
    """
    from skylight_local.config import settings
    monkeypatch.setattr(settings, "animation_dir", str(tmp_path))
    (tmp_path / "comet_24.webp").write_bytes(b"RIFF0000WEBPVP8X")

    r = await client.get("/animations/comet_24.webp")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/webp"

    assert (await client.get("/animations/nope.webp")).status_code == 404

    # The traversal guard is in the handler, not the router: an encoded `..`
    # never reaches a route at all, so exercise the guard where it lives.
    import pytest
    from fastapi import HTTPException
    from skylight_local.routers.avatars import animation
    with pytest.raises(HTTPException) as caught:
        await animation("../../etc/passwd")
    assert caught.value.status_code == 404


async def test_webp_is_typed_without_asking_the_host(monkeypatch, tmp_path, client):
    """
    A slim container has no mime table, and `mimetypes` answered
    `application/octet-stream` for `.webp` on the CI runner while answering
    correctly on a Mac. The device fetches celebrations with an image loader,
    so the type is ours to state, not the host's to guess.
    """
    import mimetypes
    from skylight_local.config import settings

    monkeypatch.setattr(settings, "animation_dir", str(tmp_path))
    monkeypatch.setattr(mimetypes, "guess_type", lambda *a, **k: (None, None))
    (tmp_path / "comet_24.webp").write_bytes(b"RIFF0000WEBPVP8X")

    r = await client.get("/animations/comet_24.webp")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/webp"
