"""
Meals — categories, recipes (the Recipe Box) and sittings (a recipe on a date).

Two entities that are easy to conflate but are not the same thing:

* a **recipe** lives in the Recipe Box and has no date;
* a **sitting** is a recipe (or a bare summary) placed on a date, and it carries
  its own ``rrule`` — meal recurrence is RFC 5545, exactly like calendar events.

Wire format comes from ``reference/API-REFERENCE.md`` (live captures) and
``reference/api-schemas.json`` (the client's own serialisers); where the two
disagree the capture wins.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Iterable, Optional

from dateutil.rrule import rrulestr
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import current_frame
from ..db import get_session
from ..http_cache import conditional
from ..jsonapi import document, iso, resource
from ..models import Frame, ListItem, ListModel, MealCategory, Recipe, Sitting
from ..reqbody import parse_body
from ..services import meals as svc

router = APIRouter(prefix="/hq")

#: Upstream's Meal Planning screen offers four slots (Breakfast / Lunch /
#: Dinner / Other in the captured household); the capture shows exactly 4.
MAX_ENABLED_CATEGORIES = 4

#: Safety valve so a pathological ``rrule`` (FREQ=SECONDLY) can't hang a request.
MAX_INSTANCES = 750

#: How far past the last stored sitting we expand when the caller omits
#: ``date_max``. The client always sends the window; this only affects bare GETs.
DEFAULT_WINDOW_DAYS = 365


# --------------------------------------------------------------------------
# serialisation
# --------------------------------------------------------------------------

def meal_category_resource(c: MealCategory) -> dict:
    """`GET /hq/meals/categories` — attributes: color, label, enabled, position."""
    return resource("meal_category", c.id, {
        "color": c.color,
        "label": c.label,
        "enabled": c.enabled,
        "position": c.position,
    })


def _rel(type_: str, id_: Optional[int]) -> dict:
    """A relationship whose `data` the client accepts as null (e.g. meal_recipe)."""
    return {"data": {"id": str(id_), "type": type_} if id_ is not None else None}


def _rel_required(rels: dict, key: str, type_: str, id_: Optional[int]) -> dict:
    """
    Add a relationship the client declares NON-nullable, or omit it entirely.

    `meal_category` is non-nullable on both RecipeResponse and SittingResponse
    (child serializer is `Data$$serializer.INSTANCE`, not `ev.a.c(...)`), while
    the relationship *key itself* is optional. So a missing category must be an
    absent key -- emitting `{"data": null}` throws inside kotlinx and takes the
    WHOLE list down: one category-less recipe blanked both the Recipes screen
    and the Meals grid, because sittings side-load recipes into `included`.
    """
    if id_ is not None:
        rels[key] = {"data": {"id": str(id_), "type": type_}}
    return rels


def meal_recipe_resource(r: Recipe) -> dict:
    """`GET /hq/meals/recipes` — attributes: summary, description, draft."""
    return resource(
        "meal_recipe", r.id,
        # summary/description are NON-nullable on the client: the generated
        # RecipeResponse$Attributes child serializers are bare `s2Var`, not
        # `ev.a.c(s2Var)`. A null throws inside kotlinx and fails the WHOLE list
        # ("Recipes failed to load"), which also blanks the Meals grid because
        # sittings side-load recipes into `included`.
        #
        # Null is reachable on our own round-trip: the client posts
        # `description: ""` (its RecipeRequest field is a required non-null
        # String), our body parser coerces "" -> None, and we store NULL. So
        # coalesce on the way out rather than trusting the column.
        {"summary": r.summary or "", "description": r.description or "",
         "draft": r.draft},
        _rel_required({}, "meal_category", "meal_category", r.meal_category_id),
    )


def meal_sitting_resource(s: Sitting, instances: list[str]) -> dict:
    """
    `GET /hq/meals/sittings` — attributes: summary, description, note, rrule,
    draft, recurring, instances.

    Note there is no `date` attribute on the wire: the date(s) are carried by
    `instances`, which for a recurring sitting is the expansion of `rrule`
    clipped to the requested window.

    `summary` and `description` are coalesced for the same reason
    `meal_recipe_resource` coalesces them: they are non-nullable on the client,
    a null throws inside kotlinx, and it takes down the whole response rather
    than the one field. Both captured sittings carry a string description.

    `note` is left alone deliberately — the capture shows it as `null` on one
    sitting and `""` on another, so that one really is nullable and forcing it
    to a string would be inventing a wire format rather than matching it.
    """
    return resource(
        "meal_sitting", s.id,
        {
            "summary": s.summary or "",
            "description": s.description or "",
            "note": s.note,
            "rrule": s.rrule,
            "draft": s.draft,
            "recurring": s.recurring,
            "instances": instances,
        },
        _rel_required({
            "meal_recipe": _rel("meal_recipe", s.recipe_id),
            # Captured as always-empty; we have no sitting<->profile join table
            # and the issue doesn't ask for one, so it is a constant for now.
            "profiles": {"data": []},
        }, "meal_category", "meal_category", s.meal_category_id),
    )


def list_item_resource(i: ListItem) -> dict:
    """Shape copied from the `included` block of `GET /hq/frames/{frame}/lists`."""
    return resource("list_item", i.id, {
        "id": i.id,
        "label": i.label,
        "status": i.status,
        "section": i.section,
        "position": i.position,
        "created_at": iso(i.created_at),
        "draft": False,
    }, {"list": {"data": {"id": str(i.list_id), "type": "list"}}})


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _err(status: int, message: str) -> HTTPException:
    return HTTPException(status, detail={"errors": [message]})















# ---- adapters over services/meals.py ----------------------------------------
#
# The domain moved under #72. What remains is HTTP: the JSON:API envelope, body
# parsing, and translating the service's plain-Python errors into the shape the
# device parses. Route bodies are unchanged — the `/hq` tests are this
# extraction's safety net and stayed green *and unmodified*.

expand = svc.expand
recipe_ingredients = svc.recipe_ingredients
_midnight = svc.midnight
_date_of = svc.date_of
_rule = svc.recurrence_rule


def _as_date(value, field: str) -> dt.date:
    try:
        return svc.as_date(value, field)
    except svc.MealError as exc:
        raise _err(422, str(exc))


def _clean_rrule(raw):
    try:
        return svc.clean_rrule(raw)
    except svc.MealError as exc:
        raise _err(422, str(exc))


async def _owned_category(cid: int, frame: Frame, session: AsyncSession) -> MealCategory:
    try:
        return await svc.owned_category(cid, frame.household_id, session)
    except svc.MealNotFound as exc:
        raise _err(404, str(exc))


async def _owned_recipe(rid: int, frame: Frame, session: AsyncSession) -> Recipe:
    try:
        return await svc.owned_recipe(rid, frame.household_id, session)
    except svc.MealNotFound as exc:
        raise _err(404, str(exc))


async def _owned_sitting(sid: int, frame: Frame, session: AsyncSession) -> Sitting:
    try:
        return await svc.owned_sitting(sid, frame.household_id, session)
    except svc.MealNotFound as exc:
        raise _err(404, str(exc))


_INCLUDE_ALIASES = {
    "meal_category": "meal_category", "meal_categories": "meal_category",
    "category": "meal_category", "categories": "meal_category",
    "meal_recipe": "meal_recipe", "meal_recipes": "meal_recipe",
    "recipe": "meal_recipe", "recipes": "meal_recipe",
}


def _wanted(include: Optional[str]) -> set[str]:
    """
    Parse `?include=`.

    Omitting it yields both related types, because every captured sittings
    response carries an `included` block.
    """
    if include is None:
        return {"meal_category", "meal_recipe"}
    return {_INCLUDE_ALIASES[t.strip()] for t in include.split(",")
            if t.strip() in _INCLUDE_ALIASES}








async def _body(request: Request) -> dict:
    try:
        data = await parse_body(request)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


async def _included_for(sittings: Iterable[Sitting], wanted: set[str],
                        session: AsyncSession) -> list[dict]:
    cat_ids = sorted({s.meal_category_id for s in sittings if s.meal_category_id})
    rec_ids = sorted({s.recipe_id for s in sittings if s.recipe_id})
    out: list[dict] = []
    if "meal_category" in wanted and cat_ids:
        rows = (await session.execute(
            select(MealCategory).where(MealCategory.id.in_(cat_ids))
        )).scalars().all()
        out += [meal_category_resource(c) for c in rows]
    if "meal_recipe" in wanted and rec_ids:
        rows = (await session.execute(
            select(Recipe).where(Recipe.id.in_(rec_ids))
        )).scalars().all()
        out += [meal_recipe_resource(r) for r in rows]
    return out


def _window(rows: list[Sitting], date_min: Optional[str],
            date_max: Optional[str]) -> tuple[dt.date, dt.date]:
    """
    Resolve the requested window.

    The client always sends both bounds. When it doesn't, default to something
    that shows every stored sitting rather than silently hiding the past:
    lo = earliest stored date, hi = latest stored date + a year.
    """
    dates = [_date_of(s.date) for s in rows]
    today = dt.date.today()
    lo = _as_date(date_min, "date_min") if date_min else (min(dates) if dates else today)
    if date_max:
        hi = _as_date(date_max, "date_max")
    else:
        hi = max([*dates, lo]) + dt.timedelta(days=DEFAULT_WINDOW_DAYS)
    if hi < lo:
        raise _err(422, "date_max must not be earlier than date_min.")
    return lo, hi


# --------------------------------------------------------------------------
# meal categories
# --------------------------------------------------------------------------

@router.get("/meals/categories")
async def list_meal_categories(request: Request,
                               frame: Frame = Depends(current_frame),
                               session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(
        select(MealCategory)
        .where(MealCategory.household_id == frame.household_id)
        .order_by(MealCategory.position, MealCategory.id)
    )).scalars().all()
    return conditional(document([meal_category_resource(c) for c in rows]), request)


async def _enabled_count(frame: Frame, session: AsyncSession,
                         exclude: Optional[int] = None) -> int:
    q = (select(func.count()).select_from(MealCategory)
         .where(MealCategory.household_id == frame.household_id,
                MealCategory.enabled.is_(True)))
    if exclude is not None:
        q = q.where(MealCategory.id != exclude)
    return (await session.execute(q)).scalar_one()


@router.post("/meals/categories")
async def create_meal_category(request: Request,
                               frame: Frame = Depends(current_frame),
                               session: AsyncSession = Depends(get_session)):
    body = await _body(request)
    label = (body.get("label") or "").strip()
    if not label:
        raise _err(422, "Label is required.")
    enabled = bool(body.get("enabled", True))
    if enabled and await _enabled_count(frame, session) >= MAX_ENABLED_CATEGORIES:
        raise _err(422, f"At most {MAX_ENABLED_CATEGORIES} meal categories "
                        "can be enabled at once.")
    nxt = (await session.execute(
        select(func.coalesce(func.max(MealCategory.position), -1) + 1)
        .where(MealCategory.household_id == frame.household_id)
    )).scalar_one()
    c = MealCategory(
        household_id=frame.household_id,
        label=label,
        color=body.get("color") or "#E5A263",
        enabled=enabled,
        position=body.get("position", nxt),
    )
    session.add(c)
    await session.commit()
    await session.refresh(c)
    return document(meal_category_resource(c))


@router.patch("/meals/categories/{cid}")
@router.put("/meals/categories/{cid}")
async def update_meal_category(cid: int, request: Request,
                               frame: Frame = Depends(current_frame),
                               session: AsyncSession = Depends(get_session)):
    """Fields per the client's `EditMealCategoryRequest`: label, color, enabled."""
    c = await _owned_category(cid, frame, session)
    body = await _body(request)
    if "label" in body:
        label = (body.get("label") or "").strip()
        if not label:
            raise _err(422, "Label is required.")
        c.label = label
    if body.get("enabled") and not c.enabled:
        if await _enabled_count(frame, session, exclude=cid) >= MAX_ENABLED_CATEGORIES:
            raise _err(422, f"At most {MAX_ENABLED_CATEGORIES} meal categories "
                            "can be enabled at once.")
    for field in ("color", "enabled", "position"):
        if field in body:
            setattr(c, field, body[field])
    await session.commit()
    return document(meal_category_resource(c))


@router.delete("/meals/categories/{cid}")
async def delete_meal_category(cid: int, request: Request,
                               frame: Frame = Depends(current_frame),
                               session: AsyncSession = Depends(get_session)):
    """
    Deleting needs somewhere for the recipes/sittings to go.

    Same rule as `DELETE /hq/categories`: sittings carry a meal category
    (`SittingRequest.meal_category_id` is non-optional), so a bare delete would
    orphan them. Pass `reassign_to_meal_category_id` to move them.
    """
    c = await _owned_category(cid, frame, session)
    body = await _body(request)
    reassign_to = body.get("reassign_to_meal_category_id")

    recipes = (await session.execute(
        select(Recipe).where(Recipe.household_id == frame.household_id,
                             Recipe.meal_category_id == cid)
    )).scalars().all()
    sittings = (await session.execute(
        select(Sitting).where(Sitting.household_id == frame.household_id,
                              Sitting.meal_category_id == cid)
    )).scalars().all()

    if recipes or sittings:
        if reassign_to is None:
            raise _err(422, "Meal category is in use; supply "
                            "reassign_to_meal_category_id.")
        target = await _owned_category(int(reassign_to), frame, session)
        if target.id == c.id:
            raise _err(422, "reassign_to_meal_category_id must be a different "
                            "meal category.")
        for row in (*recipes, *sittings):
            row.meal_category_id = target.id

    await session.delete(c)
    await session.commit()
    return document(None)


# --------------------------------------------------------------------------
# recipes (the Recipe Box) — no dates here
# --------------------------------------------------------------------------

@router.get("/meals/recipes")
async def list_recipes(request: Request, frame: Frame = Depends(current_frame),
                       session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(
        select(Recipe)
        .where(Recipe.household_id == frame.household_id)
        .order_by(Recipe.id)
    )).scalars().all()
    return conditional(document([meal_recipe_resource(r) for r in rows]), request)


@router.post("/meals/recipes")
async def create_recipe(request: Request, frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    """Fields per the client's `RecipeRequest`: summary, description, meal_category_id."""
    body = await _body(request)
    summary = (body.get("summary") or "").strip()
    if not summary:
        raise _err(422, "Summary is required.")
    cat_id = body.get("meal_category_id")
    if cat_id is not None:
        cat_id = (await _owned_category(int(cat_id), frame, session)).id
    r = Recipe(
        household_id=frame.household_id,
        summary=summary,
        description=body.get("description"),
        ingredients=body.get("ingredients"),
        meal_category_id=cat_id,
        draft=bool(body.get("draft", False)),
    )
    session.add(r)
    await session.commit()
    await session.refresh(r)
    return document(meal_recipe_resource(r))


@router.get("/meals/recipes/{rid}")
async def show_recipe(rid: int, frame: Frame = Depends(current_frame),
                      session: AsyncSession = Depends(get_session)):
    return document(meal_recipe_resource(await _owned_recipe(rid, frame, session)))


@router.patch("/meals/recipes/{rid}")
@router.put("/meals/recipes/{rid}")
async def update_recipe(rid: int, request: Request,
                        frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    """
    Edit a recipe **without** touching meals already planned from it.

    Upstream asks "this recipe" vs "this recipe and planned meals" when you save
    an edit, so the cascade is a deliberate user choice, never a side effect.
    We express that as a request flag:

        {"summary": "...", "update_planned_sittings": true}

    Default is `false` — a sitting is a snapshot of the recipe at the moment it
    was planned, and silently rewriting a week of dinners is not recoverable.
    When true, the fields present in *this* PATCH (summary / description /
    meal_category_id) are copied onto every sitting that references the recipe,
    and their ids come back in `meta.updated_sitting_ids`.

    The flag name is ours: no capture of the request body exists.
    """
    r = await _owned_recipe(rid, frame, session)
    body = await _body(request)

    if "summary" in body:
        summary = (body.get("summary") or "").strip()
        if not summary:
            raise _err(422, "Summary is required.")
        r.summary = summary
    if "meal_category_id" in body:
        cat_id = body["meal_category_id"]
        r.meal_category_id = (
            None if cat_id is None
            else (await _owned_category(int(cat_id), frame, session)).id
        )
    for field in ("description", "ingredients", "draft"):
        if field in body:
            setattr(r, field, body[field])

    updated: list[int] = []
    if bool(body.get("update_planned_sittings", False)):
        sittings = (await session.execute(
            select(Sitting).where(Sitting.household_id == frame.household_id,
                                  Sitting.recipe_id == r.id)
        )).scalars().all()
        for s in sittings:
            if "summary" in body:
                s.summary = r.summary
            if "description" in body:
                s.description = r.description
            if "meal_category_id" in body:
                s.meal_category_id = r.meal_category_id
            updated.append(s.id)

    await session.commit()
    return document(meal_recipe_resource(r),
                    meta={"updated_sitting_ids": sorted(updated)})


@router.delete("/meals/recipes/{rid}")
async def delete_recipe(rid: int, frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    """
    Delete a recipe and the meals planned from it.

    Unlike editing, deleting does cascade: the client's `DeleteRecipeResponse`
    carries `meta.deleted_sitting_ids`, which only makes sense if the server
    removes the sittings and tells the client which ones vanished.
    """
    r = await _owned_recipe(rid, frame, session)
    sittings = (await session.execute(
        select(Sitting).where(Sitting.household_id == frame.household_id,
                              Sitting.recipe_id == r.id)
    )).scalars().all()
    deleted = sorted(s.id for s in sittings)
    for s in sittings:
        await session.delete(s)
    await session.delete(r)
    await session.commit()
    return document(None, meta={"deleted_sitting_ids": deleted})


# --------------------------------------------------------------------------
# recipe -> grocery list
# --------------------------------------------------------------------------

_BULLET = re.compile(r"^\s*(?:[-*•‣◦]|\d+[.)])\s*")
_INGREDIENTS_HEADING = re.compile(r"^\s*ingredients\s*:?\s*(.*)$", re.I)
_END_HEADING = re.compile(r"^\s*(instructions|directions|steps|method|notes)\s*:?\s*$",
                          re.I)






@router.post("/meals/recipes/{rid}/add_to_grocery_list")
async def add_to_grocery_list(rid: int, frame: Frame = Depends(current_frame),
                              session: AsyncSession = Depends(get_session)):
    """
    Append the recipe's ingredients to the household's default grocery list.

    Extraction is text-only and deliberately narrow -- see `recipe_ingredients`.
    A recipe we cannot read is answered with a 422 rather than an empty success
    (#27): returning `200 {"data": []}` made the button look broken, because
    from the device it is indistinguishable from "worked, added nothing".
    """
    recipe = await _owned_recipe(rid, frame, session)
    try:
        lst, created = await svc.add_recipe_to_grocery_list(
            session, frame.household_id, recipe)
    except svc.MealError as exc:
        raise _err(422, str(exc))

    return document([list_item_resource(i) for i in created],
                    meta={"list_id": str(lst.id), "added": len(created)})


# --------------------------------------------------------------------------
# sittings — a recipe on a date
# --------------------------------------------------------------------------

@router.get("/meals/sittings")
async def list_sittings(request: Request,
                        date_min: Optional[str] = None,
                        date_max: Optional[str] = None,
                        include: Optional[str] = None,
                        frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    """
    Sittings overlapping [date_min, date_max], with `rrule` expanded per sitting.

    A recurring sitting is returned whenever *any* occurrence lands in the
    window, with `instances` holding just the occurrences inside it.
    """
    rows = (await session.execute(
        select(Sitting)
        .where(Sitting.household_id == frame.household_id)
        .order_by(Sitting.date, Sitting.id)
    )).scalars().all()
    lo, hi = _window(rows, date_min, date_max)

    data, kept = [], []
    for s in rows:
        hits = expand(s, lo, hi)
        if hits:
            data.append(meal_sitting_resource(s, hits))
            kept.append(s)

    included = await _included_for(kept, _wanted(include), session)
    doc = document(data, included=included,
                   meta={"date_min": lo.isoformat(), "date_max": hi.isoformat()})
    return conditional(doc, request)


@router.post("/meals/sittings")
async def create_sitting(request: Request, frame: Frame = Depends(current_frame),
                         session: AsyncSession = Depends(get_session)):
    """
    Plan a meal. Fields per the client's `SittingRequest`: date,
    meal_category_id, meal_recipe_id, summary, description?, note?, rrule?.

    `summary`/`description` are copied from the recipe when the client does not
    send its own — that copy is exactly why editing the recipe later must not
    cascade by default.

    **"Omitted" has to mean empty, not absent** (#182). The client always sends
    `description`, as an empty string, so `body.get("description", fallback)`
    never reached its fallback: the key was present with a `None` value once
    `reqbody` had coerced `""`, and every meal planned from the device was
    stored with a null description. `summary` one line below always used `or`
    and was right; this is that line agreeing with it.
    """
    body = await _body(request)
    date = _as_date(body.get("date"), "date")

    cat_id = body.get("meal_category_id")
    if cat_id is None:
        raise _err(422, "meal_category_id is required.")
    cat_id = (await _owned_category(int(cat_id), frame, session)).id

    recipe = None
    if body.get("meal_recipe_id") is not None:
        recipe = await _owned_recipe(int(body["meal_recipe_id"]), frame, session)

    summary = (body.get("summary") or (recipe.summary if recipe else "")).strip()
    if not summary:
        # The `add-meals-without-recipes` flag means a bare summary is allowed,
        # but *something* has to name the meal.
        raise _err(422, "summary is required when no meal_recipe_id is given.")

    rrule = _clean_rrule(body.get("rrule"))
    s = Sitting(
        household_id=frame.household_id,
        recipe_id=recipe.id if recipe else None,
        meal_category_id=cat_id,
        summary=summary,
        description=(body.get("description")
                     or (recipe.description if recipe else None)),
        note=body.get("note"),
        date=_midnight(date),
        rrule=rrule,
        recurring=rrule is not None,
        draft=bool(body.get("draft", False)),
    )
    session.add(s)
    await session.commit()
    await session.refresh(s)
    # A LIST, like every other sittings route -- see `_sittings_document`.
    #
    # The client has no create-response type: its serialisers carry
    # `RecipeCreateResponse` for recipes but nothing equivalent for sittings,
    # only `SittingsListResponse` (data/included/meta) and the `SittingResponse`
    # that sits *inside* its data array. So the POST is parsed as the list
    # response, and a single object where an array is required throws in
    # kotlinx before any of it is read.
    #
    # The give-away is on the request: the client POSTs with `date_min` and
    # `date_max`, which mean nothing for a single created row and everything
    # for a refreshed window -- and `SittingsListResponse.Meta` is exactly
    # `date_min`/`date_max`/`deleted_sitting_ids`. It is asking us to save this
    # and hand back the window it is displaying.
    #
    # Returning one object cost three rounds of debugging, because the row
    # commits first: the display says "Couldn't plan meal, try again" while the
    # meal is already planned, so retrying duplicates it.
    return await _sittings_document(session, frame, request,
                                    {"deleted_sitting_ids": []})


@router.post("/meals/sittings/migrate")
async def migrate_sittings(frame: Frame = Depends(current_frame)):
    """
    Captured as `POST /hq/meals/sittings/migrate` -> 200, four times, with no
    request or response body recorded — so its purpose is **unknown**.

    Plausible readings (moving drafts into the real plan, rolling undated meals
    forward, a one-off schema migration on the account) all imply destructive
    writes, and guessing wrong would silently rewrite a user's meal plan. So
    this is an authenticated no-op that returns the 200 the client expects and
    nothing else. See the PR for details.
    """
    return document([], meta={"migrated_sitting_ids": []})


@router.get("/meals/sittings/{sid}/instances")
async def sitting_instances(sid: int, request: Request,
                            date_min: Optional[str] = None,
                            date_max: Optional[str] = None,
                            include: Optional[str] = None,
                            frame: Frame = Depends(current_frame),
                            session: AsyncSession = Depends(get_session)):
    """One sitting, same shape as the list endpoint (`data` is still an array)."""
    s = await _owned_sitting(sid, frame, session)
    lo, hi = _window([s], date_min, date_max)
    hits = expand(s, lo, hi)
    included = await _included_for([s], _wanted(include), session)
    doc = document([meal_sitting_resource(s, hits)], included=included,
                   meta={"date_min": lo.isoformat(), "date_max": hi.isoformat()})
    return conditional(doc, request)


async def _apply_sitting_fields(s: Sitting, body: dict, frame: Frame,
                                session: AsyncSession) -> None:
    """Apply the client's `SittingPatchRequest` fields to `s`; caller commits."""
    try:
        await svc.apply_sitting_fields(session, frame.household_id, s, body)
    except svc.MealNotFound as exc:
        raise _err(404, str(exc))
    except svc.MealError as exc:
        raise _err(422, str(exc))


@router.patch("/meals/sittings/{sid}")
@router.put("/meals/sittings/{sid}")
async def update_sitting(sid: int, request: Request,
                         frame: Frame = Depends(current_frame),
                         session: AsyncSession = Depends(get_session)):
    """Fields per the client's `SittingPatchRequest`."""
    s = await _owned_sitting(sid, frame, session)
    body = await _body(request)
    await _apply_sitting_fields(s, body, frame, session)
    await session.commit()
    day = _date_of(s.date)
    included = await _included_for([s], _wanted(request.query_params.get("include")),
                                   session)
    return document(meal_sitting_resource(s, expand(s, day, day)),
                    included=included)


# --------------------------------------------------------------------------
# per-instance edit / delete  (the paths the client actually calls)
# --------------------------------------------------------------------------

def _apply_to(request: Request, body: dict) -> str:
    """
    `apply_to` on the instance routes. Same vocabulary as calendar events, and
    the default follows the shape of the call: these paths always name a date,
    so an absent `apply_to` means that occurrence only.
    """
    raw = body.get("apply_to") or request.query_params.get("apply_to")
    if raw is None:
        return "single"
    value = str(raw).strip().lower()
    if value in ("single", "this", "this_event", "instance", "only_this"):
        return "single"
    if value in ("all", "all_events", "series", "following_and_prior"):
        return "all"
    if value in ("following", "this_and_following", "future"):
        raise _err(422, "`apply_to=following` is not implemented; use "
                        "`single` or `all`.")
    raise _err(422, f"Unknown apply_to: {raw!r}.")


def _sentinel(raw: Optional[str]) -> Optional[str]:
    """
    Drop java.time.LocalDate.MAX and friends.

    The client sends `date_min=+1000000000-01-01&date_max=+1000000000-01-01` on
    these routes, meaning "no window" -- passing that to a date parser is a
    crash, so treat anything with a leading sign or an absurd year as absent.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text[0] in "+-" or len(text.split("-")[0]) > 4:
        return None
    return text


async def _sittings_document(session: AsyncSession, frame: Frame,
                             request: Request, extra_meta: dict) -> dict:
    """
    The `SittingsListResponse` these routes return: the window's sittings plus
    `meta`. `data` is a LIST and is required by the client, so it is never null
    even when the window is the client's no-window sentinel.
    """
    lo_raw = _sentinel(request.query_params.get("date_min"))
    hi_raw = _sentinel(request.query_params.get("date_max"))
    rows = (await session.execute(
        select(Sitting)
        .where(Sitting.household_id == frame.household_id)
        .order_by(Sitting.date, Sitting.id)
    )).scalars().all()

    data, kept, meta = [], [], dict(extra_meta)
    if lo_raw or hi_raw:
        lo, hi = _window(rows, lo_raw, hi_raw)
        for row in rows:
            hits = expand(row, lo, hi)
            if hits:
                data.append(meal_sitting_resource(row, hits))
                kept.append(row)
        meta.setdefault("date_min", lo.isoformat())
        meta.setdefault("date_max", hi.isoformat())

    included = await _included_for(kept, _wanted(request.query_params.get("include")),
                                   session)
    return document(data, included=included, meta=meta)


@router.delete("/meals/sittings/{sid}/instances/{date}")
async def delete_sitting_instance(sid: int, date: str, request: Request,
                                  frame: Frame = Depends(current_frame),
                                  session: AsyncSession = Depends(get_session)):
    """
    Remove one occurrence -- `DELETE /hq/meals/sittings/{id}/instances/{date}`.

    This is the ONLY delete the client issues; the flat `/meals/sittings/{id}`
    route is never called by the device. While this 501'd, removing a meal from
    a day silently did nothing.

    `single` on a recurring sitting is an appended EXDATE (dateutil honours it
    once the whole set is parsed together); on a one-off it drops the row.
    `all` always drops the row.
    """
    s = await _owned_sitting(sid, frame, session)
    day = _as_date(date, "date")
    body = await _body(request)
    scope = _apply_to(request, body)

    try:
        deleted = await svc.delete_instance(session, s, day, scope)
    except svc.MealError as exc:
        raise _err(422, str(exc))
    await session.commit()
    return await _sittings_document(session, frame, request,
                                    {"deleted_sitting_ids": deleted})


@router.patch("/meals/sittings/{sid}/instances/{date}")
@router.put("/meals/sittings/{sid}/instances/{date}")
async def update_sitting_instance(sid: int, date: str, request: Request,
                                  frame: Frame = Depends(current_frame),
                                  session: AsyncSession = Depends(get_session)):
    """
    Edit one occurrence -- the client's `editSitting`, and the only edit path it
    uses.

    Editing a single occurrence of a series needs an override, and there is no
    override table. Rather than add one, we express it in the recurrence itself:
    EXDATE the original occurrence on the master and store the edit as a new
    one-off sitting on that date. That is the same set of dates a real override
    would produce, with no schema change.
    """
    s = await _owned_sitting(sid, frame, session)
    day = _as_date(date, "date")
    body = await _body(request)
    scope = _apply_to(request, body)

    try:
        await svc.edit_instance(session, frame.household_id, s, day, scope, body)
    except svc.MealNotFound as exc:
        raise _err(404, str(exc))
    except svc.MealError as exc:
        raise _err(422, str(exc))
    await session.commit()
    return await _sittings_document(session, frame, request,
                                    {"deleted_sitting_ids": []})


@router.delete("/meals/sittings/{sid}")
async def delete_sitting(sid: int, frame: Frame = Depends(current_frame),
                         session: AsyncSession = Depends(get_session)):
    """Deletes the whole sitting, series included — there is no per-instance
    exception store, and the issue doesn't ask for one."""
    s = await _owned_sitting(sid, frame, session)
    await session.delete(s)
    await session.commit()
    return document(None, meta={"deleted_sitting_ids": [sid]})
