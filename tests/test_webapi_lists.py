"""
Lists on `/api/v1`, and the rules it now shares with the frame (#51).

The point of most of these is not that the web API grew endpoints, but that the
two surfaces stopped disagreeing. `services/lists.py` owns positions, sections
and renumbering; before it existed this surface appended `max(position) + 1`
across the whole list while `/hq` kept a contiguous run *inside each section*.
"""
from __future__ import annotations


async def make_list(client, web, label="Groceries", **body):
    r = await client.post("/api/v1/lists", headers=web,
                          json={"label": label, **body})
    assert r.status_code == 201, r.text
    return r.json()


async def add(client, web, list_id, label, section=None):
    r = await client.post(f"/api/v1/lists/{list_id}/items", headers=web,
                          json={"label": label, "section": section})
    assert r.status_code == 201, r.text
    return r.json()


async def items_of(client, web, list_id):
    r = await client.get(f"/api/v1/lists/{list_id}", headers=web)
    assert r.status_code == 200, r.text
    return r.json()["items"]


# ---------------------------------------------------------------------------
# positions — the drift this extraction existed to end
# ---------------------------------------------------------------------------

async def test_append_positions_are_per_section(client, web):
    """
    The rule `/hq` has always had, now true here too.

    This is the regression that motivated #51's lists half: positions used to be
    allocated across the whole list, so the first item in a *new* section got
    whatever number the list had reached rather than 1.
    """
    lst = await make_list(client, web)
    await add(client, web, lst["id"], "Milk")
    await add(client, web, lst["id"], "Eggs")
    first_in_section = await add(client, web, lst["id"], "Nails", section="Hardware")

    assert first_in_section["position"] == 1
    by_section: dict = {}
    for item in await items_of(client, web, lst["id"]):
        by_section.setdefault(item["section"], []).append(item["position"])
    assert by_section[None] == [1, 2]
    assert by_section["Hardware"] == [1]


async def test_delete_closes_the_gap_it_leaves(client, web):
    lst = await make_list(client, web)
    a = await add(client, web, lst["id"], "A")
    b = await add(client, web, lst["id"], "B")
    c = await add(client, web, lst["id"], "C")

    assert (await client.delete(f"/api/v1/lists/items/{b['id']}",
                                headers=web)).status_code == 200

    remaining = await items_of(client, web, lst["id"])
    assert [(i["label"], i["position"]) for i in remaining] == [("A", 1), ("C", 2)]
    assert {i["id"] for i in remaining} == {a["id"], c["id"]}


async def test_reorder_is_stable(client, web):
    """Move C after A; everything keeps a contiguous 1..n run."""
    lst = await make_list(client, web)
    a = await add(client, web, lst["id"], "A")
    await add(client, web, lst["id"], "B")
    c = await add(client, web, lst["id"], "C")

    r = await client.post(f"/api/v1/lists/items/{c['id']}/move", headers=web,
                          json={"after_item_id": a["id"]})
    assert r.status_code == 200, r.text

    assert [(i["label"], i["position"])
            for i in await items_of(client, web, lst["id"])] == [
        ("A", 1), ("C", 2), ("B", 3)]


async def test_move_to_first_in_section(client, web):
    lst = await make_list(client, web)
    await add(client, web, lst["id"], "A")
    b = await add(client, web, lst["id"], "B")

    r = await client.post(f"/api/v1/lists/items/{b['id']}/move", headers=web,
                          json={"after_item_id": None})
    assert r.status_code == 200, r.text
    assert [(i["label"], i["position"])
            for i in await items_of(client, web, lst["id"])] == [("B", 1), ("A", 2)]


async def test_move_across_sections_renumbers_both(client, web):
    lst = await make_list(client, web)
    await add(client, web, lst["id"], "A", section="Aisle 1")
    b = await add(client, web, lst["id"], "B", section="Aisle 1")
    await add(client, web, lst["id"], "C", section="Aisle 2")

    r = await client.post(f"/api/v1/lists/items/{b['id']}/move", headers=web,
                          json={"section": "Aisle 2", "after_item_id": None})
    assert r.status_code == 200, r.text

    rows = {i["label"]: (i["section"], i["position"])
            for i in await items_of(client, web, lst["id"])}
    assert rows == {"A": ("Aisle 1", 1), "B": ("Aisle 2", 1), "C": ("Aisle 2", 2)}


async def test_moving_out_of_a_section_needs_an_explicit_null(client, web):
    """Omitting `section` keeps it; sending `null` is how an item leaves one."""
    lst = await make_list(client, web)
    a = await add(client, web, lst["id"], "A", section="Aisle 1")

    kept = await client.post(f"/api/v1/lists/items/{a['id']}/move", headers=web,
                             json={"after_item_id": None})
    assert kept.json()["section"] == "Aisle 1"

    left = await client.post(f"/api/v1/lists/items/{a['id']}/move", headers=web,
                             json={"section": None, "after_item_id": None})
    assert left.json()["section"] is None


async def test_anchor_must_be_in_the_target_section(client, web):
    lst = await make_list(client, web)
    a = await add(client, web, lst["id"], "A", section="Aisle 1")
    b = await add(client, web, lst["id"], "B", section="Aisle 2")

    r = await client.post(f"/api/v1/lists/items/{b['id']}/move", headers=web,
                          json={"section": "Aisle 2", "after_item_id": a["id"]})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# sections
# ---------------------------------------------------------------------------

async def test_sections_are_derived_and_alphabetical(client, web):
    lst = await make_list(client, web)
    await add(client, web, lst["id"], "Nails", section="Hardware")
    await add(client, web, lst["id"], "Milk")
    await add(client, web, lst["id"], "Beans", section="Aisle 1")

    body = (await client.get(f"/api/v1/lists/{lst['id']}", headers=web)).json()
    assert body["sections"] == ["Aisle 1", "Hardware"]


async def test_patch_section_appends_to_the_end(client, web):
    lst = await make_list(client, web)
    await add(client, web, lst["id"], "A", section="Aisle 1")
    b = await add(client, web, lst["id"], "B")

    r = await client.patch(f"/api/v1/lists/items/{b['id']}", headers=web,
                           json={"section": "Aisle 1"})
    assert r.status_code == 200, r.text
    assert (r.json()["section"], r.json()["position"]) == ("Aisle 1", 2)


async def test_bulk_section_moves_in_the_order_given(client, web):
    lst = await make_list(client, web)
    a = await add(client, web, lst["id"], "A")
    b = await add(client, web, lst["id"], "B")
    c = await add(client, web, lst["id"], "C")

    r = await client.post("/api/v1/lists/items/bulk_section", headers=web,
                          json={"item_ids": [c["id"], a["id"]],
                                "section": "Aisle 1"})
    assert r.status_code == 200, r.text

    rows = {i["label"]: (i["section"], i["position"])
            for i in await items_of(client, web, lst["id"])}
    assert rows == {"C": ("Aisle 1", 1), "A": ("Aisle 1", 2), "B": (None, 1)}


async def test_bulk_destroy_renumbers_what_is_left(client, web):
    lst = await make_list(client, web)
    a = await add(client, web, lst["id"], "A")
    b = await add(client, web, lst["id"], "B")
    c = await add(client, web, lst["id"], "C")

    r = await client.post("/api/v1/lists/items/bulk_destroy", headers=web,
                          json={"item_ids": [a["id"], b["id"]]})
    assert r.status_code == 200, r.text
    assert sorted(r.json()["deleted"]) == sorted([a["id"], b["id"]])

    assert [(i["label"], i["position"])
            for i in await items_of(client, web, lst["id"])] == [("C", 1)]


async def test_bulk_ops_cannot_reach_another_household(client, web, app):
    """An id from outside the household is a 404, not a silent skip."""
    r = await client.post("/api/v1/lists/items/bulk_destroy", headers=web,
                          json={"item_ids": [9999]})
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# list-level operations
# ---------------------------------------------------------------------------

async def test_clear_completed_drops_and_renumbers(client, web):
    lst = await make_list(client, web)
    a = await add(client, web, lst["id"], "A")
    b = await add(client, web, lst["id"], "B")
    await add(client, web, lst["id"], "C")

    for item in (a, b):
        await client.patch(f"/api/v1/lists/items/{item['id']}", headers=web,
                           json={"status": "completed"})

    r = await client.post(f"/api/v1/lists/{lst['id']}/clear_completed",
                          headers=web)
    assert r.status_code == 200, r.text
    assert [(i["label"], i["position"]) for i in r.json()["items"]] == [("C", 1)]


async def test_rename_and_recolour(client, web):
    lst = await make_list(client, web, label="Old")
    r = await client.patch(f"/api/v1/lists/{lst['id']}", headers=web,
                           json={"label": "New", "color": "#123456"})
    assert r.status_code == 200, r.text
    assert (r.json()["label"], r.json()["color"]) == ("New", "#123456")


async def test_only_one_default_grocery_list(client, web):
    """
    Nominating one clears the other.

    Nothing enforced this before, and `add_recipe_to_grocery_list` picks the
    first row claiming to be the default — so a second one did not fail, it just
    made "the grocery list" mean whichever happened to be older.
    """
    first = await make_list(client, web, label="Groceries",
                            default_grocery_list=True)
    second = await make_list(client, web, label="Costco")

    r = await client.patch(f"/api/v1/lists/{second['id']}", headers=web,
                           json={"default_grocery_list": True})
    assert r.status_code == 200, r.text
    assert r.json()["default_grocery_list"] is True

    rows = {l["id"]: l for l in (await client.get("/api/v1/lists",
                                                  headers=web)).json()}
    assert rows[first["id"]]["default_grocery_list"] is False
    assert rows[second["id"]]["default_grocery_list"] is True


async def test_bad_kind_is_422_with_the_alias_accepted(client, web):
    assert (await client.post("/api/v1/lists", headers=web,
                              json={"label": "X", "kind": "sideways"})
            ).status_code == 422
    aliased = await make_list(client, web, label="Y", kind="grocery")
    assert aliased["kind"] == "shopping"


async def test_unknown_list_and_item_are_404(client, web):
    assert (await client.get("/api/v1/lists/9999", headers=web)).status_code == 404
    assert (await client.patch("/api/v1/lists/items/9999", headers=web,
                               json={"label": "x"})).status_code == 404


# ---------------------------------------------------------------------------
# the two surfaces, on the same rows
# ---------------------------------------------------------------------------

async def test_frame_and_browser_agree_on_positions(client, web, bound):
    """
    The regression test for the drift itself.

    An item added in the browser and one added on the panel land in the same
    contiguous run, and `/hq` sees exactly what `/api/v1` does.
    """
    name, _token, hdr = bound
    lst = await make_list(client, web, label="Shared")

    await add(client, web, lst["id"], "from-browser")
    made = await client.post(f"/hq/frames/{name}/lists/{lst['id']}/list_items",
                             headers=hdr, json={"label": "from-panel"})
    assert made.status_code == 200, made.text

    web_rows = [(i["label"], i["position"])
                for i in await items_of(client, web, lst["id"])]
    hq = (await client.get(f"/hq/frames/{name}/lists/{lst['id']}",
                           headers=hdr)).json()
    hq_rows = [(i["attributes"]["label"], i["attributes"]["position"])
               for i in hq["included"]]

    assert web_rows == [("from-browser", 1), ("from-panel", 2)]
    assert sorted(hq_rows) == sorted(web_rows)


async def test_sections_match_hq_meta(client, web, bound):
    name, _token, hdr = bound
    lst = await make_list(client, web, label="Shared")
    await add(client, web, lst["id"], "Nails", section="Hardware")
    await add(client, web, lst["id"], "Beans", section="Aisle 1")

    web_sections = (await client.get(f"/api/v1/lists/{lst['id']}",
                                     headers=web)).json()["sections"]
    hq = (await client.get(f"/hq/frames/{name}/lists/{lst['id']}",
                           headers=hdr)).json()
    assert web_sections == hq["meta"]["sections"] == ["Aisle 1", "Hardware"]
