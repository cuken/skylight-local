"""
Meals on `/api/v1` — category editing, and per-instance sitting edits (#51).

The sitting instance routes are the interesting half: editing "just this
Thursday" of a weekly meal has no override table behind it, so the service
EXDATEs the occurrence and stores the edit as a one-off on that date. Both
surfaces call the same code, which is what these check.
"""
from __future__ import annotations

import datetime as dt


async def category(client, web, label="Dinner", **body):
    r = await client.post("/api/v1/meals/categories", headers=web,
                          json={"label": label, **body})
    assert r.status_code == 201, r.text
    return r.json()


async def sitting(client, web, summary="Tacos", date=None, **body):
    day = date or dt.date.today().isoformat()
    r = await client.post("/api/v1/meals/sittings", headers=web,
                          json={"summary": summary, "date": day, **body})
    assert r.status_code == 201, r.text
    return r.json()


async def sittings_between(client, web, lo, hi):
    r = await client.get("/api/v1/meals/sittings", headers=web,
                         params={"after": lo.isoformat(), "before": hi.isoformat()})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# categories
# ---------------------------------------------------------------------------

async def test_category_patch_and_delete(client, web):
    made = await category(client, web, "Brekkie")

    r = await client.patch(f"/api/v1/meals/categories/{made['id']}", headers=web,
                           json={"label": "Breakfast", "color": "#ABCDEF"})
    assert r.status_code == 200, r.text
    assert (r.json()["label"], r.json()["color"]) == ("Breakfast", "#ABCDEF")

    assert (await client.delete(f"/api/v1/meals/categories/{made['id']}",
                                headers=web)).status_code == 200
    assert not [c for c in (await client.get("/api/v1/meals/categories",
                                             headers=web)).json()
                if c["id"] == made["id"]]


async def test_enabling_past_the_cap_is_409(client, web):
    """
    The device renders at most four enabled categories.

    Letting the browser exceed the cap would put rows on screen that the panel
    silently drops — the same cap `create_category` already enforces.
    """
    for n in range(4):
        await category(client, web, f"Slot {n}", enabled=True)
    spare = await category(client, web, "Fifth", enabled=False)

    r = await client.patch(f"/api/v1/meals/categories/{spare['id']}", headers=web,
                           json={"enabled": True})
    assert r.status_code == 409


async def test_deleting_a_category_keeps_the_meals_filed_under_it(client, web):
    """A planned meal outliving its category is the lesser surprise."""
    cat = await category(client, web, "Dinner")
    made = await sitting(client, web, "Tacos", meal_category_id=cat["id"])

    assert (await client.delete(f"/api/v1/meals/categories/{cat['id']}",
                                headers=web)).status_code == 200

    today = dt.date.today()
    rows = await sittings_between(client, web, today, today)
    kept = [s for s in rows if s["sitting_id"] == made["sitting_id"]]
    assert kept and kept[0]["meal_category_id"] is None


async def test_unknown_category_is_404(client, web):
    assert (await client.patch("/api/v1/meals/categories/9999", headers=web,
                               json={"label": "x"})).status_code == 404


# ---------------------------------------------------------------------------
# sittings: whole series
# ---------------------------------------------------------------------------

async def test_patch_a_sitting(client, web):
    made = await sitting(client, web, "Tacos", note="mild")
    r = await client.patch(f"/api/v1/meals/sittings/{made['sitting_id']}",
                           headers=web, json={"summary": "Burritos",
                                              "note": "extra hot"})
    assert r.status_code == 200, r.text
    assert (r.json()["summary"], r.json()["note"]) == ("Burritos", "extra hot")


async def test_blank_summary_is_422(client, web):
    made = await sitting(client, web)
    r = await client.patch(f"/api/v1/meals/sittings/{made['sitting_id']}",
                           headers=web, json={"summary": "   "})
    assert r.status_code == 422


async def test_instances_lists_the_days_it_falls_on(client, web):
    monday = dt.date(2026, 9, 7)
    made = await sitting(client, web, "Pasta", date=monday.isoformat(),
                         rrule="RRULE:FREQ=WEEKLY;COUNT=3")

    r = await client.get(f"/api/v1/meals/sittings/{made['sitting_id']}/instances",
                         headers=web,
                         params={"after": monday.isoformat(),
                                 "before": (monday + dt.timedelta(days=30)).isoformat()})
    assert r.status_code == 200, r.text
    assert r.json()["dates"] == [(monday + dt.timedelta(days=7 * n)).isoformat()
                                 for n in range(3)]


# ---------------------------------------------------------------------------
# sittings: one occurrence
# ---------------------------------------------------------------------------

async def test_editing_one_occurrence_leaves_the_others(client, web):
    monday = dt.date(2026, 9, 7)
    second = monday + dt.timedelta(days=7)
    made = await sitting(client, web, "Pasta", date=monday.isoformat(),
                         rrule="RRULE:FREQ=WEEKLY;COUNT=3")

    r = await client.patch(
        f"/api/v1/meals/sittings/{made['sitting_id']}/instances/{second.isoformat()}",
        headers=web, params={"apply_to": "single"},
        json={"summary": "Pizza instead"})
    assert r.status_code == 200, r.text

    rows = await sittings_between(client, web, monday, monday + dt.timedelta(days=30))
    by_date = {s["date"]: s["summary"] for s in rows}
    assert by_date[monday.isoformat()] == "Pasta"
    assert by_date[second.isoformat()] == "Pizza instead"
    assert by_date[(monday + dt.timedelta(days=14)).isoformat()] == "Pasta"


async def test_editing_the_series_moves_them_all(client, web):
    monday = dt.date(2026, 9, 7)
    made = await sitting(client, web, "Pasta", date=monday.isoformat(),
                         rrule="RRULE:FREQ=WEEKLY;COUNT=3")

    r = await client.patch(
        f"/api/v1/meals/sittings/{made['sitting_id']}/instances/{monday.isoformat()}",
        headers=web, params={"apply_to": "all"}, json={"summary": "Lasagne"})
    assert r.status_code == 200, r.text

    rows = await sittings_between(client, web, monday, monday + dt.timedelta(days=30))
    assert {s["summary"] for s in rows} == {"Lasagne"}


async def test_deleting_one_occurrence_keeps_the_row(client, web):
    monday = dt.date(2026, 9, 7)
    second = monday + dt.timedelta(days=7)
    made = await sitting(client, web, "Pasta", date=monday.isoformat(),
                         rrule="RRULE:FREQ=WEEKLY;COUNT=3")

    r = await client.delete(
        f"/api/v1/meals/sittings/{made['sitting_id']}/instances/{second.isoformat()}",
        headers=web, params={"apply_to": "single"})
    assert r.status_code == 200, r.text
    # The row survives, one date fewer — so nothing was "deleted".
    assert r.json()["deleted"] == 0

    dates = {s["date"] for s in await sittings_between(
        client, web, monday, monday + dt.timedelta(days=30))}
    assert second.isoformat() not in dates
    assert monday.isoformat() in dates


async def test_deleting_the_series_takes_the_row(client, web):
    monday = dt.date(2026, 9, 7)
    made = await sitting(client, web, "Pasta", date=monday.isoformat(),
                         rrule="RRULE:FREQ=WEEKLY;COUNT=3")

    r = await client.delete(
        f"/api/v1/meals/sittings/{made['sitting_id']}/instances/{monday.isoformat()}",
        headers=web, params={"apply_to": "all"})
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == made["sitting_id"]
    assert not await sittings_between(client, web, monday,
                                      monday + dt.timedelta(days=30))


async def test_unknown_apply_to_is_422(client, web):
    made = await sitting(client, web)
    today = dt.date.today().isoformat()
    r = await client.delete(
        f"/api/v1/meals/sittings/{made['sitting_id']}/instances/{today}",
        headers=web, params={"apply_to": "sideways"})
    assert r.status_code == 422


async def test_an_instance_edit_matches_the_frames(client, web, bound):
    """
    The same edit, made on each surface, produces the same dates.

    This is the cross-surface check for the EXDATE trick: it is easy to write a
    second version that excludes the date but forgets the replacement, and the
    listing would still look plausible.
    """
    name, _token, hdr = bound
    monday = dt.date(2026, 9, 7)
    second = monday + dt.timedelta(days=7)
    made = await sitting(client, web, "Pasta", date=monday.isoformat(),
                         rrule="RRULE:FREQ=WEEKLY;COUNT=3")

    r = await client.patch(
        f"/api/v1/meals/sittings/{made['sitting_id']}/instances/{second.isoformat()}",
        headers=web, params={"apply_to": "single"}, json={"summary": "Pizza"})
    assert r.status_code == 200, r.text

    hq = await client.get("/hq/meals/sittings", headers=hdr,
                          params={"date_min": monday.isoformat(),
                                  "date_max": (monday + dt.timedelta(days=30)).isoformat()})
    assert hq.status_code == 200, hq.text
    # `/hq` carries the dates in `instances` rather than a `date` attribute, so
    # the edit shows up as the master losing one date and a one-off gaining it.
    summaries = {day: d["attributes"]["summary"]
                 for d in hq.json()["data"]
                 for day in d["attributes"]["instances"]}
    assert summaries[second.isoformat()] == "Pizza"
    assert summaries[monday.isoformat()] == "Pasta"
    assert summaries[(monday + dt.timedelta(days=14)).isoformat()] == "Pasta"


# ---------------------------------------------------------------------------
# #27 — add_to_grocery_list on a recipe nobody can parse
# ---------------------------------------------------------------------------

async def test_free_form_recipe_fails_loudly_rather_than_adding_nothing(client, web):
    """
    #27's *silent* half is fixed; the parsing half is not, and that is deliberate.

    Extraction only understands an `Ingredients:` heading. A hand-typed recipe
    without one used to return `200 {"added": 0}`, which from the device is
    indistinguishable from "worked, added nothing" — which is exactly why the
    button looked broken. It now refuses with something a person can act on.
    Actually *reading* free prose is #14's model work.
    """
    await client.post("/api/v1/lists", headers=web,
                      json={"label": "Groceries", "kind": "shopping",
                            "default_grocery_list": True})
    recipe = (await client.post("/api/v1/recipes", headers=web, json={
        "summary": "Nan's stew",
        "description": "Brown the beef, add everything else, simmer for hours.",
    })).json()

    r = await client.post(f"/api/v1/recipes/{recipe['id']}/add_to_grocery_list",
                          headers=web)
    assert r.status_code == 422
    assert "Ingredients:" in r.text


async def test_a_headed_recipe_still_adds(client, web):
    made = (await client.post("/api/v1/lists", headers=web,
                              json={"label": "Groceries", "kind": "shopping",
                                    "default_grocery_list": True})).json()
    recipe = (await client.post("/api/v1/recipes", headers=web, json={
        "summary": "Cereal",
        "description": "Ingredients:\n- Cereal\n- Milk\n\nInstructions:\n1. Pour",
    })).json()

    r = await client.post(f"/api/v1/recipes/{recipe['id']}/add_to_grocery_list",
                          headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["added"] == 2
    assert r.json()["list_id"] == made["id"]
    assert r.json()["items"] == ["Cereal", "Milk"]
