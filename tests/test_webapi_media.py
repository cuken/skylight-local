"""Meals, recipes and photos on `/api/v1`."""
from __future__ import annotations

import datetime as dt

from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import ListModel, Message

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


# ---------------------------------------------------------------------------
# recipes
# ---------------------------------------------------------------------------

async def test_recipe_crud_and_parsed_ingredients(client, web):
    r = await client.post("/api/v1/recipes", headers=web, json={
        "summary": "Pizza",
        "description": "Ingredients:\n- Dough\n- Sauce\n- Cheese\n\n"
                       "Instructions:\n1. Bake it.",
    })
    assert r.status_code == 201, r.text
    recipe = r.json()
    # Parsed the same way the grocery-list button parses it, so the UI can show
    # exactly what pressing it would add.
    assert recipe["parsed_ingredients"] == ["Dough", "Sauce", "Cheese"]

    r = await client.patch(f"/api/v1/recipes/{recipe['id']}", headers=web,
                           json={"summary": "Deep dish"})
    assert r.json()["summary"] == "Deep dish"

    assert [x["summary"] for x in
            (await client.get("/api/v1/recipes", headers=web)).json()] == ["Deep dish"]

    assert (await client.delete(f"/api/v1/recipes/{recipe['id']}",
                                headers=web)).status_code == 200


async def test_add_to_grocery_list_adds_the_ingredients(client, web, household):
    async with dbmod.sessionmaker()() as s:
        s.add(ListModel(household_id=household.id, label="Shopping",
                        kind="shopping", default_grocery_list=True))
        await s.commit()

    recipe = (await client.post("/api/v1/recipes", headers=web, json={
        "summary": "Soup",
        "description": "Ingredients:\n- Onion\n- Carrot\n",
    })).json()

    r = await client.post(f"/api/v1/recipes/{recipe['id']}/add_to_grocery_list",
                          headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["added"] == 2

    lists = (await client.get("/api/v1/lists", headers=web)).json()
    labels = [i["label"] for l in lists for i in l["items"]]
    assert labels == ["Onion", "Carrot"]


async def test_add_to_grocery_list_fails_loudly_when_nothing_parses(
        client, web, household):
    """
    Issue #27: a free-form description silently added nothing.

    An error is better than a button that appears to work and leaves the list
    empty.
    """
    async with dbmod.sessionmaker()() as s:
        s.add(ListModel(household_id=household.id, label="Shopping",
                        kind="shopping", default_grocery_list=True))
        await s.commit()

    recipe = (await client.post("/api/v1/recipes", headers=web, json={
        "summary": "Vibes", "description": "Just wing it, honestly."})).json()

    r = await client.post(f"/api/v1/recipes/{recipe['id']}/add_to_grocery_list",
                          headers=web)
    assert r.status_code == 422
    assert r.json()["error"]["field"] == "ingredients"


async def test_recipe_sections_split_ingredients_from_method(client, web):
    """#77: the reading view needs the method, which the grocery parse drops."""
    recipe = (await client.post("/api/v1/recipes", headers=web, json={
        "summary": "Pizza",
        "description": "Ingredients:\n- Dough\n- Cheese\n\n"
                       "Instructions:\n1. Bake it.\n2. Eat it.\n",
    })).json()

    assert recipe["sections"] == [
        {"heading": "Ingredients", "kind": "ingredients",
         "items": ["Dough", "Cheese"]},
        {"heading": "Instructions", "kind": "steps",
         "items": ["Bake it.", "Eat it."]},
    ]
    # The grocery answer is unchanged — the method is not on the shopping list.
    assert recipe["parsed_ingredients"] == ["Dough", "Cheese"]


async def test_recipe_sections_keep_free_form_text_readable(client, web):
    """
    The other half of #77. #27 makes `add_to_grocery_list` fail loudly on prose
    like this; *reading* it has no such hazard, so nothing may be dropped.
    """
    recipe = (await client.post("/api/v1/recipes", headers=web, json={
        "summary": "Vibes",
        "description": "Just wing it, honestly.\n\nTip: don't burn it.",
    })).json()

    assert recipe["parsed_ingredients"] == []          # still unparseable
    assert recipe["sections"] == [{
        "heading": None, "kind": "other",
        # `Tip:` carries text, so it is a line rather than a heading — and the
        # blank line between the two survives.
        "items": ["Just wing it, honestly.", "", "Tip: don't burn it."],
    }]


async def test_recipe_sections_keep_an_unknown_heading_as_its_own_block(client, web):
    recipe = (await client.post("/api/v1/recipes", headers=web, json={
        "summary": "Chili", "description": "Ingredients:\n- Beans\n\n"
                                           "Notes:\nBetter the next day.\n",
    })).json()

    assert [(s["heading"], s["kind"]) for s in recipe["sections"]] == [
        ("Ingredients", "ingredients"), ("Notes", "other")]
    assert recipe["sections"][1]["items"] == ["Better the next day."]


async def test_recipe_sections_use_the_ingredients_column_when_it_is_set(client, web):
    """`recipe_ingredients` prefers the column; the reading view must agree."""
    recipe = (await client.post("/api/v1/recipes", headers=web, json={
        "summary": "Toast", "ingredients": "- Bread\n- Butter",
        "description": "Instructions:\n1. Toast the bread.",
    })).json()

    assert recipe["sections"] == [
        {"heading": "Ingredients", "kind": "ingredients",
         "items": ["Bread", "Butter"]},
        {"heading": "Instructions", "kind": "steps",
         "items": ["Toast the bread."]},
    ]


async def test_get_one_recipe(client, web):
    recipe = (await client.post("/api/v1/recipes", headers=web,
                                json={"summary": "Pasta"})).json()

    r = await client.get(f"/api/v1/recipes/{recipe['id']}", headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["summary"] == "Pasta"

    assert (await client.get("/api/v1/recipes/9999", headers=web)).status_code == 404


async def test_deleting_a_recipe_keeps_the_planned_meal(client, web):
    recipe = (await client.post("/api/v1/recipes", headers=web,
                                json={"summary": "Tacos"})).json()
    day = dt.date.today().isoformat()
    await client.post("/api/v1/meals/sittings", headers=web, json={
        "summary": "Tacos", "date": day, "recipe_id": recipe["id"]})

    await client.delete(f"/api/v1/recipes/{recipe['id']}", headers=web)

    listed = (await client.get(
        f"/api/v1/meals/sittings?after={day}&before={day}", headers=web)).json()
    assert [s["summary"] for s in listed] == ["Tacos"]
    assert listed[0]["recipe_id"] is None


# ---------------------------------------------------------------------------
# sittings
# ---------------------------------------------------------------------------

async def test_recurring_sitting_expands(client, web):
    start = dt.date(2026, 8, 3)
    r = await client.post("/api/v1/meals/sittings", headers=web, json={
        "summary": "Taco Tuesday", "date": start.isoformat(),
        "rrule": "RRULE:FREQ=WEEKLY;COUNT=3"})
    assert r.status_code == 201, r.text

    listed = (await client.get(
        "/api/v1/meals/sittings?after=2026-08-01&before=2026-08-31",
        headers=web)).json()
    assert len(listed) == 3
    assert all(s["recurring"] for s in listed)


async def test_sitting_window_is_validated(client, web):
    r = await client.get("/api/v1/meals/sittings?after=2026-09-01&before=2026-08-01",
                         headers=web)
    assert r.status_code == 422


async def test_enabled_meal_categories_are_capped(client, web, household):
    for n in range(4):
        r = await client.post("/api/v1/meals/categories", headers=web,
                              json={"label": f"Slot {n}"})
        assert r.status_code == 201, r.text
    r = await client.post("/api/v1/meals/categories", headers=web,
                          json={"label": "One too many"})
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# photos
# ---------------------------------------------------------------------------

async def test_upload_then_list(client, web, tmp_path):
    settings.media_dir = str(tmp_path / "media")
    settings.asset_base = "https://app.ourskylight.com"

    r = await client.post("/api/v1/photos", headers=web,
                          files=[("files", ("a.png", PNG, "image/png")),
                                 ("files", ("b.jpg", JPEG, "image/jpeg"))])
    assert r.status_code == 201, r.text
    assert len(r.json()["uploaded"]) == 2
    assert r.json()["rejected"] == []
    # Relative, so the browser can actually fetch it.
    assert all(p["url"].startswith("/media/") for p in r.json()["uploaded"])

    listed = (await client.get("/api/v1/photos", headers=web)).json()
    assert len(listed) == 2

    served = await client.get(listed[0]["url"])
    assert served.status_code == 200


async def test_upload_rejects_non_media_and_keeps_the_good_ones(client, web, tmp_path):
    settings.media_dir = str(tmp_path / "media")
    r = await client.post("/api/v1/photos", headers=web,
                          files=[("files", ("ok.png", PNG, "image/png")),
                                 ("files", ("evil.png", b"<script>x</script>",
                                            "image/png"))])
    assert r.status_code == 201, r.text
    assert len(r.json()["uploaded"]) == 1
    assert r.json()["rejected"][0]["reason"] == "not an image or video"


async def test_same_filename_twice_does_not_replace_the_first(client, web, tmp_path):
    """`sync_media` keys on the URL, so colliding names would clobber silently."""
    settings.media_dir = str(tmp_path / "media")
    for _ in range(2):
        r = await client.post("/api/v1/photos", headers=web,
                              files=[("files", ("IMG_1234.png", PNG, "image/png"))])
        assert r.status_code == 201, r.text

    listed = (await client.get("/api/v1/photos", headers=web)).json()
    assert len(listed) == 2
    assert listed[0]["url"] != listed[1]["url"]


async def test_delete_moves_the_file_to_trash_and_reconcile_leaves_it_gone(
        client, web, tmp_path):
    """
    Deleting the row alone would let the next reconcile recreate the asset.
    """
    settings.media_dir = str(tmp_path / "media")
    uploaded = (await client.post(
        "/api/v1/photos", headers=web,
        files=[("files", ("gone.png", PNG, "image/png"))])).json()["uploaded"][0]

    r = await client.delete(f"/api/v1/photos/{uploaded['id']}", headers=web)
    assert r.status_code == 200, r.text

    trashed = list((tmp_path / "media" / ".trash").iterdir())
    assert len(trashed) == 1
    assert trashed[0].read_bytes() == PNG

    # The listing reconciles on the way in; the photo must not come back.
    assert (await client.get("/api/v1/photos", headers=web)).json() == []


async def test_caption_and_album_membership_round_trip(client, web, tmp_path):
    settings.media_dir = str(tmp_path / "media")
    uploaded = (await client.post(
        "/api/v1/photos", headers=web,
        files=[("files", ("x.png", PNG, "image/png"))])).json()["uploaded"][0]

    album = (await client.post("/api/v1/albums", headers=web,
                               json={"title": "Holiday"})).json()

    r = await client.patch(f"/api/v1/photos/{uploaded['id']}", headers=web,
                           json={"caption": "At the beach",
                                 "album_ids": [album["id"]]})
    assert r.status_code == 200, r.text
    assert r.json()["caption"] == "At the beach"
    assert r.json()["album_ids"] == [album["id"]]

    # The device reads `album_ids` as comma-separated strings; the stored shape
    # must not drift.
    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(Message))).scalars().first()
    assert row.album_ids == str(album["id"])


async def test_deleting_an_album_keeps_its_photos(client, web, tmp_path):
    settings.media_dir = str(tmp_path / "media")
    uploaded = (await client.post(
        "/api/v1/photos", headers=web,
        files=[("files", ("x.png", PNG, "image/png"))])).json()["uploaded"][0]
    album = (await client.post("/api/v1/albums", headers=web,
                               json={"title": "Temp"})).json()
    await client.patch(f"/api/v1/photos/{uploaded['id']}", headers=web,
                       json={"album_ids": [album["id"]]})

    assert (await client.delete(f"/api/v1/albums/{album['id']}",
                                headers=web)).status_code == 200

    listed = (await client.get("/api/v1/photos", headers=web)).json()
    assert len(listed) == 1                      # still in the library
    assert listed[0]["album_ids"] == []


async def test_the_last_album_cannot_be_deleted(client, web, tmp_path):
    settings.media_dir = str(tmp_path / "media")
    albums = (await client.get("/api/v1/albums", headers=web)).json()
    assert len(albums) == 1
    r = await client.delete(f"/api/v1/albums/{albums[0]['id']}", headers=web)
    assert r.status_code == 409


async def test_photos_require_authentication(client, web):
    assert (await client.get("/api/v1/photos")).status_code == 401
    assert (await client.get("/api/v1/albums")).status_code == 401


async def test_creating_a_sitting_returns_the_same_shape_as_listing_one(client, web):
    """
    #87: `create_sitting` built its own payload and left `note` out of it, so a
    meal planned from the web app came back without the note it had just been
    given, while the same meal listed a moment later had it. The web app's
    `Sitting` type promised the field either way.

    Typing the route caught it — `SittingOut` refused the response — and both
    now go through one `sitting_json`. Asserting the *keys* rather than the note
    alone, because the failure was a whole builder drifting, not one field.
    """
    day = dt.date.today().isoformat()
    created = (await client.post("/api/v1/meals/sittings", headers=web, json={
        "summary": "Tacos", "date": day, "note": "extra lime"})).json()

    listed = (await client.get(
        f"/api/v1/meals/sittings?after={day}&before={day}", headers=web)).json()

    assert created["note"] == "extra lime"
    assert set(created) == set(listed[0])
    assert created == listed[0]


async def test_importing_a_recipe_from_a_url(client, web, monkeypatch):
    """
    #64 end to end, with the fetch stubbed — no network in tests.

    Asserts both halves are written: the structured `ingredients` column, which
    is what makes `add_to_grocery_list` deterministic for imported recipes, and
    the `Ingredients:`/`Instructions:` body the frame renders.
    """
    from skylight_local.services import recipe_import

    async def fake_fetch(url, client=None):
        assert url == "https://example.com/pizza"
        return ('<html><head><script type="application/ld+json">'
                '{"@context":"https://schema.org","@type":"Recipe",'
                '"name":"Margherita","recipeIngredient":["Dough","Basil"],'
                '"recipeInstructions":[{"@type":"HowToStep","text":"Bake it."}]}'
                '</script></head><body></body></html>')

    monkeypatch.setattr(recipe_import, "fetch", fake_fetch)

    r = await client.post("/api/v1/recipes/import", headers=web,
                          json={"url": "https://example.com/pizza"})
    assert r.status_code == 201, r.text
    body = r.json()

    assert body["summary"] == "Margherita"
    assert body["ingredients"] == "Dough\nBasil"
    assert body["parsed_ingredients"] == ["Dough", "Basil"]
    assert [s["kind"] for s in body["sections"]] == ["ingredients", "steps"]
    assert body["sections"][1]["items"] == ["Bake it."]


async def test_importing_from_a_private_address_is_refused(client, web):
    """The SSRF guard runs before any request; the API surfaces it as a 422."""
    r = await client.post("/api/v1/recipes/import", headers=web,
                          json={"url": "http://192.168.1.10:8010/hq/frames"})
    assert r.status_code == 422
    assert r.json()["error"]["field"] == "url"


async def test_an_imported_recipe_reaches_the_grocery_list(client, web, household):
    """
    The payoff #64 is really about: `add_to_grocery_list` reads the structured
    column, so #27 cannot apply to an imported recipe.
    """
    from skylight_local.models import ListModel
    from skylight_local import db as dbmod
    from skylight_local.services import recipe_import

    async with dbmod.sessionmaker()() as s:
        s.add(ListModel(household_id=household.id, label="Shopping",
                        kind="shopping", default_grocery_list=True))
        await s.commit()

    async def fake_fetch(url, client=None):
        return ('<script type="application/ld+json">'
                '{"@type":"Recipe","name":"Soup",'
                '"recipeIngredient":["Onion","Carrot"],'
                '"recipeInstructions":"Simmer."}</script>')

    import pytest as _pytest
    monkeypatch = _pytest.MonkeyPatch()
    monkeypatch.setattr(recipe_import, "fetch", fake_fetch)
    try:
        recipe = (await client.post("/api/v1/recipes/import", headers=web,
                                    json={"url": "https://example.com/soup"})).json()
    finally:
        monkeypatch.undo()

    r = await client.post(f"/api/v1/recipes/{recipe['id']}/add_to_grocery_list",
                          headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["added"] == 2
    assert r.json()["items"] == ["Onion", "Carrot"]


# ---- recipe import: the model fallback, end to end (#132) -------------------

BLOG_PAGE = (
    '<html><head><style>.ad{display:none}</style></head><body>'
    '<nav>Home</nav><h1>Grandma\'s Pancakes</h1>'
    '<ul><li>2 cups flour</li><li>1 egg</li></ul>'
    '<ol><li>Mix.</li><li>Fry.</li></ol><footer>Copyright</footer>'
    '</body></html>')


async def test_a_blog_with_no_markup_imports_via_the_model(client, web, monkeypatch):
    from skylight_local.services import recipe_import

    # The point of #132: a page with no JSON-LD used to be a dead end, which is
    # most food blogs.
    async def fake_fetch(url, client=None):
        return BLOG_PAGE
    monkeypatch.setattr(recipe_import, "fetch", fake_fetch)

    seen = {}

    async def fake_model(session, household_id, html, source_url=None):
        seen["text"] = recipe_import.visible_text(html)
        return recipe_import.ImportedRecipe(
            name="Grandma's Pancakes",
            ingredients=["2 cups flour", "1 egg"],
            instructions=["Mix.", "Fry."],
            source_url=source_url, inferred=True,
            inferred_by="ollama/gemma4:12b")
    monkeypatch.setattr(recipe_import, "from_model", fake_model)

    r = await client.post("/api/v1/recipes/import", headers=web,
                          json={"url": "https://blog.example/pancakes"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["summary"] == "Grandma's Pancakes"
    assert body["parsed_ingredients"] == ["2 cups flour", "1 egg"]
    # Downstream is unchanged: the same `Ingredients:`/`Instructions:` shape the
    # frame renders for a curated recipe, so #27 stays fixed.
    assert [s["kind"] for s in body["sections"]] == ["ingredients", "steps"]
    # And it says it was a guess.
    assert body["inferred"] is True
    assert body["inferred_by"] == "ollama/gemma4:12b"
    # The model was handed a readable page, not markup.
    assert "2 cups flour" in seen["text"] and "<li>" not in seen["text"]


async def test_a_parsed_recipe_is_not_marked_inferred(client, web, monkeypatch):
    from skylight_local.services import recipe_import

    async def fake_fetch(url, client=None):
        return ('<html><head><script type="application/ld+json">'
                '{"@type":"Recipe","name":"Soup",'
                '"recipeIngredient":["Water"],"recipeInstructions":"Boil."}'
                '</script></head><body></body></html>')
    monkeypatch.setattr(recipe_import, "fetch", fake_fetch)

    r = await client.post("/api/v1/recipes/import", headers=web,
                          json={"url": "https://example.com/soup"})
    assert r.status_code == 201, r.text
    assert r.json()["inferred"] is False
    assert r.json()["inferred_by"] is None


async def test_a_blog_the_model_cannot_read_still_says_what_is_wrong(
        client, web, monkeypatch):
    from skylight_local.services import recipe_import

    async def fake_fetch(url, client=None):
        return BLOG_PAGE
    monkeypatch.setattr(recipe_import, "fetch", fake_fetch)

    async def no_opinion(*a, **k):
        return None
    monkeypatch.setattr(recipe_import, "from_model", no_opinion)

    r = await client.post("/api/v1/recipes/import", headers=web,
                          json={"url": "https://blog.example/pancakes"})
    assert r.status_code == 422
    assert "schema.org Recipe" in r.json()["error"]["message"]
