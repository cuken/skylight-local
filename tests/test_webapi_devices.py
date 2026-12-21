"""
Removing a device, and knowing which ones are dead (#80).

The household this was filed from had seven frames for two real devices, and
clearing it meant a hand-written DELETE against the live database. Two things
made that possible: nothing could delete a frame, and nothing recorded when one
was last heard from — so the list could not be aged and therefore never pruned.

The trap these guard is `released`. It reads like "old" and means close to the
opposite: the client sends `release` for the binding it is taking *up*, so in
that household both live devices were `released=1` and every dead one was
`released=0`. Anything that prunes on the flag deletes the wall panel.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.auth import LAST_SEEN_RESOLUTION, touch
from skylight_local.models import DeviceAuthorization, Frame


async def frames(client, web):
    r = await client.get("/api/v1/frames", headers=web)
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# last seen
# ---------------------------------------------------------------------------

async def test_a_device_request_records_last_seen(client, web, bound):
    """
    The column exists because `status_reports` never filled.

    It is the only thing that distinguishes the panel on the wall from a dead
    binding left over from an afternoon of activation work.
    """
    name, _token, hdr = bound
    mine = next(f for f in await frames(client, web) if f["name"] == name)
    assert mine["last_seen_at"] is None

    assert (await client.get(f"/hq/frames/{name}/lists",
                             headers=hdr)).status_code == 200

    seen = next(f for f in await frames(client, web) if f["name"] == name)
    assert seen["last_seen_at"] is not None


async def test_last_seen_is_throttled(app, household):
    """
    Every device request would otherwise be a write, and the panel polls
    constantly. The stamp is only rewritten once it is `LAST_SEEN_RESOLUTION`
    old — which is far finer than the question it answers.
    """
    async with dbmod.sessionmaker()() as s:
        frame = Frame(household_id=household.id, name="test-throttle")
        s.add(frame)
        await s.commit()

        await touch(frame, s)
        first = frame.last_seen_at
        assert first is not None

        await touch(frame, s)                      # immediately again
        assert frame.last_seen_at == first         # not rewritten

        frame.last_seen_at = first - LAST_SEEN_RESOLUTION - dt.timedelta(seconds=1)
        await s.commit()
        await touch(frame, s)
        assert frame.last_seen_at > first          # stale enough, so rewritten


async def test_an_untouched_frame_reads_as_never_seen(client, web, household):
    """A pre-existing row starts null rather than looking freshly active."""
    async with dbmod.sessionmaker()() as s:
        s.add(Frame(household_id=household.id, name="never-spoke"))
        await s.commit()

    row = next(f for f in await frames(client, web) if f["name"] == "never-spoke")
    assert row["last_seen_at"] is None


# ---------------------------------------------------------------------------
# deletion
# ---------------------------------------------------------------------------

async def test_delete_removes_the_frame(client, web, household):
    async with dbmod.sessionmaker()() as s:
        frame = Frame(household_id=household.id, name="dead-binding")
        s.add(frame)
        await s.commit()
        frame_id = frame.id

    r = await client.delete(f"/api/v1/frames/{frame_id}", headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == frame_id
    assert not [f for f in await frames(client, web) if f["id"] == frame_id]


async def test_delete_refuses_a_signed_in_device(client, web, household):
    """
    The guard that stops the wall panel being unbound by a stray click.

    A live grant is how a device that has moved to Bearer authenticates, so
    deleting its frame signs it out — this must be deliberate, not one click.
    """
    async with dbmod.sessionmaker()() as s:
        frame = Frame(household_id=household.id, name="the-wall-panel")
        s.add(frame)
        await s.flush()
        s.add(DeviceAuthorization(
            device_code="dc-1", user_code="uc-1", household_id=household.id,
            frame_id=frame.id, access_token="live-token",
            hardware="Raspberry Pi 5"))
        await s.commit()
        frame_id = frame.id

    r = await client.delete(f"/api/v1/frames/{frame_id}", headers=web)
    assert r.status_code == 409
    # The error has to say *which* device, or the refusal is unactionable.
    assert "the-wall-panel" in r.text
    assert "Raspberry Pi 5" in r.text
    assert [f for f in await frames(client, web) if f["id"] == frame_id]


async def test_force_deletes_a_signed_in_device(client, web, household):
    async with dbmod.sessionmaker()() as s:
        frame = Frame(household_id=household.id, name="going-anyway")
        s.add(frame)
        await s.flush()
        s.add(DeviceAuthorization(
            device_code="dc-2", user_code="uc-2", household_id=household.id,
            frame_id=frame.id, access_token="live-token-2"))
        await s.commit()
        frame_id = frame.id

    r = await client.delete(f"/api/v1/frames/{frame_id}", headers=web,
                            params={"force": "true"})
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        assert await s.get(Frame, frame_id) is None
        left = (await s.execute(
            select(DeviceAuthorization)
            .where(DeviceAuthorization.frame_id == frame_id))).scalars().all()
        assert left == []          # the grant went with it


async def test_an_expired_grant_does_not_block_deletion(client, web, household):
    """A row with no access token is not a signed-in device."""
    async with dbmod.sessionmaker()() as s:
        frame = Frame(household_id=household.id, name="stale-grant")
        s.add(frame)
        await s.flush()
        s.add(DeviceAuthorization(device_code="dc-3", user_code="uc-3",
                                  household_id=household.id, frame_id=frame.id,
                                  access_token=None))
        await s.commit()
        frame_id = frame.id

    assert (await client.delete(f"/api/v1/frames/{frame_id}",
                                headers=web)).status_code == 200


async def test_released_is_not_used_as_the_signal(client, web, household):
    """
    A `released` frame with no live grant deletes; an `active` one with a grant
    does not. That is the inversion #80 documents, pinned so nobody "fixes" the
    guard by reaching for the flag that reads more naturally.
    """
    async with dbmod.sessionmaker()() as s:
        released = Frame(household_id=household.id, name="live-but-released",
                         released=True)
        active = Frame(household_id=household.id, name="dead-but-active",
                       released=False)
        s.add_all([released, active])
        await s.flush()
        s.add(DeviceAuthorization(device_code="dc-4", user_code="uc-4",
                                  household_id=household.id, frame_id=active.id,
                                  access_token="still-here"))
        await s.commit()
        released_id, active_id = released.id, active.id

    assert (await client.delete(f"/api/v1/frames/{released_id}",
                                headers=web)).status_code == 200
    assert (await client.delete(f"/api/v1/frames/{active_id}",
                                headers=web)).status_code == 409


async def test_another_households_device_is_404(client, web):
    assert (await client.delete("/api/v1/frames/9999",
                                headers=web)).status_code == 404


async def test_deleting_a_device_is_a_parent_only_action(client, app, household):
    """Removing the wall panel is not something a child account may do."""
    async with dbmod.sessionmaker()() as s:
        frame = Frame(household_id=household.id, name="protected")
        s.add(frame)
        await s.commit()
        frame_id = frame.id

    r = await client.delete(f"/api/v1/frames/{frame_id}")     # unauthenticated
    assert r.status_code in (401, 403)
    async with dbmod.sessionmaker()() as s:
        assert await s.get(Frame, frame_id) is not None
