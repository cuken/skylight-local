"""
A device addressing itself by an out-of-date name still works.

The device caches its name at bind time and puts it in the path of every
`/hq/frames/{name}/...` call. Rename the frame — which the web app made
reachable in #80 — and it has nothing to re-learn the new name from, so it goes
on using the old one forever.

`frames.py` was fixed for that. `lists.py` and `photos.py` were not, and kept
raising, so a rename left `/show` and friends working while **lists 403'd and
albums 404'd permanently**. Both live devices were in exactly that state when
this was found (#104): the panel calling itself `skylight-local-1111` and the
emulator `skylight-local-0000`, against frames the server knew as
`skylight-pi5` and `skylight-emu`. The shopping list on the panel could not
change at all, which had been read as the push layer failing (#67).

These tests are written from that outage: rename the frame *after* binding, then
use the old name, because that is what the device does.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.models import Frame

STALE = "skylight-local-1111"       # what the panel actually sent


@pytest.fixture
async def renamed(bound):
    """A frame the server has renamed, whose device still uses the old name."""
    _n, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        frame = (await s.execute(select(Frame))).scalars().first()
        frame.name = "skylight-pi5"
        await s.commit()
    return hdr


async def test_lists_are_readable_under_a_stale_name(client, renamed):
    r = await client.get(f"/hq/frames/{STALE}/lists", headers=renamed)
    assert r.status_code == 200, r.text


async def test_lists_are_writable_under_a_stale_name(client, renamed):
    """The panel adding an item is the case that mattered in production."""
    created = await client.post(f"/hq/frames/{STALE}/lists", headers=renamed,
                                json={"label": "Shopping", "kind": "shopping"})
    assert created.status_code == 200, created.text
    lid = created.json()["data"]["id"]

    r = await client.post(f"/hq/frames/{STALE}/lists/{lid}/list_items",
                          headers=renamed, json={"label": "Milk"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["label"] == "Milk"


async def test_albums_are_readable_under_a_stale_name(client, renamed):
    r = await client.get(f"/hq/frames/{STALE}/albums", headers=renamed)
    assert r.status_code == 200, r.text


async def test_the_current_name_still_works(client, renamed):
    """The fix must not break the device that *did* re-bind."""
    r = await client.get("/hq/frames/skylight-pi5/lists", headers=renamed)
    assert r.status_code == 200, r.text


async def test_another_households_credentials_still_cannot_read(client, renamed):
    """
    Dropping the name check gives up no isolation: the token is the credential,
    and every handler scopes by the frame it resolves to.
    """
    r = await client.get(f"/hq/frames/{STALE}/lists",
                         headers={"Authorization": "Basic bm90LWEtdG9rZW4="})
    assert r.status_code == 401
