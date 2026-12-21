"""Categories are the spine: family member + colour + calendar binding."""


async def test_crud_roundtrip(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/categories", headers=hdr,
                          json={"label": "Alex", "color": "#6E9BE0"})
    assert r.status_code == 200, r.text
    cid = r.json()["data"]["id"]
    assert r.json()["data"]["attributes"]["label"] == "Alex"

    r = await client.get("/hq/categories", headers=hdr)
    assert [c["attributes"]["label"] for c in r.json()["data"]] == ["Alex"]

    r = await client.patch(f"/hq/categories/{cid}", headers=hdr,
                           json={"label": "Alexandra", "color": "#DE85A2"})
    assert r.json()["data"]["attributes"]["label"] == "Alexandra"
    assert r.json()["data"]["attributes"]["color"] == "#DE85A2"

    r = await client.delete(f"/hq/categories/{cid}", headers=hdr)
    assert r.status_code == 200
    r = await client.get("/hq/categories", headers=hdr)
    assert r.json()["data"] == []


async def test_label_required(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/categories", headers=hdr, json={"label": "   "})
    assert r.status_code == 422


async def test_position_autoincrements(client, bound):
    _n, _t, hdr = bound
    for label in ("A", "B", "C"):
        await client.post("/hq/categories", headers=hdr, json={"label": label})
    data = (await client.get("/hq/categories", headers=hdr)).json()["data"]
    assert [c["attributes"]["position"] for c in data] == [0, 1, 2]


async def test_profile_picture_urls_five_sizes(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/categories", headers=hdr,
                          json={"label": "Pic", "avatar_url": "http://x/a.png"})
    urls = r.json()["data"]["attributes"]["profile_picture_urls"]
    assert set(urls) == {"original", "xl", "large", "medium", "small"}


async def test_delete_with_events_requires_reassignment(client, bound):
    """Events carry a non-null category, so a bare delete would orphan them."""
    _n, _t, hdr = bound
    a = (await client.post("/hq/categories", headers=hdr, json={"label": "A"})).json()["data"]["id"]
    b = (await client.post("/hq/categories", headers=hdr, json={"label": "B"})).json()["data"]["id"]

    from skylight_local import db as dbmod
    from skylight_local.models import CalendarEvent, EventCategory
    import datetime as dt
    async with dbmod.sessionmaker()() as s:
        ev = CalendarEvent(household_id=1, uid="u1", summary="E",
                           starts_at=dt.datetime.now(dt.timezone.utc))
        s.add(ev); await s.commit(); await s.refresh(ev)
        s.add(EventCategory(event_id=ev.id, category_id=int(a)))
        await s.commit()

    r = await client.request("DELETE", f"/hq/categories/{a}", headers=hdr, json={})
    assert r.status_code == 422

    r = await client.request("DELETE", f"/hq/categories/{a}", headers=hdr,
                             json={"reassign_to_category_id": int(b)})
    assert r.status_code == 200

    from sqlalchemy import select
    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(EventCategory))).scalars().all()
    assert [r_.category_id for r_ in rows] == [int(b)]


async def test_other_household_category_is_404(client, bound):
    _n, _t, hdr = bound
    r = await client.patch("/hq/categories/99999", headers=hdr, json={"label": "x"})
    assert r.status_code == 404


# --------------------------------------------------------------------------
# the avatar resource (#243)
#
# `profile_picture_urls` renders a face; the `avatar` relationship is what
# tells the device *who* that face is. The premium celebration reads `name` and
# `kind` back off the profile, so a household whose children were on premium
# avatars got no celebration at all while this was missing.
# --------------------------------------------------------------------------

async def _enable_disney(on: bool = True) -> None:
    from skylight_local import db as dbmod
    from skylight_local.models import Household
    async with dbmod.sessionmaker()() as s:
        hh = await s.get(Household, 1)
        hh.disney_profile_pictures = on
        await s.commit()


async def test_catalogue_avatar_is_included_and_related(client, bound):
    _n, _t, hdr = bound
    await client.post("/hq/categories", headers=hdr,
                      json={"label": "Casey", "avatar_url": "/avatars/avatar_raccoon.png"})

    body = (await client.get("/hq/categories", headers=hdr)).json()
    rel = body["data"][0]["relationships"]["avatar"]["data"]
    assert rel["type"] == "avatar"

    (avatar,) = body["included"]
    assert avatar["id"] == rel["id"]
    assert avatar["type"] == "avatar"
    assert avatar["attributes"]["name"] == "raccoon"
    assert avatar["attributes"]["kind"] == "default"
    assert avatar["attributes"]["reward_animations"] == []
    assert avatar["attributes"]["display_position"] is None
    assert avatar["attributes"]["image_url"].endswith("/avatars/avatar_raccoon.png")


async def test_disney_avatar_carries_its_kind(client, bound):
    """`kind` is the whole gate: the device celebrates on it, not on the URL."""
    _n, _t, hdr = bound
    await _enable_disney()
    await client.post("/hq/categories", headers=hdr,
                      json={"label": "Riley", "avatar_url": "/avatars/disney_comet.png"})

    body = (await client.get("/hq/categories", headers=hdr)).json()
    (avatar,) = body["included"]
    assert (avatar["attributes"]["name"], avatar["attributes"]["kind"]) == ("comet", "disney")


async def test_disney_avatar_withheld_when_the_add_on_is_off(client, bound):
    """Off means off: no relationship to resolve, so no premium behaviour."""
    _n, _t, hdr = bound
    await _enable_disney(False)
    await client.post("/hq/categories", headers=hdr,
                      json={"label": "Riley", "avatar_url": "/avatars/disney_comet.png"})

    body = (await client.get("/hq/categories", headers=hdr)).json()
    assert body["included"] == []
    assert "relationships" not in body["data"][0]
    # The picture still renders — the toggle governs the feature, not the file.
    assert body["data"][0]["attributes"]["profile_picture_urls"]["original"]


async def test_uploaded_picture_has_no_avatar_resource(client, bound):
    """A photo of an actual child is not a catalogue entry and claims no id."""
    _n, _t, hdr = bound
    await client.post("/hq/categories", headers=hdr,
                      json={"label": "Sam", "avatar_url": "/avatars/p1-abc123.jpg"})

    body = (await client.get("/hq/categories", headers=hdr)).json()
    assert body["included"] == []
    assert "relationships" not in body["data"][0]


async def test_shared_avatar_is_included_once(client, bound):
    """`included` is a set of resources, not one entry per referrer."""
    _n, _t, hdr = bound
    for label in ("A", "B"):
        await client.post("/hq/categories", headers=hdr,
                          json={"label": label, "avatar_url": "/avatars/avatar_bear.png"})

    body = (await client.get("/hq/categories", headers=hdr)).json()
    assert len(body["included"]) == 1
    ids = {c["relationships"]["avatar"]["data"]["id"] for c in body["data"]}
    assert ids == {body["included"][0]["id"]}


async def test_category_included_elsewhere_omits_the_relationship(client, bound):
    """
    A dangling reference is worse than none: chores include the category but
    not the avatar, and an explicit null would tell the device this profile has
    no avatar at all.
    """
    _n, _t, hdr = bound
    cid = (await client.post("/hq/categories", headers=hdr,
                             json={"label": "Casey",
                                   "avatar_url": "/avatars/avatar_raccoon.png"})
           ).json()["data"]["id"]
    await client.post("/hq/chores", headers=hdr,
                      json={"summary": "Dishes", "category_id": int(cid)})

    body = (await client.get("/hq/chores", headers=hdr)).json()
    cats = [r for r in body.get("included", []) if r["type"] == "category"]
    assert cats and all("relationships" not in c for c in cats)


async def test_dinosaur_is_named_the_way_upstream_names_it(client, bound):
    """
    `name` is what the device stores and celebrates on, so it has to be
    upstream's. The file is `avatar_dino.png`; the avatar is `dinosaur`.
    Confirmed against upstream's own `GET /hq/avatars` on 2026-08-18.
    """
    _n, _t, hdr = bound
    await client.post("/hq/categories", headers=hdr,
                      json={"label": "Rex", "avatar_url": "/avatars/avatar_dino.png"})

    body = (await client.get("/hq/categories", headers=hdr)).json()
    (avatar,) = body["included"]
    assert avatar["attributes"]["name"] == "dinosaur"
    assert avatar["attributes"]["image_url"].endswith("/avatars/avatar_dino.png")


# --------------------------------------------------------------------------
# reward animations
#
# The redeem dialog is driven entirely by this list: `RewardsViewModel` asks
# the asset manager for the category's animations and, on an empty list,
# falls back to the plain non-premium dialog. An avatar without them renders
# a face and celebrates nothing.
# --------------------------------------------------------------------------

async def test_disney_avatar_carries_its_reward_animations(client, bound,
                                                          tmp_path, monkeypatch):
    from skylight_local import avatar_catalog
    from skylight_local.config import settings
    monkeypatch.setattr(settings, "animation_dir", str(tmp_path))
    for w in avatar_catalog.reward_animations(avatar_catalog.get("comet")):
        (tmp_path / w["file"]).write_bytes(b"RIFF")
    _n, _t, hdr = bound
    await _enable_disney()
    await client.post("/hq/categories", headers=hdr,
                      json={"label": "Riley", "avatar_url": "/avatars/disney_comet.png"})

    body = (await client.get("/hq/categories", headers=hdr)).json()
    (avatar,) = body["included"]
    anims = avatar["attributes"]["reward_animations"]
    assert len(anims) == 3
    assert {"cache_key", "message", "portrait_layout", "landscape_layout",
            "asset_url"} == set(anims[0])
    # Served from our own mirror: upstream's S3 needs a signature that expires.
    assert all(a["asset_url"].endswith(".webp") for a in anims)
    assert all("/animations/" in a["asset_url"] for a in anims)
    assert all(a["message"] for a in anims)


async def test_missing_artwork_means_no_celebration(client, bound,
                                                    tmp_path, monkeypatch):
    """
    No artwork ships with the repository. Without it the device must get an
    empty list, which makes the redeem dialog fall back to its plain version,
    rather than URLs that 404.
    """
    from skylight_local.config import settings
    monkeypatch.setattr(settings, "animation_dir", str(tmp_path / "absent"))
    _n, _t, hdr = bound
    await _enable_disney()
    await client.post("/hq/categories", headers=hdr,
                      json={"label": "Riley", "avatar_url": "/avatars/disney_comet.png"})

    body = (await client.get("/hq/categories", headers=hdr)).json()
    (avatar,) = body["included"]
    assert avatar["attributes"]["name"] == "comet"
    assert avatar["attributes"]["reward_animations"] == []


async def test_layouts_are_values_the_device_can_parse(client, bound):
    """
    `portrait_layout` and `landscape_layout` deserialise into two different
    enums in the app, and a value outside them is a parse failure, not a
    fallback.
    """
    from skylight_local import avatar_catalog

    portrait = {"bottom", "center_bottom", "left_bottom", "right_bottom"}
    landscape = {"left_bottom", "right_bottom", "right_center"}
    seen = 0
    for a in avatar_catalog.CATALOG:
        for w in avatar_catalog.reward_animations(a):
            assert w["portrait_layout"] in portrait, w
            assert w["landscape_layout"] in landscape, w
            seen += 1
    assert seen == 6


async def test_stock_avatars_celebrate_nothing(client, bound):
    """Upstream's own answer for the stock set, not a gap in ours."""
    from skylight_local import avatar_catalog
    for a in avatar_catalog.CATALOG:
        if a.kind == avatar_catalog.KIND_DEFAULT:
            assert avatar_catalog.reward_animations(a) == []


async def test_every_premium_avatar_has_animations_and_files(client, bound):
    """
    Each premium entry has three, and each names a file. A name that does not
    resolve is the failure this whole capture existed to prevent — it would
    serve an `asset_url` that 404s and celebrate nothing.
    """
    import json
    from pathlib import Path
    from skylight_local import avatar_catalog
    from skylight_local.config import settings

    raw = json.loads(Path(settings.reward_animations_file).read_text())
    disney = [a for a in avatar_catalog.CATALOG
              if a.kind == avatar_catalog.KIND_DISNEY]
    assert len(disney) == 2
    for a in disney:
        anims = avatar_catalog.reward_animations(a)
        assert len(anims) == 3, a.name
        assert a.name in raw
        for w in anims:
            assert w["file"].endswith(".webp")
            assert w["file"].startswith(a.name.replace(" ", "_"))


async def test_ids_are_upstreams_own(client, bound):
    """Captured, not invented, so a document of ours diffs against a capture."""
    from skylight_local import avatar_catalog
    assert avatar_catalog.identifier(avatar_catalog.get("raccoon")) == 37
    assert avatar_catalog.identifier(avatar_catalog.get("comet")) == 147
    assert avatar_catalog.identifier(avatar_catalog.get("sprout")) == 148
    assert avatar_catalog.get("disney_comet") is avatar_catalog.get("comet")
