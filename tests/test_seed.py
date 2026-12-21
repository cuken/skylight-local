"""A new household must not be empty — upstream ships defaults."""
from skylight_local import db as dbmod
from skylight_local.models import Household
from skylight_local.seed import seed_household


async def test_seeds_lists_and_meal_categories(app):
    async with dbmod.sessionmaker()() as s:
        hh = Household(name="Fresh", timezone="America/New_York")
        s.add(hh); await s.commit(); await s.refresh(hh)
        made = await seed_household(s, hh.id)
    assert made["lists"] == 2
    assert made["meal_categories"] == 4
    # The Task Box ships seeded upstream too — a fresh account arrives with
    # these, which is why the captured one had "Laundry" in it without anyone
    # having saved a template (reference/MOBILE-API-WRITES.md).
    assert made["task_box"] == 17


async def test_seed_is_idempotent(app):
    async with dbmod.sessionmaker()() as s:
        hh = Household(name="Twice", timezone="UTC")
        s.add(hh); await s.commit(); await s.refresh(hh)
        await seed_household(s, hh.id)
        again = await seed_household(s, hh.id)
    assert again == {"lists": 0, "meal_categories": 0, "recipes": 0,
                     "task_box": 0}


async def test_grocery_list_is_flagged(app, client, bound):
    """The client needs exactly one default_grocery_list to target."""
    name, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        from sqlalchemy import select
        from skylight_local.models import Frame
        frame = (await s.execute(select(Frame).where(Frame.name == name))).scalar_one()
        await seed_household(s, frame.household_id)
    r = await client.get(f"/hq/frames/{name}/lists", headers=hdr)
    assert r.status_code == 200
    lists = r.json()["data"]
    grocery = [l for l in lists if l["attributes"].get("default_grocery_list")]
    assert len(grocery) == 1
    assert grocery[0]["attributes"]["kind"] == "shopping"


# ---- the curated Recipe Box --------------------------------------------------

async def test_default_recipes_are_seeded_and_categorised(app):
    """
    Upstream ships every household a Recipe Box; ours started empty, so Recipes
    and Meals looked broken-but-working.
    """
    from sqlalchemy import select
    from skylight_local.models import MealCategory, Recipe
    from skylight_local.default_recipes import DEFAULT_RECIPES

    async with dbmod.sessionmaker()() as s:
        hh = Household(name="Recipes", timezone="UTC")
        s.add(hh); await s.commit(); await s.refresh(hh)
        counts = await seed_household(s, hh.id)

        rows = (await s.execute(
            select(Recipe).where(Recipe.household_id == hh.id))).scalars().all()
        cats = {c.id: c.label for c in (await s.execute(
            select(MealCategory).where(MealCategory.household_id == hh.id))).scalars().all()}

    # Entries are deduped on summary.
    assert counts["recipes"] == len({r["summary"] for r in DEFAULT_RECIPES})
    assert len(rows) == counts["recipes"]

    labels = {r.summary for r in rows}
    assert {"Eggs", "Pancakes", "Tacos", "Yogurt"} <= labels

    # Every seeded recipe lands in one of the four seeded categories -- a
    # category-less recipe blanks the whole Recipes screen (see meals._rel_required).
    assert all(r.meal_category_id in cats for r in rows)
    assert {cats[r.meal_category_id] for r in rows} == {
        "Breakfast", "Lunch", "Dinner", "Snack"}


async def test_seeded_recipes_feed_the_grocery_list(app):
    """
    The starter recipes are written in the `Ingredients:`
    shape `recipe_ingredients()` parses, so `add_to_grocery_list` works out of
    the box (#27). Leftovers/Takeout/Eat Out genuinely have none.
    """
    from sqlalchemy import select
    from skylight_local.models import Recipe
    from skylight_local.routers.meals import recipe_ingredients

    async with dbmod.sessionmaker()() as s:
        hh = Household(name="Groceries", timezone="UTC")
        s.add(hh); await s.commit(); await s.refresh(hh)
        await seed_household(s, hh.id)
        rows = (await s.execute(
            select(Recipe).where(Recipe.household_id == hh.id))).scalars().all()

    parsed = {r.summary: recipe_ingredients(r) for r in rows}
    assert "Eggs" in parsed["Eggs"]
    assert parsed["Milk & Cereal"]
    # The three placeholders yield nothing, by design rather than by failure.
    for name in ("Leftovers", "Takeout", "Eat Out"):
        assert parsed.get(name) == [], name
    assert sum(1 for v in parsed.values() if v) >= 19


async def test_a_users_own_recipe_is_never_clobbered(app):
    """Re-seeding must not duplicate or overwrite what the household edited."""
    from sqlalchemy import select
    from skylight_local.models import Recipe

    async with dbmod.sessionmaker()() as s:
        hh = Household(name="Mine", timezone="UTC")
        s.add(hh); await s.commit(); await s.refresh(hh)
        s.add(Recipe(household_id=hh.id, summary="Pancakes",
                     description="MY pancakes", draft=False))
        await s.commit()

        await seed_household(s, hh.id)
        again = await seed_household(s, hh.id)

        rows = (await s.execute(
            select(Recipe).where(Recipe.household_id == hh.id,
                                 Recipe.summary == "Pancakes"))).scalars().all()

    assert again["recipes"] == 0, "re-seeding must add nothing"
    assert len(rows) == 1, "must not duplicate the user's recipe"
    assert rows[0].description == "MY pancakes", "must not overwrite it"


async def test_init_household_actually_seeds(app, monkeypatch, capsys):
    """
    Regression: `seed_household` was imported by the CLI and never called, so
    every new household came up with no lists, no meal categories and no
    recipes -- the exact blank-tabs failure seed.py exists to prevent.
    """
    from sqlalchemy import select
    from skylight_local import cli
    from skylight_local.models import ListModel, MealCategory, Recipe

    await cli.init_household("Fresh", "UTC")

    async with dbmod.sessionmaker()() as s:
        hh = (await s.execute(
            select(Household).where(Household.name == "Fresh"))).scalars().one()
        lists = (await s.execute(select(ListModel).where(
            ListModel.household_id == hh.id))).scalars().all()
        cats = (await s.execute(select(MealCategory).where(
            MealCategory.household_id == hh.id))).scalars().all()
        recipes = (await s.execute(select(Recipe).where(
            Recipe.household_id == hh.id))).scalars().all()

    assert len(lists) == 2, "a new household must get its default lists"
    assert len(cats) == 4, "…and its meal categories"
    assert recipes, "…and the curated Recipe Box"


async def test_the_task_box_defaults_split_chores_from_routines(app):
    """
    Upstream's own split, reproduced: the nine chores carry no emoji and are
    not routines; the eight personal-care ones carry an emoji and are.
    """
    from sqlalchemy import select
    from skylight_local.models import TaskBoxItem

    async with dbmod.sessionmaker()() as s:
        hh = Household(name="Boxed", timezone="UTC")
        s.add(hh); await s.commit(); await s.refresh(hh)
        await seed_household(s, hh.id)
        rows = (await s.execute(
            select(TaskBoxItem).where(TaskBoxItem.household_id == hh.id)
            .order_by(TaskBoxItem.position))).scalars().all()

    assert [r.summary for r in rows][:3] == ["Laundry", "Dishes", "Clean room"]
    chores = [r for r in rows if not r.routine]
    routines = [r for r in rows if r.routine]
    assert len(chores) == 9 and len(routines) == 8
    assert all(r.emoji_icon is None for r in chores)
    assert all(r.emoji_icon for r in routines)
