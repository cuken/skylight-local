"""
Meals: categories, recipes (Recipe Box) and sittings (a recipe on a date).

The distinction that matters throughout: a recipe has no date, a sitting does.
"""
from __future__ import annotations

import datetime as dt

import pytest
import pytest_asyncio

from skylight_local import db as dbmod
from skylight_local.models import Household, ListItem, ListModel


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

async def make_category(client, hdr, label="Dinner", **kw):
    r = await client.post("/hq/meals/categories", headers=hdr,
                          json={"label": label, **kw})
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


async def make_recipe(client, hdr, summary="Pizza", **kw):
    r = await client.post("/hq/meals/recipes", headers=hdr,
                          json={"summary": summary, **kw})
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


async def make_sitting(client, hdr, cid, date="2026-08-07", **kw):
    """
    Create a sitting and return its id.

    The POST answers with a `SittingsListResponse` — `data` is a list, not the
    created object (#182) — so the new sitting is picked out of the window by
    date. `date_min`/`date_max` are sent because that is what the client sends
    and what makes the response contain anything at all.
    """
    r = await client.post(
        f"/hq/meals/sittings?date_min={date}&date_max={date}", headers=hdr,
        json={"date": date, "meal_category_id": int(cid), **kw})
    assert r.status_code == 200, r.text
    rows = r.json()["data"]
    assert isinstance(rows, list), "the client requires a list here"
    return rows[-1]["id"]


@pytest_asyncio.fixture
async def grocery_list(app, household):
    """The household's default grocery list, plus one item already on it."""
    async with dbmod.sessionmaker()() as s:
        lst = ListModel(household_id=household.id, label="Grocery List",
                        kind="grocery", default_grocery_list=True)
        s.add(lst)
        await s.commit()
        await s.refresh(lst)
        s.add(ListItem(list_id=lst.id, label="Coffee", position=1))
        await s.commit()
        return lst.id


# --------------------------------------------------------------------------
# meal categories
# --------------------------------------------------------------------------

async def test_category_crud_roundtrip(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/meals/categories", headers=hdr,
                          json={"label": "Breakfast", "color": "#A8D4D3"})
    assert r.status_code == 200, r.text
    attrs = r.json()["data"]["attributes"]
    assert r.json()["data"]["type"] == "meal_category"
    assert set(attrs) == {"color", "label", "enabled", "position"}
    assert (attrs["label"], attrs["color"], attrs["enabled"]) == (
        "Breakfast", "#A8D4D3", True)
    cid = r.json()["data"]["id"]

    r = await client.get("/hq/meals/categories", headers=hdr)
    assert [c["attributes"]["label"] for c in r.json()["data"]] == ["Breakfast"]

    # EditMealCategoryRequest: label, color, enabled.
    r = await client.patch(f"/hq/meals/categories/{cid}", headers=hdr,
                           json={"label": "Brunch", "color": "#F66951",
                                 "enabled": False})
    attrs = r.json()["data"]["attributes"]
    assert (attrs["label"], attrs["color"], attrs["enabled"]) == (
        "Brunch", "#F66951", False)

    r = await client.delete(f"/hq/meals/categories/{cid}", headers=hdr)
    assert r.status_code == 200
    assert (await client.get("/hq/meals/categories", headers=hdr)).json()["data"] == []


async def test_category_position_autoincrements(client, bound):
    _n, _t, hdr = bound
    for label in ("Breakfast", "Lunch", "Dinner"):
        await make_category(client, hdr, label)
    data = (await client.get("/hq/meals/categories", headers=hdr)).json()["data"]
    assert [c["attributes"]["position"] for c in data] == [0, 1, 2]


async def test_category_label_required(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/meals/categories", headers=hdr, json={"label": "  "})
    assert r.status_code == 422


async def test_at_most_four_enabled_categories(client, bound):
    _n, _t, hdr = bound
    for label in ("Breakfast", "Lunch", "Dinner", "Snack"):
        await make_category(client, hdr, label)

    r = await client.post("/hq/meals/categories", headers=hdr, json={"label": "Fifth"})
    assert r.status_code == 422
    assert "4" in r.json()["detail"]["errors"][0]

    # A disabled fifth is fine, and re-enabling it is what's blocked.
    fifth = await make_category(client, hdr, "Fifth", enabled=False)
    r = await client.patch(f"/hq/meals/categories/{fifth}", headers=hdr,
                           json={"enabled": True})
    assert r.status_code == 422

    # Free a slot and it goes through.
    first = (await client.get("/hq/meals/categories", headers=hdr)).json()["data"][0]["id"]
    await client.patch(f"/hq/meals/categories/{first}", headers=hdr,
                       json={"enabled": False})
    r = await client.patch(f"/hq/meals/categories/{fifth}", headers=hdr,
                           json={"enabled": True})
    assert r.status_code == 200


async def test_category_delete_in_use_requires_reassignment(client, bound):
    _n, _t, hdr = bound
    a = await make_category(client, hdr, "Dinner")
    b = await make_category(client, hdr, "Supper")
    await make_sitting(client, hdr, a, summary="Pizza")

    r = await client.request("DELETE", f"/hq/meals/categories/{a}", headers=hdr, json={})
    assert r.status_code == 422

    r = await client.request("DELETE", f"/hq/meals/categories/{a}", headers=hdr,
                             json={"reassign_to_meal_category_id": int(b)})
    assert r.status_code == 200
    data = (await client.get("/hq/meals/sittings", headers=hdr)).json()["data"]
    assert data[0]["relationships"]["meal_category"]["data"]["id"] == b


# --------------------------------------------------------------------------
# recipes
# --------------------------------------------------------------------------

async def test_recipe_crud_roundtrip(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Breakfast")

    r = await client.post("/hq/meals/recipes", headers=hdr, json={
        "summary": "Milk & Cereal",
        "description": "Ingredients:\n- Cereal\n- Milk\n\nInstructions:\n1. Pour.\n",
        "meal_category_id": int(cid),
    })
    assert r.status_code == 200, r.text
    body = r.json()["data"]
    assert body["type"] == "meal_recipe"
    assert set(body["attributes"]) == {"summary", "description", "draft"}
    assert body["relationships"]["meal_category"]["data"]["id"] == cid
    rid = body["id"]

    r = await client.get(f"/hq/meals/recipes/{rid}", headers=hdr)
    assert r.json()["data"]["attributes"]["summary"] == "Milk & Cereal"

    r = await client.get("/hq/meals/recipes", headers=hdr)
    assert [x["id"] for x in r.json()["data"]] == [rid]

    r = await client.patch(f"/hq/meals/recipes/{rid}", headers=hdr,
                           json={"summary": "Cereal", "draft": True})
    assert r.json()["data"]["attributes"]["summary"] == "Cereal"
    assert r.json()["data"]["attributes"]["draft"] is True

    r = await client.delete(f"/hq/meals/recipes/{rid}", headers=hdr)
    assert r.status_code == 200
    assert (await client.get("/hq/meals/recipes", headers=hdr)).json()["data"] == []


async def test_recipe_summary_required(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/meals/recipes", headers=hdr, json={"summary": ""})
    assert r.status_code == 422


async def test_recipe_is_not_a_sitting(client, bound):
    """Creating a recipe plans nothing — the Recipe Box has no dates."""
    _n, _t, hdr = bound
    await make_category(client, hdr, "Dinner")
    await make_recipe(client, hdr, "Pizza")
    assert (await client.get("/hq/meals/sittings", headers=hdr)).json()["data"] == []


async def test_recipe_edit_does_not_cascade_by_default(client, bound):
    """
    A sitting is a snapshot taken when the meal was planned. Editing the recipe
    must leave already-planned meals alone unless explicitly asked.
    """
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    rid = await make_recipe(client, hdr, "Pizza", description="Dough and cheese")
    sid = await make_sitting(client, hdr, cid, meal_recipe_id=int(rid))

    # Sitting copied summary/description from the recipe at planning time.
    data = (await client.get(f"/hq/meals/sittings/{sid}/instances", headers=hdr)).json()
    assert data["data"][0]["attributes"]["summary"] == "Pizza"

    r = await client.patch(f"/hq/meals/recipes/{rid}", headers=hdr,
                           json={"summary": "Deep-dish Pizza",
                                 "description": "Now with more cheese"})
    assert r.status_code == 200
    assert r.json()["meta"]["updated_sitting_ids"] == []

    attrs = (await client.get(f"/hq/meals/sittings/{sid}/instances",
                              headers=hdr)).json()["data"][0]["attributes"]
    assert attrs["summary"] == "Pizza"
    assert attrs["description"] == "Dough and cheese"


async def test_recipe_edit_cascades_when_asked(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    rid = await make_recipe(client, hdr, "Pizza", description="Dough and cheese")
    sid = await make_sitting(client, hdr, cid, meal_recipe_id=int(rid))

    r = await client.patch(f"/hq/meals/recipes/{rid}", headers=hdr,
                           json={"summary": "Deep-dish Pizza",
                                 "update_planned_sittings": True})
    assert r.json()["meta"]["updated_sitting_ids"] == [int(sid)]

    attrs = (await client.get(f"/hq/meals/sittings/{sid}/instances",
                              headers=hdr)).json()["data"][0]["attributes"]
    assert attrs["summary"] == "Deep-dish Pizza"
    # description wasn't in the PATCH, so it isn't cascaded either.
    assert attrs["description"] == "Dough and cheese"


async def test_delete_recipe_removes_planned_sittings(client, bound):
    """`DeleteRecipeResponse.Meta.deleted_sitting_ids` implies the cascade."""
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    rid = await make_recipe(client, hdr, "Pizza")
    sid = await make_sitting(client, hdr, cid, meal_recipe_id=int(rid))
    other = await make_sitting(client, hdr, cid, summary="Leftovers")

    r = await client.delete(f"/hq/meals/recipes/{rid}", headers=hdr)
    assert r.json()["meta"]["deleted_sitting_ids"] == [int(sid)]

    left = (await client.get("/hq/meals/sittings", headers=hdr)).json()["data"]
    assert [x["id"] for x in left] == [other]


# --------------------------------------------------------------------------
# add_to_grocery_list
# --------------------------------------------------------------------------

async def test_add_to_grocery_list_from_description(client, bound, grocery_list):
    """Captured recipes keep ingredients in the `Ingredients:` block of `description`."""
    _n, _t, hdr = bound
    rid = await make_recipe(
        client, hdr, "Milk & Cereal",
        description="Ingredients:\n- Cereal\n- Milk\n\nInstructions:\n1. Pour.\n")

    r = await client.post(f"/hq/meals/recipes/{rid}/add_to_grocery_list", headers=hdr)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["attributes"]["label"] for i in body["data"]] == ["Cereal", "Milk"]
    assert body["data"][0]["type"] == "list_item"
    assert body["meta"] == {"list_id": str(grocery_list), "added": 2}
    # Appended after the item already on the list, not renumbered from zero.
    assert [i["attributes"]["position"] for i in body["data"]] == [2, 3]

    from sqlalchemy import select
    async with dbmod.sessionmaker()() as s:
        labels = (await s.execute(
            select(ListItem.label).where(ListItem.list_id == grocery_list)
            .order_by(ListItem.position))).scalars().all()
    assert labels == ["Coffee", "Cereal", "Milk"]


async def test_add_to_grocery_list_prefers_ingredients_column(client, bound,
                                                              grocery_list):
    _n, _t, hdr = bound
    rid = await make_recipe(client, hdr, "Toast",
                            ingredients="- Bread\n- Butter",
                            description="Ingredients:\n- Ignored\n")
    r = await client.post(f"/hq/meals/recipes/{rid}/add_to_grocery_list", headers=hdr)
    assert [i["attributes"]["label"] for i in r.json()["data"]] == ["Bread", "Butter"]


async def test_add_to_grocery_list_with_no_ingredients_is_an_error(client, bound,
                                                                   grocery_list):
    """
    An unreadable recipe must fail loudly (#27).

    This asserted the opposite — "a no-op, not an error" — which is precisely
    the behaviour that made the button look broken: from the device, `200` with
    an empty `data` is indistinguishable from "worked, added nothing", so the
    user taps it repeatedly and nothing ever happens. The error at least says
    what to change.
    """
    _n, _t, hdr = bound
    rid = await make_recipe(client, hdr, "Mystery", description="Just wing it.")
    r = await client.post(f"/hq/meals/recipes/{rid}/add_to_grocery_list", headers=hdr)
    assert r.status_code == 422
    assert "Ingredients:" in r.json()["detail"]["errors"][0]


async def test_add_to_grocery_list_rejects_free_form_prose(client, bound, grocery_list):
    """
    The reported case: a hand-typed recipe with no headings at all.

    The method lines must never be mistaken for ingredients — putting
    "Cut it up" on the shopping list would be worse than refusing.
    """
    _n, _t, hdr = bound
    rid = await make_recipe(client, hdr, "Raw Fish",
                            description="Cut it up\nEat it and enjoy")
    r = await client.post(f"/hq/meals/recipes/{rid}/add_to_grocery_list", headers=hdr)
    assert r.status_code == 422

    # Nothing was written to the list on the way out — the method lines must
    # not land there, and neither must a partial write.
    from sqlalchemy import select
    async with dbmod.sessionmaker()() as s:
        labels = (await s.execute(
            select(ListItem.label).where(ListItem.list_id == grocery_list)
            .order_by(ListItem.position))).scalars().all()
    assert labels == ["Coffee"]                  # only the fixture's own item


async def test_add_to_grocery_list_without_default_list_is_422(client, bound):
    _n, _t, hdr = bound
    rid = await make_recipe(client, hdr, "Pizza",
                            description="Ingredients:\n- Dough\n")
    r = await client.post(f"/hq/meals/recipes/{rid}/add_to_grocery_list", headers=hdr)
    assert r.status_code == 422
    assert "default grocery list" in r.json()["detail"]["errors"][0]


async def test_add_to_grocery_list_ignores_non_default_lists(client, bound, household):
    """A grocery-ish list that isn't flagged as the default doesn't count."""
    _n, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        s.add(ListModel(household_id=household.id, label="Costco", kind="grocery",
                        default_grocery_list=False))
        await s.commit()
    rid = await make_recipe(client, hdr, "Pizza", description="Ingredients:\n- Dough\n")
    r = await client.post(f"/hq/meals/recipes/{rid}/add_to_grocery_list", headers=hdr)
    assert r.status_code == 422


# --------------------------------------------------------------------------
# sittings
# --------------------------------------------------------------------------

async def test_sitting_crud_roundtrip(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    rid = await make_recipe(client, hdr, "Pizza", description="Dough and cheese")

    r = await client.post(
        "/hq/meals/sittings?date_min=2026-08-07&date_max=2026-08-07", headers=hdr,
        json={"date": "2026-08-07", "meal_category_id": int(cid),
              "meal_recipe_id": int(rid), "note": "double batch"})
    assert r.status_code == 200, r.text
    doc = r.json()
    # `SittingsListResponse`: a list plus the window, not the created object.
    # Asserting the old single-object shape is what let #182 through — it
    # pinned what we emit rather than what the device can parse.
    assert isinstance(doc["data"], list) and len(doc["data"]) == 1
    assert doc["meta"]["date_min"] == "2026-08-07"
    assert doc["meta"]["date_max"] == "2026-08-07"
    body = doc["data"][0]
    assert body["type"] == "meal_sitting"
    assert set(body["attributes"]) == {
        "summary", "description", "note", "rrule", "draft", "recurring", "instances"}
    # summary/description copied from the recipe when not supplied
    assert body["attributes"]["summary"] == "Pizza"
    assert body["attributes"]["description"] == "Dough and cheese"
    assert body["attributes"]["instances"] == ["2026-08-07"]
    assert body["attributes"]["recurring"] is False
    assert body["relationships"]["meal_recipe"]["data"]["id"] == rid
    assert body["relationships"]["profiles"] == {"data": []}
    sid = body["id"]

    r = await client.patch(f"/hq/meals/sittings/{sid}", headers=hdr,
                           json={"date": "2026-08-09", "note": "single batch"})
    assert r.json()["data"]["attributes"]["instances"] == ["2026-08-09"]
    assert r.json()["data"]["attributes"]["note"] == "single batch"

    r = await client.delete(f"/hq/meals/sittings/{sid}", headers=hdr)
    assert r.json()["meta"]["deleted_sitting_ids"] == [int(sid)]
    assert (await client.get("/hq/meals/sittings", headers=hdr)).json()["data"] == []


async def test_sitting_without_recipe_needs_a_summary(client, bound):
    """The `add-meals-without-recipes` flag allows a bare summary, not a blank one."""
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    r = await client.post("/hq/meals/sittings", headers=hdr,
                          json={"date": "2026-08-07", "meal_category_id": int(cid)})
    assert r.status_code == 422

    r = await client.post("/hq/meals/sittings", headers=hdr,
                          json={"date": "2026-08-07", "meal_category_id": int(cid),
                                "summary": "Leftovers"})
    assert r.status_code == 200


@pytest.mark.parametrize("payload", [
    {"meal_category_id": 1},                             # no date
    {"date": "not-a-date", "meal_category_id": 1},       # unparseable date
    {"date": "2026-08-07"},                              # no category
])
async def test_sitting_create_validation(client, bound, payload):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    if payload.get("meal_category_id") == 1:
        payload = {**payload, "meal_category_id": int(cid)}
    r = await client.post("/hq/meals/sittings", headers=hdr,
                          json={"summary": "X", **payload})
    assert r.status_code == 422


async def test_sitting_window_filters(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    await make_sitting(client, hdr, cid, date="2026-08-01", summary="Early")
    inside = await make_sitting(client, hdr, cid, date="2026-08-10", summary="Inside")
    await make_sitting(client, hdr, cid, date="2026-09-01", summary="Late")

    r = await client.get("/hq/meals/sittings", headers=hdr,
                         params={"date_min": "2026-08-05", "date_max": "2026-08-20"})
    assert [x["id"] for x in r.json()["data"]] == [inside]
    assert r.json()["meta"] == {"date_min": "2026-08-05", "date_max": "2026-08-20"}


async def test_rrule_expands_across_the_window(client, bound):
    """Meal recurrence is RFC 5545, same as calendar events."""
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, date="2026-08-03", summary="Taco Tuesday",
                             rrule="FREQ=WEEKLY;BYDAY=MO")

    r = await client.get("/hq/meals/sittings", headers=hdr,
                         params={"date_min": "2026-08-01", "date_max": "2026-08-31"})
    attrs = r.json()["data"][0]["attributes"]
    assert attrs["recurring"] is True
    assert attrs["rrule"] == "FREQ=WEEKLY;BYDAY=MO"
    assert attrs["instances"] == ["2026-08-03", "2026-08-10", "2026-08-17",
                                  "2026-08-24", "2026-08-31"]

    # A narrower window yields only the occurrences inside it.
    r = await client.get(f"/hq/meals/sittings/{sid}/instances", headers=hdr,
                         params={"date_min": "2026-08-09", "date_max": "2026-08-18"})
    assert r.json()["data"][0]["attributes"]["instances"] == ["2026-08-10", "2026-08-17"]

    # A window with no occurrences drops the sitting from the list entirely.
    r = await client.get("/hq/meals/sittings", headers=hdr,
                         params={"date_min": "2026-08-04", "date_max": "2026-08-09"})
    assert r.json()["data"] == []


async def test_rrule_count_is_honoured(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    await make_sitting(client, hdr, cid, date="2026-08-03", summary="Soup",
                       rrule="FREQ=DAILY;COUNT=3")
    r = await client.get("/hq/meals/sittings", headers=hdr,
                         params={"date_min": "2026-08-01", "date_max": "2026-12-31"})
    assert r.json()["data"][0]["attributes"]["instances"] == [
        "2026-08-03", "2026-08-04", "2026-08-05"]


@pytest.mark.parametrize("rrule,expected", [
    # UNTIL is normally spelled in UTC; dateutil refuses to mix an aware UNTIL
    # with a naive DTSTART, so this is a regression guard.
    ("FREQ=DAILY;UNTIL=20260805T000000Z", ["2026-08-03", "2026-08-04", "2026-08-05"]),
    ("RRULE:FREQ=DAILY;COUNT=2", ["2026-08-03", "2026-08-04"]),
    ("FREQ=MONTHLY;BYMONTHDAY=3;COUNT=2", ["2026-08-03", "2026-09-03"]),
])
async def test_rrule_dialects(client, bound, rrule, expected):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    await make_sitting(client, hdr, cid, date="2026-08-03", summary="Soup", rrule=rrule)
    r = await client.get("/hq/meals/sittings", headers=hdr,
                         params={"date_min": "2026-08-01", "date_max": "2026-12-31"})
    assert r.json()["data"][0]["attributes"]["instances"] == expected


async def test_invalid_rrule_is_422(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    r = await client.post("/hq/meals/sittings", headers=hdr,
                          json={"date": "2026-08-07", "meal_category_id": int(cid),
                                "summary": "X", "rrule": "FREQ=NEVERLY"})
    assert r.status_code == 422


async def test_patch_clears_recurrence(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, date="2026-08-03", summary="Soup",
                             rrule="FREQ=DAILY;COUNT=3")
    r = await client.patch(f"/hq/meals/sittings/{sid}", headers=hdr, json={"rrule": None})
    attrs = r.json()["data"]["attributes"]
    assert attrs["rrule"] is None and attrs["recurring"] is False


async def test_sittings_include(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    rid = await make_recipe(client, hdr, "Pizza")
    await make_sitting(client, hdr, cid, meal_recipe_id=int(rid))

    r = await client.get("/hq/meals/sittings", headers=hdr,
                         params={"include": "meal_category,meal_recipe"})
    types = {x["type"] for x in r.json()["included"]}
    assert types == {"meal_category", "meal_recipe"}

    r = await client.get("/hq/meals/sittings", headers=hdr,
                         params={"include": "meal_recipe"})
    assert {x["type"] for x in r.json()["included"]} == {"meal_recipe"}


async def test_migrate_returns_200(client, bound):
    """Captured as 200 with no body; we answer 200 and change nothing."""
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, summary="Pizza")

    r = await client.post("/hq/meals/sittings/migrate", headers=hdr, json={})
    assert r.status_code == 200

    left = (await client.get("/hq/meals/sittings", headers=hdr)).json()["data"]
    assert [x["id"] for x in left] == [sid]


# --------------------------------------------------------------------------
# conditional GETs
# --------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/hq/meals/categories", "/hq/meals/recipes",
                                  "/hq/meals/sittings"])
async def test_if_none_match_returns_304(client, bound, path):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    await make_recipe(client, hdr, "Pizza")
    await make_sitting(client, hdr, cid, summary="Pizza")

    first = await client.get(path, headers=hdr)
    assert first.status_code == 200
    etag = first.headers["etag"]

    again = await client.get(path, headers={**hdr, "If-None-Match": etag})
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers["etag"] == etag


async def test_etag_changes_when_data_changes(client, bound):
    _n, _t, hdr = bound
    await make_category(client, hdr, "Dinner")
    etag = (await client.get("/hq/meals/categories", headers=hdr)).headers["etag"]

    await make_category(client, hdr, "Lunch")
    fresh = await client.get("/hq/meals/categories", headers={**hdr,
                                                             "If-None-Match": etag})
    assert fresh.status_code == 200
    assert fresh.headers["etag"] != etag


# --------------------------------------------------------------------------
# auth + ownership
# --------------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("GET", "/hq/meals/categories"),
    ("POST", "/hq/meals/categories"),
    ("PATCH", "/hq/meals/categories/1"),
    ("DELETE", "/hq/meals/categories/1"),
    ("GET", "/hq/meals/recipes"),
    ("POST", "/hq/meals/recipes"),
    ("GET", "/hq/meals/recipes/1"),
    ("PATCH", "/hq/meals/recipes/1"),
    ("DELETE", "/hq/meals/recipes/1"),
    ("POST", "/hq/meals/recipes/1/add_to_grocery_list"),
    ("GET", "/hq/meals/sittings"),
    ("POST", "/hq/meals/sittings"),
    ("POST", "/hq/meals/sittings/migrate"),
    ("GET", "/hq/meals/sittings/1/instances"),
    ("PATCH", "/hq/meals/sittings/1"),
    ("DELETE", "/hq/meals/sittings/1"),
])
async def test_auth_required(client, bound, method, path):
    r = await client.request(method, path, json={})
    assert r.status_code == 401


@pytest.mark.parametrize("method,path", [
    ("PATCH", "/hq/meals/categories/{cid}"),
    ("DELETE", "/hq/meals/categories/{cid}"),
    ("GET", "/hq/meals/recipes/{rid}"),
    ("PATCH", "/hq/meals/recipes/{rid}"),
    ("DELETE", "/hq/meals/recipes/{rid}"),
    ("POST", "/hq/meals/recipes/{rid}/add_to_grocery_list"),
    ("GET", "/hq/meals/sittings/{sid}/instances"),
    ("PATCH", "/hq/meals/sittings/{sid}"),
    ("DELETE", "/hq/meals/sittings/{sid}"),
])
async def test_other_households_rows_are_404(client, bound, method, path):
    """Another household's ids must look like they don't exist, not like 403."""
    _n, _t, hdr = bound

    async with dbmod.sessionmaker()() as s:
        other = Household(name="Someone Else")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        from skylight_local.models import MealCategory, Recipe, Sitting
        cat = MealCategory(household_id=other.id, label="Dinner")
        rec = Recipe(household_id=other.id, summary="Theirs",
                     description="Ingredients:\n- Salt\n")
        s.add_all([cat, rec])
        await s.commit()
        await s.refresh(cat)
        await s.refresh(rec)
        sit = Sitting(household_id=other.id, meal_category_id=cat.id,
                      recipe_id=rec.id, summary="Theirs",
                      date=dt.datetime(2026, 8, 7, tzinfo=dt.timezone.utc))
        s.add(sit)
        await s.commit()
        await s.refresh(sit)
        ids = {"cid": cat.id, "rid": rec.id, "sid": sit.id}

    r = await client.request(method, path.format(**ids), headers=hdr, json={})
    assert r.status_code == 404


async def test_lists_never_leak_across_households(client, bound):
    _n, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Someone Else")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        from skylight_local.models import MealCategory, Recipe, Sitting
        cat = MealCategory(household_id=other.id, label="Dinner")
        s.add_all([cat, Recipe(household_id=other.id, summary="Theirs")])
        await s.commit()
        await s.refresh(cat)
        s.add(Sitting(household_id=other.id, meal_category_id=cat.id,
                      summary="Theirs",
                      date=dt.datetime(2026, 8, 7, tzinfo=dt.timezone.utc)))
        await s.commit()

    for path in ("/hq/meals/categories", "/hq/meals/recipes", "/hq/meals/sittings"):
        assert (await client.get(path, headers=hdr)).json()["data"] == []


async def test_cannot_reference_another_households_category(client, bound):
    _n, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Someone Else")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        from skylight_local.models import MealCategory
        cat = MealCategory(household_id=other.id, label="Dinner")
        s.add(cat)
        await s.commit()
        await s.refresh(cat)
        foreign = cat.id

    r = await client.post("/hq/meals/sittings", headers=hdr,
                          json={"date": "2026-08-07", "meal_category_id": foreign,
                                "summary": "X"})
    assert r.status_code == 404


async def test_sitting_write_side_loads_requested_relationships(client, bound):
    """
    The real client POSTs/PATCHes with ?include=meal_category,meal_recipe and
    will not deserialize a sitting whose relationships it cannot resolve in the
    same document. When `included` was omitted it showed "Couldn't save changes,
    try again" despite a 200 and a committed row -- so the user retried and got
    duplicate sittings. Writes must echo the same side-loads a GET does.
    """
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    rid = await make_recipe(client, hdr, "Lasagne")
    q = ("?include=meal_category,meal_recipe"
         "&date_min=2026-08-07&date_max=2026-08-07")

    r = await client.post(f"/hq/meals/sittings{q}", headers=hdr,
                          json={"date": "2026-08-07", "meal_category_id": int(cid),
                                "meal_recipe_id": int(rid)})
    assert r.status_code == 200, r.text
    doc = r.json()
    types = {(i["type"], i["id"]) for i in doc["included"]}
    assert ("meal_category", str(cid)) in types
    assert ("meal_recipe", str(rid)) in types

    sid = doc["data"][0]["id"]
    r = await client.patch(f"/hq/meals/sittings/{sid}{q}", headers=hdr,
                           json={"note": "extra garlic"})
    assert r.status_code == 200, r.text
    types = {(i["type"], i["id"]) for i in r.json()["included"]}
    assert ("meal_category", str(cid)) in types


async def test_creating_a_sitting_answers_with_the_window_not_the_row(client, bound):
    """
    #182. The client has **no create-response type**: its serialisers carry
    `RecipeCreateResponse` for recipes but nothing equivalent for sittings —
    only `SittingsListResponse` (data/included/meta) and the `SittingResponse`
    that sits inside its data array. So the POST is parsed as the list
    response, and a single object where an array is required throws in kotlinx
    before any of it is read.

    The give-away is on the request: the client POSTs `date_min`/`date_max`,
    which mean nothing for one created row and everything for a refreshed
    window — and `SittingsListResponse.Meta` is exactly those two fields plus
    `deleted_sitting_ids`.

    Cost three rounds of debugging, because the row commits first: the display
    says "Couldn't plan meal, try again" while the meal is already planned, so
    retrying duplicates it.
    """
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Breakfast")
    await make_sitting(client, hdr, cid, date="2026-08-13", summary="Toast")

    r = await client.post(
        "/hq/meals/sittings?date_min=2026-08-13&date_max=2026-08-14", headers=hdr,
        json={"date": "2026-08-14", "meal_category_id": int(cid),
              "summary": "Cereal"})
    assert r.status_code == 200, r.text
    doc = r.json()

    assert isinstance(doc["data"], list), "data must be a list, never the bare row"
    # The whole window comes back, not just what was created.
    assert [d["attributes"]["summary"] for d in doc["data"]] == ["Toast", "Cereal"]
    assert doc["meta"] == {"date_min": "2026-08-13", "date_max": "2026-08-14",
                           "deleted_sitting_ids": []}
    assert "included" in doc


async def test_sitting_write_side_loads_even_without_include(client, bound):
    """`_wanted(None)` yields both related types -- every captured sittings
    response carries an `included` block, with or without ?include."""
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    r = await client.post(
        "/hq/meals/sittings?date_min=2026-08-07&date_max=2026-08-07", headers=hdr,
        json={"date": "2026-08-07", "meal_category_id": int(cid),
              "summary": "Toast"})
    assert r.status_code == 200, r.text
    assert ("meal_category", str(cid)) in {
        (i["type"], i["id"]) for i in r.json()["included"]}


async def test_category_less_recipe_omits_the_relationship_key(client, bound):
    """
    The client declares `meal_category.data` NON-nullable on both recipes and
    sittings (child serializer `Data$$serializer.INSTANCE`, not `ev.a.c(...)`),
    while the relationship key itself is optional.

    So `{"data": null}` is unparseable and kotlinx fails the ENTIRE list -- a
    single category-less recipe blanked both the Recipes screen and the Meals
    grid, since sittings side-load recipes into `included`. Omit the key.
    """
    _n, _t, hdr = bound
    rid = await make_recipe(client, hdr, "Chili")   # no meal_category_id

    doc = (await client.get("/hq/meals/recipes", headers=hdr)).json()
    rec = next(x for x in doc["data"] if x["id"] == str(rid))
    assert "meal_category" not in rec.get("relationships", {}), \
        'must omit the key, never emit {"data": null}'

    # and it must not appear as a null anywhere in a sittings document either
    cid = await make_category(client, hdr, "Dinner")
    await make_sitting(client, hdr, cid, meal_recipe_id=int(rid))
    doc = (await client.get("/hq/meals/sittings", headers=hdr)).json()
    for res in doc["data"] + doc["included"]:
        mc = (res.get("relationships") or {}).get("meal_category")
        assert mc is None or mc.get("data") is not None


async def test_sitting_meal_recipe_may_be_null(client, bound):
    """`meal_recipe` IS wrapped in `ev.a.c(...)`, so null is legal there."""
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    await make_sitting(client, hdr, cid, summary="Leftovers")
    doc = (await client.get("/hq/meals/sittings", headers=hdr)).json()
    assert doc["data"][0]["relationships"]["meal_recipe"] == {"data": None}


async def test_recipe_summary_and_description_are_never_null(client, bound):
    """
    RecipeResponse$Attributes declares summary/description as BARE `s2Var` --
    non-nullable. A null throws in kotlinx and fails the entire list, blanking
    both Recipes and Meals (sittings side-load recipes into `included`).

    Null is reachable through our own round-trip: the client posts
    `description: ""`, the body parser coerces "" -> None, we store NULL.
    """
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    r = await client.post("/hq/meals/recipes", headers=hdr,
                          data={"summary": "Toast", "description": "",
                                "meal_category_id": str(cid)})
    assert r.status_code == 200, r.text

    doc = (await client.get("/hq/meals/recipes", headers=hdr)).json()
    for rec in doc["data"]:
        a = rec["attributes"]
        assert a["summary"] is not None, "summary must never be null"
        assert a["description"] is not None, "description must never be null"

    # and via the sittings include-block, which is what poisoned the grid
    await make_sitting(client, hdr, cid, meal_recipe_id=int(doc["data"][0]["id"]))
    doc = (await client.get("/hq/meals/sittings", headers=hdr)).json()
    for inc in doc["included"]:
        if inc["type"] == "meal_recipe":
            assert inc["attributes"]["description"] is not None


async def test_planning_a_meal_copies_the_recipe_over_an_empty_description(
        client, bound):
    """
    #182: the client always *sends* `description`, empty, rather than omitting
    it — so `body.get("description", fallback)` never reached its fallback once
    the body parser had coerced `""` to None, and every meal planned from the
    device was stored with a null description.

    Posted form-encoded with an explicit empty string, because that is the
    request the device actually makes. The existing round-trip test omits the
    key entirely, which is exactly why this survived: omitting it is the one
    shape where the old code was right.
    """
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Breakfast")
    rid = await make_recipe(client, hdr, "Pancakes",
                            description="Ingredients:\n- Mix")

    r = await client.post(
        "/hq/meals/sittings?date_min=2026-08-14&date_max=2026-08-14", headers=hdr,
        data={"date": "2026-08-14", "meal_category_id": str(cid),
              "meal_recipe_id": str(rid),
              "summary": "", "description": "", "note": ""})
    assert r.status_code == 200, r.text
    attrs = r.json()["data"][0]["attributes"]
    assert attrs["summary"] == "Pancakes"
    assert attrs["description"] == "Ingredients:\n- Mix"


async def test_a_sitting_never_sends_a_null_summary_or_description(client, bound):
    """
    The same rule the recipe resource has enforced since it blanked the Recipes
    screen — `SittingResponse` declares both non-nullable too, so a null throws
    inside kotlinx and the device reports "Couldn't plan meal, try again" after
    the row has already committed.

    `note` is deliberately not asserted: the capture shows it as `null` on one
    sitting and `""` on another, so it really is nullable.
    """
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")

    r = await client.post(
        "/hq/meals/sittings?date_min=2026-08-14&date_max=2026-08-14", headers=hdr,
        data={"date": "2026-08-14", "meal_category_id": str(cid),
              "summary": "Leftovers", "description": ""})
    assert r.status_code == 200, r.text
    attrs = r.json()["data"][0]["attributes"]
    assert attrs["description"] is not None
    assert attrs["summary"] is not None

    doc = (await client.get("/hq/meals/sittings", headers=hdr)).json()
    for sitting in doc["data"]:
        assert sitting["attributes"]["description"] is not None
        assert sitting["attributes"]["summary"] is not None


# --- per-instance edit/delete: the only paths the client actually calls ------

SENTINEL = "?include=meal_category,meal_recipe" \
           "&date_min=%2B1000000000-01-01&date_max=%2B1000000000-01-01"


async def test_delete_instance_removes_a_one_off_meal(client, bound):
    """
    `DELETE /hq/meals/sittings/{id}/instances/{date}` is the ONLY delete the
    device issues -- the flat /meals/sittings/{id} route is never called. While
    this 501'd, removing a meal from a day silently did nothing.
    """
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, date="2026-08-02", summary="Cereal")

    r = await client.delete(f"/hq/meals/sittings/{sid}/instances/2026-08-02{SENTINEL}",
                            headers=hdr)
    assert r.status_code == 200, r.text
    assert r.json()["meta"]["deleted_sitting_ids"] == [int(sid)]

    doc = (await client.get("/hq/meals/sittings", headers=hdr)).json()
    assert doc["data"] == []


async def test_delete_instance_tolerates_the_no_window_sentinel(client, bound):
    """
    The client sends date_min/date_max as java LocalDate.MAX
    (`+1000000000-01-01`). Handing that to a date parser is a crash, and `data`
    must still be a LIST -- the client declares it non-null.
    """
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, date="2026-08-02", summary="Cereal")
    r = await client.delete(f"/hq/meals/sittings/{sid}/instances/2026-08-02{SENTINEL}",
                            headers=hdr)
    assert r.status_code == 200
    assert isinstance(r.json()["data"], list)


async def test_delete_one_occurrence_of_a_series_keeps_the_rest(client, bound):
    """`single` on a recurring sitting is an EXDATE, not a row delete."""
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, date="2026-08-03",
                             summary="Taco night", rrule="FREQ=WEEKLY;COUNT=4")

    r = await client.delete(f"/hq/meals/sittings/{sid}/instances/2026-08-10{SENTINEL}",
                            headers=hdr)
    assert r.status_code == 200
    assert r.json()["meta"]["deleted_sitting_ids"] == []

    doc = (await client.get("/hq/meals/sittings?date_min=2026-08-01"
                            "&date_max=2026-08-31", headers=hdr)).json()
    days = doc["data"][0]["attributes"]["instances"]
    assert "2026-08-10" not in days, "the excluded date must be gone"
    assert "2026-08-03" in days and "2026-08-17" in days, "the rest must survive"


async def test_delete_instance_apply_to_all_drops_the_series(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, date="2026-08-03",
                             summary="Taco night", rrule="FREQ=WEEKLY;COUNT=4")
    r = await client.delete(
        f"/hq/meals/sittings/{sid}/instances/2026-08-10?apply_to=all", headers=hdr)
    assert r.status_code == 200
    assert r.json()["meta"]["deleted_sitting_ids"] == [int(sid)]
    assert (await client.get("/hq/meals/sittings", headers=hdr)).json()["data"] == []


async def test_edit_one_occurrence_splits_it_off_the_series(client, bound):
    """
    A single-occurrence edit has no override table to live in, so it becomes an
    EXDATE on the master plus a one-off sitting on that date -- the same set of
    dates a real override would produce.
    """
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, date="2026-08-03",
                             summary="Taco night", rrule="FREQ=WEEKLY;COUNT=4")

    r = await client.patch(f"/hq/meals/sittings/{sid}/instances/2026-08-10{SENTINEL}",
                           headers=hdr, json={"summary": "Pizza instead"})
    assert r.status_code == 200, r.text

    doc = (await client.get("/hq/meals/sittings?date_min=2026-08-01"
                            "&date_max=2026-08-31", headers=hdr)).json()
    by_summary = {d["attributes"]["summary"]: d["attributes"]["instances"]
                  for d in doc["data"]}
    assert by_summary["Pizza instead"] == ["2026-08-10"]
    assert "2026-08-10" not in by_summary["Taco night"]
    assert "2026-08-03" in by_summary["Taco night"]


async def test_edit_instance_apply_to_all_edits_the_series(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, date="2026-08-03",
                             summary="Taco night", rrule="FREQ=WEEKLY;COUNT=4")
    r = await client.patch(
        f"/hq/meals/sittings/{sid}/instances/2026-08-10?apply_to=all",
        headers=hdr, json={"summary": "Taco Tuesday"})
    assert r.status_code == 200, r.text
    doc = (await client.get("/hq/meals/sittings?date_min=2026-08-01"
                            "&date_max=2026-08-31", headers=hdr)).json()
    assert len(doc["data"]) == 1
    assert doc["data"][0]["attributes"]["summary"] == "Taco Tuesday"


async def test_edit_instance_of_a_one_off_updates_in_place(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, date="2026-08-02", summary="Cereal")
    r = await client.patch(f"/hq/meals/sittings/{sid}/instances/2026-08-02{SENTINEL}",
                           headers=hdr, json={"note": "with berries"})
    assert r.status_code == 200, r.text
    doc = (await client.get("/hq/meals/sittings", headers=hdr)).json()
    assert len(doc["data"]) == 1
    assert doc["data"][0]["attributes"]["note"] == "with berries"


async def test_apply_to_following_is_refused_clearly(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Dinner")
    sid = await make_sitting(client, hdr, cid, date="2026-08-03",
                             summary="Taco night", rrule="FREQ=WEEKLY;COUNT=4")
    r = await client.delete(
        f"/hq/meals/sittings/{sid}/instances/2026-08-10?apply_to=following",
        headers=hdr)
    assert r.status_code == 422
    assert "following" in str(r.json())


async def test_a_recipe_reaches_the_grocery_list_without_a_default_marked(
        client, bound, app):
    """
    #72: `add_to_grocery_list` existed twice and the two had drifted. `/hq`
    refused outright when no list was marked as the default grocery list, while
    the web surface fell back to the first shopping list.

    Unified on the friendlier reading — "you have a shopping list but did not
    tick a box" is not a reason to refuse. A household with no list at all
    still fails loudly, which is the part #27 cares about.
    """
    from skylight_local import db as dbmod
    from skylight_local.models import ListModel

    _n, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        s.add(ListModel(household_id=1, label="Shopping", kind="shopping",
                        default_grocery_list=False))
        await s.commit()

    r = await client.post("/hq/meals/recipes", headers=hdr, json={
        "summary": "Cereal", "description": "Ingredients:\n- Cereal\n- Milk"})
    rid = int(r.json()["data"]["id"])

    r = await client.post(f"/hq/meals/recipes/{rid}/add_to_grocery_list", headers=hdr)
    assert r.status_code == 200, r.text
    assert r.json()["meta"]["added"] == 2


async def test_no_grocery_list_at_all_is_still_an_error(client, bound):
    """The half of #27 that must not soften: a button that appears to work and
    adds nothing is worse than one that says why it cannot."""
    _n, _t, hdr = bound
    r = await client.post("/hq/meals/recipes", headers=hdr, json={
        "summary": "Cereal", "description": "Ingredients:\n- Cereal"})
    rid = int(r.json()["data"]["id"])

    r = await client.post(f"/hq/meals/recipes/{rid}/add_to_grocery_list", headers=hdr)
    assert r.status_code == 422
    assert "grocery list" in r.text
