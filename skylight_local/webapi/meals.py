"""
Meals, recipes and sittings on the web API.

A **recipe** lives in the recipe box with no date. A **sitting** is a recipe
placed on a day, and carries its own rrule — so meal planning has the same
recurrence machinery as the calendar, and `routers/meals.py::expand` is imported
rather than reimplemented for exactly that reason.

Recipes get a real editor here for the first time: they exist on the frame, but
the frame is a wall panel with no keyboard.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional
from uuid import UUID
import os
from pathlib import Path

import httpx
from sqlalchemy.dialects.sqlite import insert
from ..config import settings

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import ListItem, ListModel, MealCategory, Recipe, Sitting
from ..services import meals as svc
from ..services import recipe_import
from ..services.meals import expand, recipe_ingredients, recipe_sections
from ..webauth import (CAP_WRITE, WebError, WebPrincipal, current_household,
                       requires)

router = APIRouter(prefix="/api/v1", tags=["meals"])

#: Upstream caps how many meal categories the device will show at once.
MAX_ENABLED_CATEGORIES = 4


def _date(value: Optional[str], field: str) -> Optional[dt.date]:
    if value is None:
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise WebError(422, f"Could not parse {field}: {value!r}", field=field)


def _midnight(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(), tzinfo=dt.timezone.utc)


# ---------------------------------------------------------------------------
# categories
# ---------------------------------------------------------------------------

class CategoryBody(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    color: str = "#E5A263"
    enabled: bool = True


# ---------------------------------------------------------------------------
# response models
#
# `-> dict` published `{"type": "object", "additionalProperties": true}`, so the
# generated client (#70) typed every response as `Record<string, unknown>` and
# `web/src/api.ts` went on hand-writing the shapes. These models are what let
# those interfaces be deleted (#87).
#
# The `*_json` helpers stay as the constructors — they carry the reasoning about
# *why* each field is what it is, and moving that into a model would only put it
# somewhere less useful. FastAPI validates their output against these.
# ---------------------------------------------------------------------------

class MealCategoryOut(BaseModel):
    id: int
    label: str
    color: str
    enabled: bool
    position: int


class RecipeSectionOut(BaseModel):
    """One headed block of a recipe body — see `services.meals.recipe_sections`."""
    heading: Optional[str]
    kind: str
    items: list[str]


class RecipeOut(BaseModel):
    id: int
    summary: str
    description: Optional[str]
    ingredients: Optional[str]
    #: The grocery-list parse. Empty is a normal answer, not an error (#27).
    parsed_ingredients: list[str]
    #: The whole body for reading. Not a superset of the above (#77).
    sections: list[RecipeSectionOut]
    meal_category_id: Optional[int]
    #: A model read this off a page that published no schema.org markup (#132),
    #: so the fields are inferred rather than parsed from a contract. Surfaced
    #: because "the site said this" and "a model thought this" deserve
    #: different amounts of trust from whoever is cooking from it.
    inferred: bool = False
    inferred_by: Optional[str] = None


class SittingOut(BaseModel):
    #: `<sitting id>-<date>`; one row expands to one of these per occurrence, so
    #: this is not the row id and `sitting_id` is.
    id: str
    sitting_id: int
    date: str
    summary: str
    note: Optional[str]
    recipe_id: Optional[int]
    meal_category_id: Optional[int]
    recurring: bool


class DeletedOut(BaseModel):
    deleted: int


class AddedOut(BaseModel):
    list_id: int
    added: int
    items: list[str]


def category_json(row: MealCategory) -> dict:
    return {"id": row.id, "label": row.label, "color": row.color,
            "enabled": row.enabled, "position": row.position}


def sitting_json(row: Sitting, occurrence: str) -> dict:
    """
    One occurrence of a sitting.

    There used to be two of these — the listing built one shape and
    `create_sitting` built another that **omitted `note`**, so a meal planned
    from the web app came back without the note it was just given while the same
    meal listed a moment later had it. `SittingOut` caught it the moment the
    route was typed (#87). One builder now, so they cannot disagree again.
    """
    return {
        "id": f"{row.id}-{occurrence}",
        "sitting_id": row.id,
        "date": occurrence,
        "summary": row.summary,
        "note": row.note,
        "recipe_id": row.recipe_id,
        "meal_category_id": row.meal_category_id,
        "recurring": bool(row.recurring),
    }


@router.get("/meals/categories", response_model=list[MealCategoryOut])
async def list_categories(principal: WebPrincipal = Depends(current_household),
                          session: AsyncSession = Depends(get_session)) -> list[dict]:
    rows = (await session.execute(
        select(MealCategory)
        .where(MealCategory.household_id == principal.household_id)
        .order_by(MealCategory.position, MealCategory.id)
    )).scalars().all()
    return [category_json(c) for c in rows]


@router.post("/meals/categories", status_code=201, response_model=MealCategoryOut)
async def create_category(body: CategoryBody,
                          principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                          session: AsyncSession = Depends(get_session)) -> dict:
    if body.enabled:
        enabled = (await session.execute(
            select(func.count()).select_from(MealCategory)
            .where(MealCategory.household_id == principal.household_id,
                   MealCategory.enabled == True)  # noqa: E712
        )).scalar_one()
        if enabled >= MAX_ENABLED_CATEGORIES:
            raise WebError(409, f"At most {MAX_ENABLED_CATEGORIES} categories can "
                                f"be enabled at once.", field="enabled")
    position = (await session.execute(
        select(func.coalesce(func.max(MealCategory.position), -1) + 1)
        .where(MealCategory.household_id == principal.household_id)
    )).scalar_one()
    row = MealCategory(household_id=principal.household_id, label=body.label.strip(),
                       color=body.color, enabled=body.enabled, position=position)
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return category_json(row)


class CategoryUpdate(BaseModel):
    label: Optional[str] = Field(default=None, min_length=1, max_length=160)
    color: Optional[str] = None
    enabled: Optional[bool] = None
    position: Optional[int] = None


async def _owned_category(session: AsyncSession, household_id: int,
                          category_id: int) -> MealCategory:
    try:
        return await svc.owned_category(category_id, household_id, session)
    except svc.MealNotFound as exc:
        raise WebError(404, str(exc))


@router.patch("/meals/categories/{category_id}", response_model=MealCategoryOut)
async def update_category(category_id: int, body: CategoryUpdate,
                          principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                          session: AsyncSession = Depends(get_session)) -> dict:
    """
    Rename, recolour, reorder, or enable/disable a meal category.

    Enabling one is capped the same way creating one is: the device renders at
    most `MAX_ENABLED_CATEGORIES`, so letting the browser exceed it would put
    rows on screen that the panel silently drops.
    """
    row = await _owned_category(session, principal.household_id, category_id)
    changes = body.model_dump(exclude_unset=True, exclude_none=True)

    if changes.get("enabled") and not row.enabled:
        enabled = (await session.execute(
            select(func.count()).select_from(MealCategory)
            .where(MealCategory.household_id == principal.household_id,
                   MealCategory.enabled == True)  # noqa: E712
        )).scalar_one()
        if enabled >= MAX_ENABLED_CATEGORIES:
            raise WebError(409, f"At most {MAX_ENABLED_CATEGORIES} categories can "
                                f"be enabled at once.", field="enabled")

    if "label" in changes:
        changes["label"] = changes["label"].strip()
    for key, value in changes.items():
        setattr(row, key, value)
    await session.commit()
    await session.refresh(row)
    return category_json(row)


@router.delete("/meals/categories/{category_id}", response_model=DeletedOut)
async def delete_category(category_id: int,
                          principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                          session: AsyncSession = Depends(get_session)) -> dict:
    """
    Delete a meal category.

    Sittings and recipes that pointed at it keep their row and lose the
    reference, rather than disappearing with it — a planned meal outliving the
    category someone filed it under is the lesser surprise.
    """
    row = await _owned_category(session, principal.household_id, category_id)
    for model in (Sitting, Recipe):
        for orphan in (await session.execute(
            select(model).where(model.household_id == principal.household_id,
                                model.meal_category_id == category_id)
        )).scalars().all():
            orphan.meal_category_id = None
    await session.delete(row)
    await session.commit()
    return {"deleted": category_id}


# ---------------------------------------------------------------------------
# recipes
# ---------------------------------------------------------------------------

class RecipeCreate(BaseModel):
    summary: str = Field(min_length=1, max_length=512)
    description: Optional[str] = None
    ingredients: Optional[str] = None
    meal_category_id: Optional[int] = None


class RecipeImport(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    meal_category_id: Optional[int] = None


class RecipeUpdate(BaseModel):
    summary: Optional[str] = Field(default=None, min_length=1, max_length=512)
    description: Optional[str] = None
    ingredients: Optional[str] = None
    meal_category_id: Optional[int] = None


def recipe_json(row: Recipe) -> dict:
    return {
        "id": row.id,
        "summary": row.summary,
        "description": row.description,
        "ingredients": row.ingredients,
        # Parsed the same way `add_to_grocery_list` parses it, so the UI can
        # show exactly what pressing that button would add.
        "parsed_ingredients": recipe_ingredients(row),
        # The whole body, in order and with nothing dropped, for the reading
        # view. Not a superset of the above: `parsed_ingredients` is the
        # grocery-list question and this is the cooking one (#77).
        "sections": recipe_sections(row),
        "meal_category_id": row.meal_category_id,
        # `or False` / `or None`: rows that predate these columns read back as
        # NULL, and a null `inferred` would serialise as "unknown" where the
        # honest answer is "no, this was parsed" (#132).
        "inferred": bool(row.inferred),
        "inferred_by": row.inferred_by or None,
    }


async def _owned_recipe(session: AsyncSession, household_id: int,
                        recipe_id: int) -> Recipe:
    row = await session.get(Recipe, recipe_id)
    if row is None or row.household_id != household_id:
        raise WebError(404, f"No such recipe: {recipe_id}.")
    return row


@router.get("/recipes", response_model=list[RecipeOut])
async def list_recipes(principal: WebPrincipal = Depends(current_household),
                       session: AsyncSession = Depends(get_session)) -> list[dict]:
    rows = (await session.execute(
        select(Recipe).where(Recipe.household_id == principal.household_id,
                             Recipe.draft == False)  # noqa: E712
        .order_by(Recipe.summary)
    )).scalars().all()
    return [recipe_json(r) for r in rows]


@router.get("/recipes/{recipe_id}", response_model=RecipeOut)
async def get_recipe(recipe_id: int,
                     principal: WebPrincipal = Depends(current_household),
                     session: AsyncSession = Depends(get_session)) -> dict:
    """
    One recipe, so the reading view is a page you can link to and reload
    rather than a row the list happens to be holding (#77).
    """
    return recipe_json(await _owned_recipe(session, principal.household_id,
                                           recipe_id))


@router.post("/recipes", status_code=201, response_model=RecipeOut)
async def create_recipe(body: RecipeCreate,
                        principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                        session: AsyncSession = Depends(get_session)) -> dict:
    row = Recipe(household_id=principal.household_id, summary=body.summary.strip(),
                 description=body.description, ingredients=body.ingredients,
                 meal_category_id=body.meal_category_id, draft=False)
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return recipe_json(row)


@router.post("/recipes/import", status_code=201, response_model=RecipeOut)
async def import_recipe(body: RecipeImport,
                        principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                        session: AsyncSession = Depends(get_session)) -> dict:
    """
    Import a recipe from a URL, via the page's schema.org Recipe markup (#64).

    Writes **both** fields, each for its own reader: `ingredients` gets the
    structured list, which is what `recipe_ingredients` prefers and what makes
    `add_to_grocery_list` deterministic for imported recipes; `description` gets
    upstream's `Ingredients:` / `Instructions:` shape, so the frame renders this
    like any curated recipe and `recipe_sections` finds the same headings.

    Declared before `/recipes/{recipe_id}` would be a concern with a string
    path param — it is not, since that one is typed `int` and `import` cannot
    match it.
    """
    try:
        # session/household passed so a page with no JSON-LD can fall back to
        # the bound model (#132). A page that *has* markup never reaches it —
        # `from_url` only tries the model after the deterministic parse fails.
        imported = await recipe_import.from_url(
            body.url.strip(), session=session,
            household_id=principal.household_id)
    except recipe_import.UnsafeURL as exc:
        raise WebError(422, str(exc), field="url")
    except recipe_import.ImportError_ as exc:
        raise WebError(422, str(exc), field="url")

    row = Recipe(
        household_id=principal.household_id,
        summary=imported.name,
        description=recipe_import.to_description(imported.ingredients,
                                                 imported.instructions),
        ingredients="\n".join(imported.ingredients),
        meal_category_id=body.meal_category_id,
        draft=False,
        inferred=imported.inferred,
        inferred_by=imported.inferred_by,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return recipe_json(row)


@router.patch("/recipes/{recipe_id}", response_model=RecipeOut)
async def update_recipe(recipe_id: int, body: RecipeUpdate,
                        principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                        session: AsyncSession = Depends(get_session)) -> dict:
    row = await _owned_recipe(session, principal.household_id, recipe_id)
    for key, value in body.model_dump(exclude_unset=True).items():
        setattr(row, key, value)
    await session.commit()
    await session.refresh(row)
    return recipe_json(row)


@router.delete("/recipes/{recipe_id}", response_model=DeletedOut)
async def delete_recipe(recipe_id: int,
                        principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                        session: AsyncSession = Depends(get_session)) -> dict:
    row = await _owned_recipe(session, principal.household_id, recipe_id)
    # Sittings reference the recipe but carry their own summary, so a planned
    # meal survives its recipe being deleted rather than vanishing off the plan.
    for sitting in (await session.execute(
        select(Sitting).where(Sitting.recipe_id == recipe_id)
    )).scalars().all():
        sitting.recipe_id = None
    await session.delete(row)
    await session.commit()
    return {"deleted": recipe_id}


@router.post("/recipes/{recipe_id}/add_to_grocery_list", response_model=AddedOut)
async def add_to_grocery_list(recipe_id: int,
                              principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                              session: AsyncSession = Depends(get_session)) -> dict:
    """
    Add the recipe's ingredients to the default grocery list.

    One implementation, shared with `/hq` — see
    `services.meals.add_recipe_to_grocery_list`. This endpoint used to carry its
    own, and the two had drifted: the device's refused outright when no list was
    marked as the default, while this one quietly fell back to the first
    shopping list.

    Fails loudly when nothing could be parsed. Silently adding zero items is the
    behaviour #27 was filed about, and it is worse than an error: the button
    appears to work and the list stays empty.
    """
    recipe = await _owned_recipe(session, principal.household_id, recipe_id)
    try:
        grocery, created = await svc.add_recipe_to_grocery_list(
            session, principal.household_id, recipe)
    except svc.NoIngredients as exc:
        raise WebError(422, str(exc), field="ingredients")
    except svc.NoGroceryList as exc:
        raise WebError(409, str(exc))

    return {"list_id": grocery.id, "added": len(created),
            "items": [item.label for item in created]}


# ---------------------------------------------------------------------------
# sittings — a recipe placed on a day
# ---------------------------------------------------------------------------

class MealieHit(BaseModel):
    id: UUID
    name: str = Field(min_length=1, max_length=512)


async def _mealie_get(path: str, params=None):
    # This host-level credential belongs only to the static household.
    url = os.getenv("SKYLIGHT_MEALIE_URL", "")
    try:
        token = Path(os.environ["SKYLIGHT_MEALIE_TOKEN_FILE"]).read_text().strip()
        if not url.startswith("https://") or not token or settings.web_auth != "static":
            raise ValueError
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.get(url.rstrip("/") + path, params=params,
                                        headers={"Authorization": "Bearer " + token})
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, OSError, KeyError, ValueError):
        raise WebError(503, "Mealie is unavailable. You can still use Skylight recipes.") from None


@router.get("/meals/mealie", response_model=list[MealieHit])
async def search_mealie(q: str = Query(min_length=1, max_length=150),
                        principal: WebPrincipal = Depends(requires(CAP_WRITE))):
    if principal.subject != "static" or "static" not in principal.roles:
        raise WebError(403, "Mealie is configured for the static household only.")
    data = await _mealie_get("/api/recipes", {"search": q, "perPage": 20})
    return [MealieHit.model_validate(item) for item in data["items"]]


@router.post("/meals/mealie/{source_id}", response_model=RecipeOut)
async def select_mealie(source_id: UUID, principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                        session: AsyncSession = Depends(get_session)):
    if principal.subject != "static" or "static" not in principal.roles:
        raise WebError(403, "Mealie is configured for the static household only.")
    source = MealieHit.model_validate(await _mealie_get(f"/api/recipes/{source_id}"))
    if source.id != source_id:
        raise WebError(502, "Unexpected recipe from Mealie.")
    await session.execute(insert(Recipe).values(household_id=principal.household_id,
                          mealie_id=str(source.id), summary=source.name).on_conflict_do_nothing())
    row = (await session.scalars(select(Recipe).where(Recipe.household_id == principal.household_id,
                                Recipe.mealie_id == str(source.id)))).one()
    result = recipe_json(row)
    await session.commit()
    return result


class SittingCreate(BaseModel):
    request_id: Optional[UUID] = None
    summary: str = Field(min_length=1, max_length=512)
    date: str
    meal_category_id: Optional[int] = None
    recipe_id: Optional[int] = None
    note: Optional[str] = None
    rrule: Optional[str] = None


@router.get("/meals/sittings", response_model=list[SittingOut])
async def list_sittings(
    after: Optional[str] = Query(default=None),
    before: Optional[str] = Query(default=None),
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    """Sittings in the window, recurring ones expanded to one entry per date."""
    today = dt.date.today()
    lo = _date(after, "after") or today
    hi = _date(before, "before") or (lo + dt.timedelta(days=30))
    if hi < lo:
        raise WebError(422, "`before` precedes `after`.", field="before")

    rows = (await session.execute(
        select(Sitting).where(Sitting.household_id == principal.household_id,
                              Sitting.draft == False)  # noqa: E712
        .order_by(Sitting.date, Sitting.id)
    )).scalars().all()

    out: list[dict] = []
    for sitting in rows:
        for occurrence in expand(sitting, lo, hi):
            out.append(sitting_json(sitting, occurrence))
    out.sort(key=lambda s: (s["date"], s["id"]))
    return out


@router.post("/meals/sittings", status_code=201, response_model=SittingOut)
async def create_sitting(body: SittingCreate,
                         principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                         session: AsyncSession = Depends(get_session)) -> dict:
    day = _date(body.date, "date")
    if body.recipe_id is not None:
        await _owned_recipe(session, principal.household_id, body.recipe_id)
    if body.meal_category_id is not None:
        await _owned_category(session, principal.household_id, body.meal_category_id)
    values = dict(
        household_id=principal.household_id,
        summary=body.summary.strip(),
        note=body.note,
        date=_midnight(day),
        recipe_id=body.recipe_id,
        meal_category_id=body.meal_category_id,
        rrule=body.rrule,
        recurring=bool(body.rrule),
        draft=False,
    )
    if body.request_id:
        key = str(body.request_id)
        await session.execute(insert(Sitting).values(**values, request_id=key).on_conflict_do_nothing())
        row = (await session.scalars(select(Sitting).where(Sitting.household_id == principal.household_id,
                                     Sitting.request_id == key))).one()
    else:
        row = Sitting(**values)
        session.add(row)
    await session.commit()
    await session.refresh(row)
    return sitting_json(row, row.date.date().isoformat())


class SittingUpdate(BaseModel):
    summary: Optional[str] = Field(default=None, min_length=1, max_length=512)
    date: Optional[str] = None
    meal_category_id: Optional[int] = None
    recipe_id: Optional[int] = None
    note: Optional[str] = None
    rrule: Optional[str] = None


class InstancesOut(BaseModel):
    """The dates a sitting actually falls on, EXDATEs already removed."""
    sitting_id: int
    dates: list[str]


async def _owned_sitting(session: AsyncSession, household_id: int,
                         sitting_id: int) -> Sitting:
    try:
        return await svc.owned_sitting(sitting_id, household_id, session)
    except svc.MealNotFound as exc:
        raise WebError(404, str(exc))


def _sitting_body(body: SittingUpdate) -> dict:
    """
    Our field names, mapped onto the service's wire names.

    `recipe_id` is `meal_recipe_id` there because that is what the client's
    `SittingPatchRequest` calls it, and the service speaks that vocabulary for
    both surfaces.
    """
    sent = body.model_dump(exclude_unset=True)
    out = {k: v for k, v in sent.items() if k != "recipe_id"}
    if "recipe_id" in sent:
        out["meal_recipe_id"] = sent["recipe_id"]
    return out


@router.get("/meals/sittings/{sitting_id}/instances", response_model=InstancesOut)
async def sitting_instances(
    sitting_id: int,
    after: Optional[str] = Query(default=None),
    before: Optional[str] = Query(default=None),
    principal: WebPrincipal = Depends(current_household),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Which days this sitting lands on — so an editor can offer "just this one".

    Expansion (and EXDATE removal) is the service's, so the dates offered here
    are exactly the dates the listing shows.
    """
    row = await _owned_sitting(session, principal.household_id, sitting_id)
    lo = _date(after, "after") or dt.date.today()
    hi = _date(before, "before") or (lo + dt.timedelta(days=90))
    if hi < lo:
        raise WebError(422, "`before` precedes `after`.", field="before")
    return {"sitting_id": row.id, "dates": expand(row, lo, hi)}


@router.patch("/meals/sittings/{sitting_id}", response_model=SittingOut)
async def update_sitting(sitting_id: int, body: SittingUpdate,
                         principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                         session: AsyncSession = Depends(get_session)) -> dict:
    """Edit the whole sitting — for one occurrence, use the instance route."""
    row = await _owned_sitting(session, principal.household_id, sitting_id)
    try:
        await svc.apply_sitting_fields(session, principal.household_id, row,
                                       _sitting_body(body))
    except svc.MealNotFound as exc:
        raise WebError(404, str(exc))
    except svc.MealError as exc:
        raise WebError(422, str(exc))
    await session.commit()
    await session.refresh(row)
    return sitting_json(row, svc.date_of(row.date).isoformat())


@router.patch("/meals/sittings/{sitting_id}/instances/{date}",
              response_model=SittingOut)
async def update_sitting_instance(
    sitting_id: int, date: str, body: SittingUpdate,
    apply_to: str = Query(default="single", description="single or all."),
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Edit one occurrence of a series — "just this Thursday".

    There is no override table. The service expresses it in the recurrence
    itself: EXDATE the original occurrence on the master and store the edit as a
    one-off sitting on that date, which is the same set of dates a real override
    would produce. Both surfaces call it, so a single-occurrence edit made in the
    browser and one made on the panel land identically.
    """
    row = await _owned_sitting(session, principal.household_id, sitting_id)
    try:
        day = svc.as_date(date, "date")
        target = await svc.edit_instance(session, principal.household_id, row,
                                         day, apply_to, _sitting_body(body))
    except svc.MealNotFound as exc:
        raise WebError(404, str(exc))
    except svc.MealError as exc:
        raise WebError(422, str(exc))
    await session.commit()
    await session.refresh(target)
    return sitting_json(target, svc.date_of(target.date).isoformat())


@router.delete("/meals/sittings/{sitting_id}/instances/{date}",
               response_model=DeletedOut)
async def delete_sitting_instance(
    sitting_id: int, date: str,
    apply_to: str = Query(default="single", description="single or all."),
    principal: WebPrincipal = Depends(requires(CAP_WRITE)),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """
    Remove one occurrence, or the whole series.

    `deleted` is `0` when a recurring occurrence was excluded rather than
    deleted: the row survives, one date fewer.
    """
    row = await _owned_sitting(session, principal.household_id, sitting_id)
    try:
        day = svc.as_date(date, "date")
        gone = await svc.delete_instance(session, row, day, apply_to)
    except svc.MealError as exc:
        raise WebError(422, str(exc))
    await session.commit()
    return {"deleted": gone[0] if gone else 0}


@router.delete("/meals/sittings/{sitting_id}", response_model=DeletedOut)
async def delete_sitting(sitting_id: int,
                         principal: WebPrincipal = Depends(requires(CAP_WRITE)),
                         session: AsyncSession = Depends(get_session)) -> dict:
    row = await session.get(Sitting, sitting_id)
    if row is None or row.household_id != principal.household_id:
        raise WebError(404, f"No such sitting: {sitting_id}.")
    await session.delete(row)
    await session.commit()
    return {"deleted": sitting_id}
