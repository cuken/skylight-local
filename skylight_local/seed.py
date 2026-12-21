"""
Default content for a new household.

Upstream ships a household with content already in it — the capture shows two
lists (one flagged `default_grocery_list`) and four meal categories. Ours
started completely empty, so the device rendered blank Lists and Meals tabs with
no way to create the first item. Observed against the real client 2026-08-07.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .default_recipes import DEFAULT_RECIPES
from .models import ListModel, MealCategory, Recipe, TaskBoxItem

DEFAULT_LISTS = [
    # (label, kind, default_grocery_list) — `shopping` is the wire value; the UI says "Grocery"
    ("Shopping", "shopping", True),
    ("To-Dos", "to_do", False),
]

# Upstream's four, in order, with the colours observed in the device UI.
DEFAULT_MEAL_CATEGORIES = [
    ("Breakfast", "#E8AE76"),
    ("Lunch", "#7FA8E8"),
    ("Dinner", "#6FC9A2"),
    ("Snack", "#E695B0"),
]

#: The Task Box a new account arrives with — `(summary, emoji, routine)`.
#:
#: Read off a fresh upstream account on 2026-08-20, in order. This is why the
#: captured account had "Laundry" in its Task Box without anyone having saved
#: one: the box ships seeded, and a household that starts empty makes the app's
#: Task Box tab look broken in exactly the way blank Lists and Meals tabs did
#: (see this module's header).
#:
#: The split is upstream's: the nine chores carry no emoji and are not
#: routines, the eight personal-care ones carry an emoji and are.
DEFAULT_TASK_BOX = [
    ("Laundry", None, False),
    ("Dishes", None, False),
    ("Clean room", None, False),
    ("Vacuum", None, False),
    ("Take out trash", None, False),
    ("Clean bathroom", None, False),
    ("Set the table", None, False),
    ("Clear the table", None, False),
    ("Put away toys", None, False),
    ("Make bed", "\U0001F6CF\uFE0F", True),
    ("Brush teeth", "\U0001FAA5", True),
    ("Shower", "\U0001F6BF", True),
    ("Bath", "\U0001F6C1", True),
    ("Homework", "\U0001F4DD", True),
    ("Skincare", "\U0001F9F4", True),
    ("Wash face", "\U0001F9FD", True),
    ("Do hair", "\U0001FA9E", True),
]


async def seed_household(session: AsyncSession, household_id: int) -> dict:
    """Idempotent: only creates what's missing."""
    created = {"lists": 0, "meal_categories": 0, "recipes": 0, "task_box": 0}

    have = {l.label for l in (await session.execute(
        select(ListModel).where(ListModel.household_id == household_id)
    )).scalars().all()}
    for pos, (label, kind, is_grocery) in enumerate(DEFAULT_LISTS):
        if label in have:
            continue
        session.add(ListModel(household_id=household_id, label=label, kind=kind,
                              default_grocery_list=is_grocery, position=pos,
                              color="#6E9BE0"))
        created["lists"] += 1

    have_mc = {m.label for m in (await session.execute(
        select(MealCategory).where(MealCategory.household_id == household_id)
    )).scalars().all()}
    for pos, (label, color) in enumerate(DEFAULT_MEAL_CATEGORIES):
        if label in have_mc:
            continue
        session.add(MealCategory(household_id=household_id, label=label,
                                 color=color, enabled=True, position=pos))
        created["meal_categories"] += 1

    # Categories have to exist before recipes can point at them, and the ones
    # just added are still pending.
    await session.flush()
    created["recipes"] = await _seed_recipes(session, household_id)

    await session.commit()
    have = {t.summary for t in (await session.execute(
        select(TaskBoxItem).where(TaskBoxItem.household_id == household_id)
    )).scalars().all()}
    for pos, (summary, emoji, routine) in enumerate(DEFAULT_TASK_BOX):
        if summary in have:
            continue
        session.add(TaskBoxItem(household_id=household_id, summary=summary,
                                emoji_icon=emoji, routine=routine, position=pos))
        created["task_box"] += 1
    await session.commit()

    return created


async def _seed_recipes(session: AsyncSession, household_id: int) -> int:
    """
    The starter Recipe Box — see `default_recipes.py`.

    Matched on `summary`, so a household that already has "Pancakes" keeps its
    own rather than gaining a duplicate. That also makes a re-seed safe and
    means a user's edits are never clobbered: we only ever add what is absent.
    Two entries sharing a summary would seed only the first.
    """
    by_label = {m.label: m.id for m in (await session.execute(
        select(MealCategory).where(MealCategory.household_id == household_id)
    )).scalars().all()}

    have = {r.summary for r in (await session.execute(
        select(Recipe).where(Recipe.household_id == household_id)
    )).scalars().all()}

    added = 0
    for entry in DEFAULT_RECIPES:
        summary = entry["summary"]
        if not summary or summary in have:
            continue
        session.add(Recipe(
            household_id=household_id,
            summary=summary,
            description=entry["description"] or "",
            # An unknown category is left null rather than guessed; the
            # relationship is omitted on the wire in that case (see
            # `meals._rel_required`), which the client accepts.
            meal_category_id=by_label.get(entry["category"]),
            draft=False,
        ))
        have.add(summary)
        added += 1
    return added
