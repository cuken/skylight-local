"""
The ceiling on `mark_as_destroyed` (#112).

On 2026-08-11 a frame whose local photo cache had been cleared reconciled
against its own empty database, concluded the household's library was gone, and
sent `mark_as_destroyed` for 23 of 25 photos in four seconds. The server took
all of them. Recovery was possible only because a backup from the previous
evening happened to exist.

The property under test is not "deletes are hard". It is that a *burst* is
refused and logged, while everything a frame legitimately does -- deleting a
photo, deleting a handful, and re-asserting tombstones it has already sent --
goes through untouched.
"""
from __future__ import annotations

import pytest

from skylight_local.config import settings
from skylight_local.routers import messages as messages_router


@pytest.fixture
def media_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    monkeypatch.setattr(settings, "asset_base", "https://app.ourskylight.com")
    return tmp_path


@pytest.fixture(autouse=True)
def _empty_window():
    messages_router._destroys.clear()
    yield
    messages_router._destroys.clear()


#: A 1x1 PNG. Inline rather than imported from `test_photos`: the test package
#: is not importable under the CI runner's layout, and `from tests.…` passes
#: locally on rootdir alone.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d494844520000000100000001080600000"
    "01f15c4890000000a49444154789c6360000002000100" "05fe02fea7"
    "35819b0000000049454e44ae426082")


async def _photos(client, media_dir, hdr, name, count):
    for i in range(count):
        (media_dir / f"p{i}.png").write_bytes(PNG)
    await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    doc = (await client.get("/hq/messages", headers=hdr)).json()
    return [m["id"] for m in doc["data"]]


async def test_one_delete_is_fine(client, bound, media_dir):
    name, _t, hdr = bound
    ids = await _photos(client, media_dir, hdr, name, 3)
    r = await client.post(f"/hq/messages/{ids[0]}/mark_as_destroyed", headers=hdr)
    assert r.status_code == 200


async def test_a_multi_select_is_fine(client, bound, media_dir, monkeypatch):
    """A handful at once is a real thing a person does on the panel."""
    monkeypatch.setattr(settings, "destroy_burst_limit", 12)
    name, _t, hdr = bound
    ids = await _photos(client, media_dir, hdr, name, 6)
    for mid in ids:
        r = await client.post(f"/hq/messages/{mid}/mark_as_destroyed", headers=hdr)
        assert r.status_code == 200, mid


async def test_a_library_wipe_is_refused(client, bound, media_dir, monkeypatch):
    monkeypatch.setattr(settings, "destroy_burst_limit", 5)
    name, _t, hdr = bound
    ids = await _photos(client, media_dir, hdr, name, 12)
    codes = []
    for mid in ids:
        r = await client.post(f"/hq/messages/{mid}/mark_as_destroyed", headers=hdr)
        codes.append(r.status_code)
    assert codes[:5] == [200] * 5
    assert 429 in codes


async def test_a_refused_delete_leaves_the_photo_alone(
        client, bound, media_dir, monkeypatch):
    """
    The ceiling must not half-delete.

    It is checked before the file is moved and before the row is marked, so a
    refusal is a no-op rather than a photo that is gone from disk and still
    listed.
    """
    monkeypatch.setattr(settings, "destroy_burst_limit", 2)
    name, _t, hdr = bound
    ids = await _photos(client, media_dir, hdr, name, 5)
    for mid in ids:
        await client.post(f"/hq/messages/{mid}/mark_as_destroyed", headers=hdr)

    doc = (await client.get("/hq/messages", headers=hdr)).json()
    survivors = {m["id"] for m in doc["data"]}
    assert survivors, "the ceiling should have saved something"
    # Everything still listed is still on disk.
    for m in doc["data"]:
        tail = m["attributes"]["asset_url"].rsplit("/", 1)[-1]
        assert (media_dir / tail).is_file(), tail


async def test_re_asserted_tombstones_do_not_trip_the_ceiling(
        client, bound, media_dir, monkeypatch):
    """
    The device re-sends destroys for assets it has already deleted, on every
    poll. Counting those would have a frame doing exactly the right thing look
    identical to the runaway -- and would eventually refuse real deletes on a
    household that had simply deleted a few photos earlier.
    """
    monkeypatch.setattr(settings, "destroy_burst_limit", 3)
    name, _t, hdr = bound
    ids = await _photos(client, media_dir, hdr, name, 4)

    first = ids[0]
    for _ in range(10):                       # ten polls, same tombstone
        r = await client.post(f"/hq/messages/{first}/mark_as_destroyed", headers=hdr)
        assert r.status_code == 200

    # A different photo still deletes: the window counted one transition.
    r = await client.post(f"/hq/messages/{ids[1]}/mark_as_destroyed", headers=hdr)
    assert r.status_code == 200
