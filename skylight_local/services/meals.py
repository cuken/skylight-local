"""
Meals: the domain, shared by the frame and the browser.

Third of #72's three. `webapi/meals.py` imported `expand` and
`recipe_ingredients` across a package boundary, and — more to the point — it
carried its *own* `add_to_grocery_list`, which behaved differently from the
device's. Two implementations of "put this recipe on the shopping list" is
precisely the drift the service-layer rule exists to stop, and it is also where
#27's fix has to land.

Everything here takes a session and a `household_id`. Errors are plain Python,
as in `services/profiles.py`.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Optional

from dateutil.rrule import rrulestr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import (ListItem, ListModel, MealCategory, Recipe, Sitting)

#: Upstream caps the enabled meal categories the device will render.
MAX_ENABLED_CATEGORIES = 4

#: Hard stop on expansion, as for calendar events.
MAX_INSTANCES = 750

_BULLET = re.compile(r"^\s*(?:[-*•‣◦]|\d+[.)])\s*")
_INGREDIENTS_HEADING = re.compile(r"^\s*ingredients\s*:?\s*(.*)$", re.I)
_END_HEADING = re.compile(r"^\s*(instructions|directions|steps|method|notes)\s*:?\s*$",
                          re.I)

#: A candidate heading: a short label at the start of a line, then a colon.
#: Anything longer than a few words is prose that happens to contain a colon.
_HEADING = re.compile(r"^\s*([A-Za-z][A-Za-z'&/ -]{0,28}):[ \t]*(.*)$")

#: Headings whose block is a list of things to buy, and one of steps to follow.
_INGREDIENT_LABELS = {"ingredients"}
_STEP_LABELS = {"instructions", "directions", "steps", "method"}


class MealError(ValueError):
    """Something the caller sent is unusable, or the recipe cannot be read."""


class MealNotFound(LookupError):
    """No such meal category, recipe or sitting in this household."""


class NoGroceryList(MealError):
    """The household has nowhere to put the ingredients."""


class NoIngredients(MealError):
    """Nothing could be parsed out of the recipe — #27's loud failure."""


def as_date(value, field: str) -> dt.date:
    """Accept `YYYY-MM-DD` or a full ISO timestamp; the client sends the former."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value or "").strip()
    if not text:
        raise MealError(f"{field} is required.")
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        raise MealError(f"{field} must be an ISO date (YYYY-MM-DD).")


def midnight(d: dt.date) -> dt.datetime:
    return dt.datetime.combine(d, dt.time.min, tzinfo=dt.timezone.utc)


def date_of(value: dt.datetime | dt.date) -> dt.date:
    return value.date() if isinstance(value, dt.datetime) else value


def recurrence_rule(text: str, start: dt.date):
    """
    Parse an RFC 5545 rule anchored at `start`.

    `ignoretz` matters: a real-world rule usually spells UNTIL in UTC
    (`UNTIL=20260831T000000Z`), and dateutil refuses to mix an aware UNTIL with
    a naive DTSTART. Sittings are whole-day, so we drop the zone on both sides
    and compare dates.
    """
    return rrulestr(text, dtstart=dt.datetime.combine(start, dt.time.min),
                    ignoretz=True)


def clean_rrule(raw) -> Optional[str]:
    """Validate an RFC 5545 rule with dateutil rather than hand-rolling."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        recurrence_rule(text, dt.date(2020, 1, 1))
    except Exception:
        raise MealError("rrule is not a valid RFC 5545 recurrence rule.")
    return text


def expand(s: Sitting, lo: dt.date, hi: dt.date) -> list[str]:
    """
    The dates this sitting falls on inside [lo, hi], as `YYYY-MM-DD` strings.

    Non-recurring sittings have at most one instance. Recurring ones are
    expanded with `dateutil.rrule`; `date` is the DTSTART.
    """
    start = date_of(s.date)
    if not s.rrule:
        return [start.isoformat()] if lo <= start <= hi else []
    rule = recurrence_rule(s.rrule, start)
    hits = rule.between(dt.datetime.combine(lo, dt.time.min),
                        dt.datetime.combine(hi, dt.time.max), inc=True)
    return [d.date().isoformat() for d in hits[:MAX_INSTANCES]]


def recipe_ingredients(r: Recipe) -> list[str]:
    """
    The lines to push onto the grocery list.

    Prefer the dedicated `ingredients` column. The captured recipes don't have
    one — upstream stores a single `description` shaped
    ``"Ingredients:\\n- Cereal\\n- Milk\\n\\nInstructions:\\n1. ..."`` — so fall
    back to the `Ingredients:` block of the description, stopping at the next
    heading. Bullets and numbering are stripped.

    **This only understands recipes that carry that heading**, which every
    curated Skylight recipe does and a hand-typed one usually does not (#27).
    Returning nothing is therefore a normal outcome, and the caller must treat
    it as a failure rather than an empty success.

    The tempting fallback — "no heading, so every line is an ingredient" — is
    wrong: it would put `Cut it up` and `Eat it and enjoy` on the shopping
    list. Nor can the client help, since `RecipeRequest` carries only
    `summary`, `description` and `mealCategoryId`, and
    `addRecipeIngredientsToGroceryList` sends no body at all. Separating
    ingredients from method in free prose is the job upstream gives a model,
    and it is what #14 is for. Until then this stays narrow and honest rather
    than guessing.
    """
    raw = r.ingredients if (r.ingredients or "").strip() else from_description(
        r.description or "")
    out: list[str] = []
    for line in (raw or "").splitlines():
        label = _BULLET.sub("", line).strip()
        if label and not _END_HEADING.match(line) and not _INGREDIENTS_HEADING.match(line):
            out.append(label)
    return out


def section_kind(label: str) -> str:
    low = label.strip().lower()
    if low in _INGREDIENT_LABELS:
        return "ingredients"
    if low in _STEP_LABELS:
        return "steps"
    return "other"


def recipe_sections(r: Recipe) -> list[dict]:
    """
    The recipe body split into headed blocks, for reading rather than shopping.

    `recipe_ingredients` answers one narrow question — what goes on the grocery
    list — and stops at the first heading after `Ingredients:`. Someone cooking
    needs the rest of it, and until now the method was only visible in the edit
    form's textarea (#77).

    **Nothing is dropped.** Text before the first heading, and any heading not
    recognised, comes back as an `other` block in its original position, so a
    free-form recipe that no parser can section still renders in full. That is
    the opposite of the choice `recipe_ingredients` makes, and deliberately so:
    guessing wrong there puts `Eat it and enjoy` on the shopping list, whereas
    the cost of guessing wrong here is a paragraph that renders as prose
    instead of a list (#27).

    An unknown label is a heading only when the line ends at the colon, so
    ``Notes:`` opens a block and ``Tip: don't burn it`` stays a line of text.
    Bullets and numbering are stripped from ingredients and steps because the
    view supplies its own; `other` text is left exactly as written, blank lines
    and all, since its shape is the only structure it has.
    """
    blocks: list[dict] = []
    current: dict = {"heading": None, "kind": "other", "items": []}

    def close(block: dict) -> None:
        items = block["items"]
        while items and not items[0].strip():
            items.pop(0)
        while items and not items[-1].strip():
            items.pop()
        if items:
            blocks.append(block)

    for line in (r.description or "").splitlines():
        heading = _HEADING.match(line)
        if heading:
            label, rest = heading.group(1).strip(), heading.group(2).strip()
            kind = section_kind(label)
            if kind != "other" or not rest:
                close(current)
                current = {"heading": label, "kind": kind,
                           "items": [rest] if rest else []}
                continue
        if current["kind"] == "other":
            current["items"].append(line.rstrip())
        else:
            text = _BULLET.sub("", line).strip()
            if text:
                current["items"].append(text)
    close(current)

    # The dedicated column wins over the description for ingredients, exactly as
    # it does in `recipe_ingredients` — otherwise a recipe that fills it in gets
    # a grocery list the reading view cannot account for.
    if not any(b["kind"] == "ingredients" for b in blocks):
        listed = recipe_ingredients(r)
        if listed:
            blocks.insert(0, {"heading": "Ingredients", "kind": "ingredients",
                              "items": listed})
    return blocks


def from_description(description: str) -> str:
    lines = description.splitlines()
    collecting, block = False, []
    for line in lines:
        if not collecting:
            m = _INGREDIENTS_HEADING.match(line)
            if m:
                collecting = True
                if m.group(1).strip():
                    block.append(m.group(1))
            continue
        if _END_HEADING.match(line):
            break
        block.append(line)
    return "\n".join(block)


async def owned_category(cid: int, household_id: int, session: AsyncSession) -> MealCategory:
    c = await session.get(MealCategory, cid)
    if c is None or c.household_id != household_id:
        raise MealNotFound("Meal category not found.")
    return c


async def owned_recipe(rid: int, household_id: int, session: AsyncSession) -> Recipe:
    r = await session.get(Recipe, rid)
    if r is None or r.household_id != household_id:
        raise MealNotFound("Recipe not found.")
    return r


async def owned_sitting(sid: int, household_id: int, session: AsyncSession) -> Sitting:
    s = await session.get(Sitting, sid)
    if s is None or s.household_id != household_id:
        raise MealNotFound("Sitting not found.")
    return s


# ---- sittings ---------------------------------------------------------------

#: What a sitting write applies to: this occurrence, or the whole series.
APPLY_TO = ("single", "all")


def exdate_line(day: dt.date) -> str:
    """An RFC 5545 exclusion for a whole-day sitting."""
    return "EXDATE:" + day.strftime("%Y%m%dT000000")


def add_exdate(s: Sitting, day: dt.date) -> None:
    """Exclude one date from a series, without disturbing the rule itself."""
    line = exdate_line(day)
    lines = [l for l in (s.rrule or "").splitlines() if l.strip()]
    if line not in lines:
        lines.append(line)
    s.rrule = "\n".join(lines)


async def apply_sitting_fields(session: AsyncSession, household_id: int,
                               s: Sitting, body: dict) -> None:
    """
    Apply a `SittingPatchRequest` to `s`. Caller commits.

    Shared by the flat update, the per-instance edit and both surfaces, so a
    single-occurrence edit and a whole-series edit cannot drift apart.
    """
    if "date" in body:
        s.date = midnight(as_date(body.get("date"), "date"))
    if "meal_category_id" in body:
        cid = body["meal_category_id"]
        s.meal_category_id = (
            None if cid in (None, "")
            else (await owned_category(int(cid), household_id, session)).id)
    if "meal_recipe_id" in body:
        rid = body["meal_recipe_id"]
        s.recipe_id = (
            None if rid in (None, "")
            else (await owned_recipe(int(rid), household_id, session)).id)
    if "summary" in body:
        summary = (body.get("summary") or "").strip()
        if not summary:
            raise MealError("summary must not be blank.")
        s.summary = summary
    for field in ("description", "note", "draft"):
        if field in body:
            setattr(s, field, body[field])
    if "rrule" in body:
        s.rrule = clean_rrule(body["rrule"])
        s.recurring = s.rrule is not None


async def edit_instance(session: AsyncSession, household_id: int, s: Sitting,
                        day: dt.date, scope: str, body: dict) -> Sitting:
    """
    Edit one occurrence, or the whole series. Returns the row that was edited.

    Editing a single occurrence of a series needs an override, and there is no
    override table. Rather than add one, we express it in the recurrence itself:
    EXDATE the original occurrence on the master and store the edit as a new
    one-off sitting on that date. That is the same set of dates a real override
    would produce, with no schema change.
    """
    if scope not in APPLY_TO:
        raise MealError(f"apply_to must be one of: {', '.join(APPLY_TO)}.")

    target = s
    if scope == "single" and s.rrule:
        add_exdate(s, day)
        target = Sitting(
            household_id=s.household_id, recipe_id=s.recipe_id,
            meal_category_id=s.meal_category_id, summary=s.summary,
            description=s.description, note=s.note, date=midnight(day),
            rrule=None, recurring=False, draft=s.draft,
        )
        session.add(target)

    await apply_sitting_fields(session, household_id, target, body)
    if scope == "all" and "date" not in body and target is s and s.rrule is None:
        target.date = midnight(day)
    return target


async def delete_instance(session: AsyncSession, s: Sitting, day: dt.date,
                          scope: str) -> list[int]:
    """
    Remove one occurrence, or the whole sitting. Returns the ids actually gone.

    `single` on a recurring sitting is an appended EXDATE (dateutil honours it
    once the whole set is parsed together); on a one-off it drops the row.
    `all` always drops the row.
    """
    if scope not in APPLY_TO:
        raise MealError(f"apply_to must be one of: {', '.join(APPLY_TO)}.")

    if scope == "single" and s.rrule:
        add_exdate(s, day)
        return []
    sid = s.id
    await session.delete(s)
    return [sid]


async def add_recipe_to_grocery_list(session: AsyncSession, household_id: int,
                                     recipe: Recipe) -> tuple[ListModel, list[ListItem]]:
    """
    Append a recipe's ingredients to the household's grocery list.

    **One implementation, deliberately.** This existed twice — once per surface
    — and the two had drifted: the device's refused outright when no list was
    marked as the default, while the browser's quietly fell back to the first
    shopping list. Unified on the friendlier reading, because "you have a
    shopping list but did not tick a box" is not a reason to refuse, and a
    household with no list at all still fails loudly.

    Extraction is text-only and narrow — see `recipe_ingredients`. A recipe we
    cannot read raises rather than returning an empty success (#27): from the
    device, `200 {"data": []}` is indistinguishable from "worked, added
    nothing", which is exactly why the button looked broken.
    """
    labels = recipe_ingredients(recipe)
    if not labels:
        raise NoIngredients(
            "Couldn't find an ingredient list in this recipe. Add an "
            "\"Ingredients:\" section to the recipe description, one "
            "ingredient per line, then try again.")

    grocery = (await session.execute(
        select(ListModel)
        .where(ListModel.household_id == household_id,
               ListModel.default_grocery_list.is_(True))
        .order_by(ListModel.id)
    )).scalars().first()
    if grocery is None:
        grocery = (await session.execute(
            select(ListModel)
            .where(ListModel.household_id == household_id,
                   ListModel.kind == "shopping")
            .order_by(ListModel.position, ListModel.id)
        )).scalars().first()
    if grocery is None:
        raise NoGroceryList(
            "This household has no grocery list; create one and mark it as the "
            "default grocery list first.")

    position = (await session.execute(
        select(func.coalesce(func.max(ListItem.position), 0))
        .where(ListItem.list_id == grocery.id)
    )).scalar_one()

    created: list[ListItem] = []
    for label in labels:
        position += 1
        item = ListItem(list_id=grocery.id, label=label[:512], status="pending",
                        position=position)
        session.add(item)
        created.append(item)
    await session.commit()
    for item in created:
        await session.refresh(item)
    return grocery, created
