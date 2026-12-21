"""
Noticing a frame that authenticates and receives nothing (#195).

The incident: a Pi activated, authenticated, served every screen, and got no
pushes for half an hour — because its hosts file redirected the API but not
`skylight-us-east-1.pushy.me`, so it registered with Skylight's real Pushy and
subscribed to a broker we do not control. Every signal an operator had said
healthy.
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.models import Frame, PushDevice
from skylight_local.services import push_health

UTC = dt.timezone.utc


async def _frame(session, household_id, *, name, ip, ago=dt.timedelta(minutes=1)):
    frame = Frame(household_id=household_id, name=name, token=f"tok-{name}",
                  last_seen_at=dt.datetime.now(UTC) - ago, last_seen_ip=ip)
    session.add(frame)
    await session.flush()
    return frame


async def test_a_frame_from_an_address_that_never_registered_is_reported(
        app, household):
    async with dbmod.sessionmaker()() as s:
        await _frame(s, household.id, name="pi4", ip="192.168.1.50")
        s.add(PushDevice(household_id=household.id, token="t1", auth_key="k" * 45,
                         registered_ip="192.168.1.11"))     # a different device
        await s.commit()

        found = await push_health.unsubscribed_frames(s)
    assert [f["name"] for f in found] == ["pi4"]
    assert found[0]["address"] == "192.168.1.50"


async def test_a_frame_whose_address_did_register_is_not_reported(app, household):
    async with dbmod.sessionmaker()() as s:
        await _frame(s, household.id, name="pi5", ip="192.168.1.51")
        s.add(PushDevice(household_id=household.id, token="t2", auth_key="k" * 45,
                         registered_ip="192.168.1.51"))
        await s.commit()
        assert await push_health.unsubscribed_frames(s) == []


async def _known_device(session, household_id, ip="192.168.1.11"):
    """A device with a recorded address, so the check is willing to judge."""
    session.add(PushDevice(household_id=household_id, token=f"tok{ip}",
                           auth_key="k" * 45, registered_ip=ip))


async def test_a_quiet_frame_is_not_an_alarm(app, household):
    """
    A frame that is simply switched off, or retired and never unbound, must not
    raise forever — the report is about frames that are *talking* to us.
    """
    async with dbmod.sessionmaker()() as s:
        await _frame(s, household.id, name="old", ip="192.168.1.9",
                     ago=push_health.ACTIVE_WITHIN + dt.timedelta(hours=1))
        await _known_device(s, household.id)
        await s.commit()
        assert await push_health.unsubscribed_frames(s) == []


async def test_a_frame_with_no_address_says_nothing(app, household):
    """
    "We cannot tell" and "it is broken" must not look alike. A frame recorded
    before this existed has no address, and inventing an alarm for it would
    teach everyone to ignore the field.
    """
    async with dbmod.sessionmaker()() as s:
        await _frame(s, household.id, name="legacy", ip=None)
        await _known_device(s, household.id)
        await s.commit()
        assert await push_health.unsubscribed_frames(s) == []


async def test_healthz_carries_the_warning(client, app, household):
    async with dbmod.sessionmaker()() as s:
        await _frame(s, household.id, name="pi4", ip="192.168.1.50")
        await _known_device(s, household.id)
        await s.commit()

    body = (await client.get("/healthz")).json()
    assert body["ok"] is True
    assert [f["name"] for f in body["push"]["unsubscribed"]] == ["pi4"]
    # Counts so an empty list reads as "checked and fine", not "did not look".
    assert body["push"]["frames_active"] == 1
    assert body["push"]["devices_registered"] == 1
    assert body["push"]["evidence"] == "ready"


async def test_healthz_still_answers_if_the_check_breaks(client, monkeypatch):
    """
    The probe a reverse proxy or uptime monitor uses must not go down because a diagnostic did.
    """
    async def boom(*_a, **_k):
        raise RuntimeError("nope")
    monkeypatch.setattr(push_health, "summary", boom)
    r = await client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["push"] is None


# ---- the two halves of the correlation are actually recorded ----------------

PUSHY = {"Host": "skylight-us-east-1.pushy.me"}


async def test_registering_records_where_it_came_from(client, household):
    """Without this the whole check is silent — every address is None."""
    r = await client.post("/register", headers={**PUSHY, "X-Forwarded-For": "192.168.1.50"},
                          json={"androidId": "abc-Raspberry-Raspberry-Pi-4"})
    assert r.status_code == 200
    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(PushDevice))).scalars().one()
    assert row.registered_ip == "192.168.1.50"


async def test_a_frames_request_records_where_it_came_from(client, bound):
    _n, _t, hdr = bound
    r = await client.get("/hq/chores", headers={**hdr, "X-Forwarded-For": "192.168.1.50"})
    assert r.status_code == 200
    async with dbmod.sessionmaker()() as s:
        frame = (await s.execute(select(Frame))).scalars().first()
    assert frame.last_seen_ip == "192.168.1.50"


async def test_the_forwarded_address_wins_over_the_proxy(client, bound):
    """
    Behind Traefik on the overlay network every device's peer address is the
    ingress, so without this every frame would look like one host and the
    check would never fire.
    """
    _n, _t, hdr = bound
    await client.get("/hq/chores",
                     headers={**hdr, "X-Forwarded-For": "192.168.1.50, 10.0.1.5"})
    async with dbmod.sessionmaker()() as s:
        frame = (await s.execute(select(Frame))).scalars().first()
    assert frame.last_seen_ip == "192.168.1.50", "leftmost entry is the client"


async def test_the_broker_is_not_mistaken_for_a_device(client, household):
    """
    `pushy/mqtt/*` is mosquitto asking us to authorise somebody, not the device
    calling. Recording its address would make every device look like the broker
    and quietly disable the check.
    """
    await client.post("/register", headers={**PUSHY, "X-Forwarded-For": "192.168.1.50"},
                      json={"androidId": "abc"})
    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(PushDevice))).scalars().one()
        token, key = row.token, row.auth_key

    await client.post("/pushy/mqtt/user",
                      headers={"X-Forwarded-For": "10.0.1.59"},
                      json={"username": token, "password": key})

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(PushDevice))).scalars().one()
    assert row.registered_ip == "192.168.1.50", "the broker must not overwrite it"


# ---- do not accuse anything on partial evidence -----------------------------

async def test_a_device_that_has_not_registered_yet_silences_the_check(app, household):
    """
    `registered_ip` fills when a device calls `/register` or `/devices/auth`,
    which it does on connect — so a device holding a long-lived MQTT connection
    may not do so for days after this ships. Judging in that window reports a
    perfectly healthy frame as unsubscribed.

    Not hypothetical: on the day this shipped the live database had one device
    with an address and three without, including the Pi whose frame was fine.
    """
    async with dbmod.sessionmaker()() as s:
        await _frame(s, household.id, name="pi4", ip="192.168.1.50")
        s.add(PushDevice(household_id=household.id, token="known", auth_key="k" * 45,
                         registered_ip="192.168.1.94"))
        s.add(PushDevice(household_id=household.id, token="unknown", auth_key="k" * 45,
                         last_seen_at=dt.datetime.now(UTC)))   # no address yet
        await s.commit()

        assert await push_health.evidence_is_complete(s) is False
        assert await push_health.unsubscribed_frames(s) == []


async def test_a_long_dead_device_does_not_silence_it_forever(app, household):
    """
    Otherwise one retired registration blocks the check for good — which is the
    same "quietly does nothing" failure in a new costume.
    """
    async with dbmod.sessionmaker()() as s:
        await _frame(s, household.id, name="pi4", ip="192.168.1.50")
        s.add(PushDevice(household_id=household.id, token="known", auth_key="k" * 45,
                         registered_ip="192.168.1.94",
                         last_seen_at=dt.datetime.now(UTC)))
        s.add(PushDevice(
            household_id=household.id, token="ancient", auth_key="k" * 45,
            last_seen_at=dt.datetime.now(UTC) - push_health.DEVICE_STALE_AFTER
                         - dt.timedelta(days=1)))
        await s.commit()

        assert await push_health.evidence_is_complete(s) is True
        assert [f["name"] for f in await push_health.unsubscribed_frames(s)] == ["pi4"]


async def test_healthz_says_which_kind_of_empty_it_is(client, app, household):
    """"Checked and fine" and "cannot tell yet" must not look the same."""
    async with dbmod.sessionmaker()() as s:
        await _frame(s, household.id, name="pi4", ip="192.168.1.50")
        s.add(PushDevice(household_id=household.id, token="unknown",
                         auth_key="k" * 45, last_seen_at=dt.datetime.now(UTC)))
        await s.commit()

    push = (await client.get("/healthz")).json()["push"]
    assert push["unsubscribed"] == []
    assert push["evidence"] == "waiting"
