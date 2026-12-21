"""
Lists with sections.

The fiddly part is `position`: 1-based and contiguous *within a section*, and it
has to stay that way through appends, moves, section changes and deletes.
"""
from __future__ import annotations

import pytest


async def _make_list(client, hdr, name, **kw):
    body = {"label": "Groceries", **kw}
    r = await client.post(f"/hq/frames/{name}/lists", headers=hdr, json=body)
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


async def _add(client, hdr, lid, label, section=None, status="pending"):
    r = await client.post("/hq/list_items", headers=hdr, json={
        "list_id": int(lid), "label": label, "section": section, "status": status})
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


async def _items(client, hdr, name, lid):
    """[(label, section, position)] in served order."""
    r = await client.get(f"/hq/frames/{name}/lists/{lid}", headers=hdr)
    assert r.status_code == 200, r.text
    return [(i["attributes"]["label"], i["attributes"]["section"],
             i["attributes"]["position"]) for i in r.json()["included"]]


# ---- lists CRUD -------------------------------------------------------------

async def test_list_crud_roundtrip(client, bound):
    name, _t, hdr = bound
    r = await client.post(f"/hq/frames/{name}/lists", headers=hdr,
                          json={"label": "Grocery List", "color": "#B6E085",
                                "kind": "shopping", "default_grocery_list": True})
    assert r.status_code == 200, r.text
    attrs = r.json()["data"]["attributes"]
    assert attrs["label"] == "Grocery List"
    assert attrs["kind"] == "shopping"
    assert attrs["default_grocery_list"] is True
    assert attrs["hide_on_device"] is False
    assert attrs["draft"] is False
    lid = r.json()["data"]["id"]

    r = await client.get(f"/hq/frames/{name}/lists", headers=hdr)
    assert [d["attributes"]["label"] for d in r.json()["data"]] == ["Grocery List"]
    assert r.json()["data"][0]["type"] == "list"

    r = await client.patch(f"/hq/frames/{name}/lists/{lid}", headers=hdr,
                           json={"label": "Food", "hide_on_device": True})
    assert r.json()["data"]["attributes"]["label"] == "Food"
    assert r.json()["data"]["attributes"]["hide_on_device"] is True

    r = await client.delete(f"/hq/frames/{name}/lists/{lid}", headers=hdr)
    assert r.status_code == 200
    r = await client.get(f"/hq/frames/{name}/lists", headers=hdr)
    assert r.json()["data"] == []


@pytest.mark.parametrize("sent,stored", [
    ("shopping", "shopping"),   # the two values the wire actually carries
    ("to_do", "to_do"),
    ("grocery", "shopping"),    # UI wording, aliased
    ("other", "to_do"),
])
async def test_kinds_are_normalised_to_wire_values(client, bound, sent, stored):
    name, _t, hdr = bound
    r = await client.post(f"/hq/frames/{name}/lists", headers=hdr,
                          json={"label": sent, "kind": sent})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["kind"] == stored


async def test_grocery_alias_round_trips_as_shopping(client, bound):
    """The device only ever sees `shopping`, whatever the caller called it."""
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name, kind="grocery")

    doc = (await client.get(f"/hq/frames/{name}/lists/{lid}", headers=hdr)).json()
    assert doc["data"]["attributes"]["kind"] == "shopping"
    doc = (await client.get(f"/hq/frames/{name}/lists", headers=hdr)).json()
    assert [d["attributes"]["kind"] for d in doc["data"]] == ["shopping"]

    # ...and on the way back out of a PATCH too
    r = await client.patch(f"/hq/frames/{name}/lists/{lid}", headers=hdr,
                           json={"kind": "grocery"})
    assert r.json()["data"]["attributes"]["kind"] == "shopping"
    r = await client.patch(f"/hq/frames/{name}/lists/{lid}", headers=hdr,
                           json={"kind": "other"})
    assert r.json()["data"]["attributes"]["kind"] == "to_do"


async def test_invalid_kind_rejected(client, bound):
    name, _t, hdr = bound
    r = await client.post(f"/hq/frames/{name}/lists", headers=hdr,
                          json={"label": "Nope", "kind": "chore_chart"})
    assert r.status_code == 422
    r = await client.post(f"/hq/frames/{name}/lists", headers=hdr, json={"label": "Ok"})
    lid = r.json()["data"]["id"]
    r = await client.patch(f"/hq/frames/{name}/lists/{lid}", headers=hdr,
                           json={"kind": "chore_chart"})
    assert r.status_code == 422


async def test_list_label_required(client, bound):
    name, _t, hdr = bound
    r = await client.post(f"/hq/frames/{name}/lists", headers=hdr, json={"label": "  "})
    assert r.status_code == 422


async def test_deleting_a_list_takes_its_items(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    iid = await _add(client, hdr, lid, "Milk")
    await client.delete(f"/hq/frames/{name}/lists/{lid}", headers=hdr)

    r = await client.patch(f"/hq/list_items/{iid}", headers=hdr, json={"label": "x"})
    assert r.status_code == 404


# ---- document shape ---------------------------------------------------------

async def test_items_in_included_and_sections_in_meta(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name, kind="shopping")
    await _add(client, hdr, lid, "Milk")
    await _add(client, hdr, lid, "Bread", section="Bakery")
    await _add(client, hdr, lid, "Cheese", section="Dairy")

    r = await client.get(f"/hq/frames/{name}/lists/{lid}", headers=hdr)
    doc = r.json()
    assert doc["meta"]["sections"] == ["Bakery", "Dairy"]
    assert {i["type"] for i in doc["included"]} == {"list_item"}
    assert [i["attributes"]["label"] for i in doc["included"]] == \
        ["Milk", "Bread", "Cheese"]
    # relationship ids line up with `included`, and ids are strings on the wire
    rel = [d["id"] for d in doc["data"]["relationships"]["list_items"]["data"]]
    assert rel == [i["id"] for i in doc["included"]]
    assert all(isinstance(i, str) for i in rel)
    # each item points back at its list
    assert {i["relationships"]["list"]["data"]["id"] for i in doc["included"]} == {lid}

    # the collection carries the same items but NO document meta: the captured
    # response is exactly {data, included}, and the client reads this call with
    # RetrieveListsResponse, which has no `meta` field at all.
    r = await client.get(f"/hq/frames/{name}/lists", headers=hdr)
    coll = r.json()
    assert set(coll.keys()) == {"data", "included"}
    assert [i["attributes"]["label"] for i in coll["included"]] == \
        ["Milk", "Bread", "Cheese"]
    assert len(r.json()["included"]) == 3


async def test_collection_scopes_items_to_their_own_list(client, bound):
    name, _t, hdr = bound
    a = await _make_list(client, hdr, name)
    b = await _make_list(client, hdr, name, label="Chores", kind="to_do")
    await _add(client, hdr, a, "Milk")
    await _add(client, hdr, b, "Vacuum")

    doc = (await client.get(f"/hq/frames/{name}/lists", headers=hdr)).json()
    by_id = {d["id"]: [x["id"] for x in d["relationships"]["list_items"]["data"]]
             for d in doc["data"]}
    assert len(by_id[a]) == 1 and len(by_id[b]) == 1
    assert by_id[a] != by_id[b]


# ---- positions --------------------------------------------------------------

async def test_append_positions_are_per_section(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    await _add(client, hdr, lid, "Milk")
    await _add(client, hdr, lid, "Eggs")
    await _add(client, hdr, lid, "Bread", section="Bakery")
    await _add(client, hdr, lid, "Buns", section="Bakery")

    assert await _items(client, hdr, name, lid) == [
        ("Milk", None, 1), ("Eggs", None, 2),
        ("Bread", "Bakery", 1), ("Buns", "Bakery", 2),
    ]


async def test_reorder_within_a_section(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    a = await _add(client, hdr, lid, "A")
    _b = await _add(client, hdr, lid, "B")
    c = await _add(client, hdr, lid, "C")

    # C after A  ->  A, C, B
    r = await client.post(f"/hq/list_items/{c}/move", headers=hdr,
                          json={"after_item_id": int(a), "section": None})
    assert r.status_code == 200, r.text
    assert await _items(client, hdr, name, lid) == [
        ("A", None, 1), ("C", None, 2), ("B", None, 3)]

    # null anchor -> to the front
    r = await client.post(f"/hq/list_items/{_b}/move", headers=hdr,
                          json={"after_item_id": None, "section": None})
    assert r.status_code == 200, r.text
    assert await _items(client, hdr, name, lid) == [
        ("B", None, 1), ("A", None, 2), ("C", None, 3)]

    # move to the very end
    await client.post(f"/hq/list_items/{_b}/move", headers=hdr,
                      json={"after_item_id": int(c), "section": None})
    assert await _items(client, hdr, name, lid) == [
        ("A", None, 1), ("C", None, 2), ("B", None, 3)]


async def test_move_across_sections_renumbers_both(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name, kind="shopping")
    _a = await _add(client, hdr, lid, "A", section="Dairy")
    b = await _add(client, hdr, lid, "B", section="Dairy")
    _c = await _add(client, hdr, lid, "C", section="Dairy")
    d = await _add(client, hdr, lid, "D", section="Bakery")

    # B: Dairy[2] -> Bakery, after D
    r = await client.post(f"/hq/list_items/{b}/move", headers=hdr,
                          json={"after_item_id": int(d), "section": "Bakery"})
    assert r.status_code == 200, r.text
    assert await _items(client, hdr, name, lid) == [
        ("D", "Bakery", 1), ("B", "Bakery", 2),   # target closed up around B
        ("A", "Dairy", 1), ("C", "Dairy", 2),     # source has no gap at 2
    ]

    # and out of every section entirely
    await client.post(f"/hq/list_items/{b}/move", headers=hdr,
                      json={"after_item_id": None, "section": None})
    assert await _items(client, hdr, name, lid) == [
        ("B", None, 1), ("D", "Bakery", 1), ("A", "Dairy", 1), ("C", "Dairy", 2)]


async def test_move_anchor_must_be_in_the_target_section(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    a = await _add(client, hdr, lid, "A", section="Dairy")
    b = await _add(client, hdr, lid, "B", section="Bakery")

    r = await client.post(f"/hq/list_items/{b}/move", headers=hdr,
                          json={"after_item_id": int(a), "section": "Bakery"})
    assert r.status_code == 422

    other = await _make_list(client, hdr, name, label="Other")
    z = await _add(client, hdr, other, "Z")
    r = await client.post(f"/hq/list_items/{b}/move", headers=hdr,
                          json={"after_item_id": int(z)})
    assert r.status_code == 422


async def test_patch_section_appends_and_closes_the_gap(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    _a = await _add(client, hdr, lid, "A")
    b = await _add(client, hdr, lid, "B")
    _c = await _add(client, hdr, lid, "C")
    await _add(client, hdr, lid, "D", section="Dairy")

    r = await client.patch(f"/hq/list_items/{b}", headers=hdr,
                           json={"label": "B!", "status": "completed",
                                 "section": "Dairy"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["status"] == "completed"
    assert await _items(client, hdr, name, lid) == [
        ("A", None, 1), ("C", None, 2), ("D", "Dairy", 1), ("B!", "Dairy", 2)]


async def test_bulk_destroy_renumbers_each_touched_section(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    _a = await _add(client, hdr, lid, "A")
    b = await _add(client, hdr, lid, "B")
    _c = await _add(client, hdr, lid, "C")
    d = await _add(client, hdr, lid, "D", section="Dairy")
    _e = await _add(client, hdr, lid, "E", section="Dairy")

    r = await client.post("/hq/list_items/bulk_destroy", headers=hdr,
                          json={"ids": [int(b), int(d)]})
    assert r.status_code == 200, r.text
    assert await _items(client, hdr, name, lid) == [
        ("A", None, 1), ("C", None, 2), ("E", "Dairy", 1)]


async def test_bulk_update_section(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name, kind="shopping")
    a = await _add(client, hdr, lid, "A")
    _b = await _add(client, hdr, lid, "B")
    c = await _add(client, hdr, lid, "C")
    await _add(client, hdr, lid, "Z", section="Dairy")

    r = await client.post("/hq/list_items/bulk_update_section", headers=hdr,
                          json={"item_ids": [int(c), int(a)], "section": "Dairy"})
    assert r.status_code == 200, r.text
    # appended in the order given, source section closed up
    assert await _items(client, hdr, name, lid) == [
        ("B", None, 1), ("Z", "Dairy", 1), ("C", "Dairy", 2), ("A", "Dairy", 3)]

    # and back out of the section
    await client.post("/hq/list_items/bulk_update_section", headers=hdr,
                      json={"item_ids": [int(a)], "section": None})
    assert await _items(client, hdr, name, lid) == [
        ("B", None, 1), ("A", None, 2), ("Z", "Dairy", 1), ("C", "Dairy", 2)]


async def test_clear_completed(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    await _add(client, hdr, lid, "A")
    b = await _add(client, hdr, lid, "B")
    await _add(client, hdr, lid, "C")
    d = await _add(client, hdr, lid, "D", section="Dairy")
    await _add(client, hdr, lid, "E", section="Dairy")

    for iid in (b, d):
        await client.patch(f"/hq/list_items/{iid}", headers=hdr,
                           json={"status": "completed"})

    r = await client.post(f"/hq/frames/{name}/lists/{lid}/clear_completed", headers=hdr)
    assert r.status_code == 200, r.text
    assert [i["attributes"]["label"] for i in r.json()["included"]] == ["A", "C", "E"]
    assert await _items(client, hdr, name, lid) == [
        ("A", None, 1), ("C", None, 2), ("E", "Dairy", 1)]


async def test_positions_stay_contiguous_through_a_churn(client, bound):
    """Belt and braces: no gaps, no duplicates, in any section, ever."""
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name, kind="shopping")
    ids = []
    for n in range(6):
        ids.append(await _add(client, hdr, lid, f"i{n}",
                              section=(None, "Dairy", "Bakery")[n % 3]))

    await client.post(f"/hq/list_items/{ids[0]}/move", headers=hdr,
                      json={"after_item_id": int(ids[4]), "section": "Dairy"})
    await client.post(f"/hq/list_items/{ids[5]}/move", headers=hdr,
                      json={"after_item_id": None, "section": None})
    await client.post("/hq/list_items/bulk_update_section", headers=hdr,
                      json={"item_ids": [int(ids[1])], "section": "Bakery"})
    await client.post("/hq/list_items/bulk_destroy", headers=hdr,
                      json={"ids": [int(ids[2])]})
    await client.patch(f"/hq/list_items/{ids[3]}", headers=hdr,
                       json={"section": "Dairy"})

    per_section: dict[str | None, list[int]] = {}
    for _label, section, position in await _items(client, hdr, name, lid):
        per_section.setdefault(section, []).append(position)
    assert per_section, "expected surviving items"
    for section, positions in per_section.items():
        assert sorted(positions) == list(range(1, len(positions) + 1)), section


# ---- conditional GETs -------------------------------------------------------

async def test_304_on_unchanged_etag(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    await _add(client, hdr, lid, "Milk")

    for url in (f"/hq/frames/{name}/lists", f"/hq/frames/{name}/lists/{lid}"):
        first = await client.get(url, headers=hdr)
        assert first.status_code == 200
        etag = first.headers["etag"]
        assert etag

        again = await client.get(url, headers={**hdr, "If-None-Match": etag})
        assert again.status_code == 304
        assert again.headers["etag"] == etag
        assert not again.content

        # weak validators and multi-value headers still match
        weak = await client.get(url, headers={**hdr, "If-None-Match": f'W/{etag}'})
        assert weak.status_code == 304

        # a change invalidates it
        await _add(client, hdr, lid, "Eggs")
        after = await client.get(url, headers={**hdr, "If-None-Match": etag})
        assert after.status_code == 200
        assert after.headers["etag"] != etag


# ---- auth / isolation -------------------------------------------------------

async def test_auth_required(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    for method, url in (("get", f"/hq/frames/{name}/lists"),
                        ("get", f"/hq/frames/{name}/lists/{lid}"),
                        ("post", f"/hq/frames/{name}/lists"),
                        ("post", "/hq/list_items"),
                        ("post", "/hq/list_items/bulk_destroy"),
                        ("post", "/hq/list_items/bulk_update_section")):
        r = await client.request(method.upper(), url, json={})
        assert r.status_code == 401, (method, url)


async def test_frame_name_mismatch_is_served_from_the_token(client, bound):
    """
    The path name is advisory; the token decides. **This test used to assert
    403** and the behaviour it protected caused a production outage (#104).

    A device caches its name at bind time and sends it on every call. Renaming a
    frame — reachable from the web app since #80 — left both live devices
    calling themselves by names the server no longer knew, and every list read
    and write 403'd with nothing on the device able to learn the new name.
    `frames.py` had already dropped the same check for the same reason; this
    module kept it.

    Nothing is given up: each handler works on the frame resolved from the
    token, and none looks a frame up by the path segment, so presenting another
    name never reached another frame's data — it only refused to serve your own.
    Isolation is asserted by `test_other_households_rows_are_404`
    and by the 401 case in `tests/test_stale_frame_name.py`.
    """
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    other = f"{name}-not-me"
    assert (await client.get(f"/hq/frames/{other}/lists", headers=hdr)).status_code == 200
    assert (await client.get(f"/hq/frames/{other}/lists/{lid}",
                             headers=hdr)).status_code == 200
    assert (await client.post(f"/hq/frames/{other}/lists", headers=hdr,
                              json={"label": "x"})).status_code == 200
    assert (await client.post(f"/hq/frames/{other}/lists/{lid}/clear_completed",
                              headers=hdr)).status_code == 200
    assert (await client.delete(f"/hq/frames/{other}/lists/{lid}",
                                headers=hdr)).status_code == 200


async def test_other_households_rows_are_404(client, bound):
    """Ownership, not existence: a real row in another household is still 404."""
    name, _t, hdr = bound
    from skylight_local import db as dbmod
    from skylight_local.models import Household, ListItem, ListModel

    async with dbmod.sessionmaker()() as s:
        hh = Household(name="Someone Else")
        s.add(hh)
        await s.commit()
        await s.refresh(hh)
        lst = ListModel(household_id=hh.id, label="Theirs")
        s.add(lst)
        await s.commit()
        await s.refresh(lst)
        item = ListItem(list_id=lst.id, label="Secret", position=1)
        s.add(item)
        await s.commit()
        await s.refresh(item)
        foreign_list, foreign_item = lst.id, item.id

    assert (await client.get(f"/hq/frames/{name}/lists/{foreign_list}",
                             headers=hdr)).status_code == 404
    assert (await client.patch(f"/hq/frames/{name}/lists/{foreign_list}",
                               headers=hdr, json={"label": "mine now"})).status_code == 404
    assert (await client.delete(f"/hq/frames/{name}/lists/{foreign_list}",
                                headers=hdr)).status_code == 404
    assert (await client.post("/hq/list_items", headers=hdr,
                              json={"list_id": foreign_list,
                                    "label": "x"})).status_code == 404
    assert (await client.patch(f"/hq/list_items/{foreign_item}", headers=hdr,
                               json={"label": "x"})).status_code == 404
    assert (await client.post(f"/hq/list_items/{foreign_item}/move", headers=hdr,
                              json={"after_item_id": None})).status_code == 404
    assert (await client.post("/hq/list_items/bulk_destroy", headers=hdr,
                              json={"ids": [foreign_item]})).status_code == 404

    # nothing leaked, nothing was destroyed
    assert (await client.get(f"/hq/frames/{name}/lists", headers=hdr)).json()["data"] == []
    async with dbmod.sessionmaker()() as s:
        assert await s.get(ListItem, foreign_item) is not None


async def test_missing_ids_are_404(client, bound):
    name, _t, hdr = bound
    assert (await client.get(f"/hq/frames/{name}/lists/99999",
                             headers=hdr)).status_code == 404
    assert (await client.patch("/hq/list_items/99999", headers=hdr,
                               json={"label": "x"})).status_code == 404


async def test_item_requires_list_id_and_label(client, bound):
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name)
    assert (await client.post("/hq/list_items", headers=hdr,
                              json={"label": "x"})).status_code == 422
    assert (await client.post("/hq/list_items", headers=hdr,
                              json={"list_id": int(lid), "label": " "})).status_code == 422


async def test_lists_collection_has_no_document_meta(client, bound):
    """
    The collection response is exactly {data, included} -- the captured
    upstream response has no `meta`, and the client deserializes this call
    with RetrieveListsResponse, which declares only those two fields.

    (`meta.sections` on the collection was a guess. The single-list call is
    different: GeneralListResponse does declare a nullable ListMeta.)
    """
    name, _t, hdr = bound
    doc = (await client.get(f"/hq/frames/{name}/lists", headers=hdr)).json()
    assert set(doc.keys()) == {"data", "included"}, \
        f"collection must be {{data, included}}, got {sorted(doc)}"


async def test_single_list_still_carries_meta_sections(client, bound):
    """GeneralListResponse declares a nullable ListMeta, so this call keeps it."""
    name, _t, hdr = bound
    lid = await _make_list(client, hdr, name, kind="shopping")
    await _add(client, hdr, lid, "Bread", section="Bakery")
    doc = (await client.get(f"/hq/frames/{name}/lists/{lid}", headers=hdr)).json()
    assert doc["meta"]["sections"] == ["Bakery"]
