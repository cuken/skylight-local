"""
The sync channel drives the client's cache invalidation.

Found by running a live device: while /hq/messages 501'd, and later while it
answered `clear_cache: false` to a cursor-less client, the device served stale
local data and never re-read the calendar at all.
"""


async def test_envelope_shape(client, bound):
    _n, _t, hdr = bound
    r = await client.get("/hq/messages", headers=hdr)
    assert r.status_code == 200
    meta = r.json()["meta"]
    for key in ("has_next", "next_sync_token", "next_sync_after", "clear_cache"):
        assert key in meta, key


async def test_missing_token_must_not_clear_cache(client, bound):
    """
    Regression: treating a missing cursor as stale makes the client clear,
    re-poll with no cursor, and loop. Measured at 82 req/s on a live device.
    """
    _n, _t, hdr = bound
    meta = (await client.get("/hq/messages", headers=hdr)).json()["meta"]
    assert meta["clear_cache"] is False


async def test_matching_token_does_not_clear(client, bound):
    _n, _t, hdr = bound
    tok = (await client.get("/hq/messages", headers=hdr)).json()["meta"]["next_sync_token"]
    meta = (await client.get(f"/hq/messages?sync_token={tok}", headers=hdr)).json()["meta"]
    assert meta["clear_cache"] is False


async def test_token_changes_when_data_changes(client, bound):
    """A write must move the cursor, or the client never learns to refetch."""
    _n, _t, hdr = bound
    before = (await client.get("/hq/messages", headers=hdr)).json()["meta"]["next_sync_token"]
    await client.post("/hq/categories", headers=hdr, data={"label": "Someone"})
    after = (await client.get("/hq/messages", headers=hdr)).json()["meta"]["next_sync_token"]
    assert before != after


async def test_a_write_that_is_not_a_photo_does_not_clear_the_photo_cache(
        client, bound):
    """
    The cursor moves; `clear_cache` does not.

    This assertion used to be the other way round, and it was destroying
    photos. `clear_cache` is declared solely on FrameMessagesResponse -- it is
    the *photo* cache flag -- but it was driven by a stamp spanning nine
    tables, so a category, a chore, a list item or a calendar event set it.

    A frame told to clear its photo cache does not merely refetch. It clears,
    reconciles against its own now-empty database, concludes the household's
    pictures are gone, and reports them deleted with `mark_as_destroyed`. That
    is the mechanism behind #112, and it emptied this household's library
    twice: 25 of 25 photos between 2026-08-22 and 2026-08-24, a few at a time,
    each burst seconds after an unrelated write.
    """
    _n, _t, hdr = bound
    before = (await client.get("/hq/messages", headers=hdr)).json()["meta"]["next_sync_token"]
    for path, payload in (("/hq/categories", {"label": "Someone"}),
                          ("/hq/chores", {"summary": "zz-test"})):
        await client.post(path, headers=hdr, data=payload)

    meta = (await client.get(f"/hq/messages?sync_token={before}",
                             headers=hdr)).json()["meta"]
    assert meta["clear_cache"] is False, \
        "a non-photo write must not invalidate the photo cache"


async def test_a_stamp_from_an_older_client_is_not_read_as_a_photo_change(
        client, bound):
    """
    Anything unparseable falls to "no photo change".

    Clearing is the destructive direction, so a token this server does not
    recognise -- one predating the narrowing, or invented -- must not be the
    thing that triggers it.
    """
    _n, _t, hdr = bound
    meta = (await client.get("/hq/messages?sync_token=garbage",
                             headers=hdr)).json()["meta"]
    assert meta["clear_cache"] is False


async def test_albums_returns_the_default_album(client, bound):
    """Albums are real now; the household always has one to drop photos into."""
    name, _t, hdr = bound
    r = await client.get(f"/hq/frames/{name}/albums", headers=hdr)
    assert r.status_code == 200
    data = r.json()["data"]
    assert [d["attributes"]["title"] for d in data] == ["Photos"]
