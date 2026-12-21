"""
Lists: the domain, shared by the frame and the browser.

The last of #51's three domains, and the one where the drift had already done
damage. `/hq` and `/api/v1` each carried their own copy, and they disagreed
about the single rule that is easiest to get wrong:

* `/hq` keeps `position` **1-based and contiguous within a section**, and
  renumbers every section a mutation touches.
* the browser's copy computed `max(position) + 1` across the *whole list*,
  ignored sections entirely, and never renumbered.

Same table, two orderings. An item added in the web app took a position the
panel had already issued inside a section, and the next `/hq` mutation
renumbered the collision away — so the browser's ordering quietly changed
underneath it. Neither surface was wrong on its own terms, which is exactly why
nobody caught it.

`/hq` scopes lists by **frame name** (`/hq/frames/{name}/lists`) because that is
what the device asks for; the web API is household-scoped because a browser has
no frame. That asymmetry is why the two surfaces stay separate — but it is the
*only* difference that survives here: everything below takes a `household_id`,
and the `/hq` adapter passes `frame.household_id`.

Errors are plain Python, as in `services/meals.py` and `services/profiles.py`;
each adapter maps them to its own wire format. Mutations commit, so a caller
gets a row it can serialise straight away.
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import delete as sql_delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import ListItem, ListModel

#: The only `kind` values ever seen on a `list` resource are `shopping` (x6, the
#: default grocery list) and `to_do` (x3) — `grocery` and `other` are UI wording,
#: not wire values. We store and emit only the two real ones so the client
#: renders what it expects; the UI words are accepted as input aliases.
KINDS = {"shopping", "to_do"}
KIND_ALIASES = {"grocery": "shopping", "other": "to_do"}

#: Matches the column, and stops a pathological label from reaching SQLite.
MAX_LABEL = 512


class ListError(ValueError):
    """Something the caller sent is unusable."""


class ListNotFound(LookupError):
    """No such list or list item in this household."""


def kind_from(value: Any) -> str:
    """Normalise a `kind`, accepting the UI's wording as an alias."""
    kind = KIND_ALIASES.get(value) if isinstance(value, str) else None
    kind = kind or value
    if kind not in KINDS:
        accepted = ", ".join(sorted(KINDS | set(KIND_ALIASES)))
        raise ListError(f"Unknown list kind {value!r}; expected one of {accepted}.")
    return kind


def label_from(value: Any, field: str = "Label") -> str:
    text = str(value or "").strip()
    if not text:
        raise ListError(f"{field} is required.")
    return text[:MAX_LABEL]


def section_name(value: Any) -> Optional[str]:
    """Normalise a section name; blank and missing both mean 'no section'."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def order_key(item: ListItem) -> tuple:
    """Unsectioned items first, then sections alphabetically, then position."""
    return (1 if item.section is not None else 0, item.section or "",
            item.position, item.id)


def sections_meta(items: list[ListItem]) -> list[str]:
    """
    `meta.sections` — the sections the items are in, alphabetically.

    Deriving this from the items is what the captures support: in all three
    captured `lists` responses `meta.sections` is exactly the set of sections
    used by the items in the same response, and always alphabetical. (The set
    grows across captures — `Pantry` appears once an item is added to it —
    which is consistent with derivation, not with a separate store.)

    The one thing we therefore can't do is keep an *empty* section alive; that
    would need a sections table, which the captures give us no reason to add.
    """
    return sorted({i.section for i in items if i.section is not None})


# ---- ownership --------------------------------------------------------------

async def owned_list(session: AsyncSession, household_id: int,
                     list_id: int) -> ListModel:
    row = await session.get(ListModel, list_id)
    if row is None or row.household_id != household_id:
        raise ListNotFound(f"No such list: {list_id}.")
    return row


async def owned_item(session: AsyncSession, household_id: int,
                     item_id: int) -> ListItem:
    item = await session.get(ListItem, item_id)
    if item is None:
        raise ListNotFound(f"No such list item: {item_id}.")
    await owned_list(session, household_id, item.list_id)  # ownership via parent
    return item


# ---- reads ------------------------------------------------------------------

async def lists_for(session: AsyncSession, household_id: int) -> list[ListModel]:
    return list((await session.execute(
        select(ListModel)
        .where(ListModel.household_id == household_id)
        .order_by(ListModel.position, ListModel.id)
    )).scalars().all())


async def items_for(session: AsyncSession, list_ids: list[int]) -> list[ListItem]:
    if not list_ids:
        return []
    rows = (await session.execute(
        select(ListItem).where(ListItem.list_id.in_(list_ids))
    )).scalars().all()
    return sorted(rows, key=lambda i: (i.list_id, *order_key(i)))


async def items_by_list(session: AsyncSession,
                        lists: list[ListModel]) -> dict[int, list[ListItem]]:
    """Every list's items, in render order, keyed by list id."""
    grouped: dict[int, list[ListItem]] = {l.id: [] for l in lists}
    for item in await items_for(session, [l.id for l in lists]):
        grouped[item.list_id].append(item)
    return grouped


async def section_items(session: AsyncSession, list_id: int,
                        section: Optional[str]) -> list[ListItem]:
    where = (ListItem.section.is_(None) if section is None
             else ListItem.section == section)
    rows = (await session.execute(
        select(ListItem).where(ListItem.list_id == list_id, where)
    )).scalars().all()
    return sorted(rows, key=lambda i: (i.position, i.id))


# ---- positions --------------------------------------------------------------

async def renumber(session: AsyncSession, list_id: int,
                   *sections: Optional[str]) -> None:
    """Rewrite `position` as a contiguous 1..n run inside each named section."""
    seen: list[Optional[str]] = []
    for section in sections:
        if section not in seen:
            seen.append(section)
    for section in seen:
        for pos, item in enumerate(await section_items(session, list_id, section), 1):
            if item.position != pos:
                item.position = pos


async def next_position(session: AsyncSession, list_id: int,
                        section: Optional[str]) -> int:
    where = (ListItem.section.is_(None) if section is None
             else ListItem.section == section)
    return (await session.execute(
        select(func.coalesce(func.max(ListItem.position), 0) + 1)
        .where(ListItem.list_id == list_id, where)
    )).scalar_one()


async def next_list_position(session: AsyncSession, household_id: int) -> int:
    return (await session.execute(
        select(func.coalesce(func.max(ListModel.position), -1) + 1)
        .where(ListModel.household_id == household_id)
    )).scalar_one()


# ---- lists ------------------------------------------------------------------

async def _clear_other_defaults(session: AsyncSession, household_id: int,
                                keep_id: Optional[int]) -> None:
    """
    At most one default grocery list per household.

    Nothing enforced this before, and `add_recipe_to_grocery_list` resolves the
    target with `ORDER BY id` `.first()` — so a second default did not fail, it
    just made "the grocery list" mean whichever row happened to be older. The
    invariant belongs here rather than in a UI that remembers to untick.
    """
    for row in (await session.execute(
        select(ListModel).where(ListModel.household_id == household_id,
                                ListModel.default_grocery_list.is_(True))
    )).scalars().all():
        if row.id != keep_id:
            row.default_grocery_list = False


async def create_list(session: AsyncSession, household_id: int,
                      body: dict) -> ListModel:
    label = label_from(body.get("label"))
    kind = kind_from(body.get("kind") or "to_do")
    position = body.get("position")
    row = ListModel(
        household_id=household_id,
        label=label,
        color=body.get("color") or "#6E9BE0",
        kind=kind,
        hide_on_device=bool(body.get("hide_on_device", False)),
        draft=bool(body.get("draft", False)),
        default_grocery_list=bool(body.get("default_grocery_list", False)),
        position=(position if position is not None
                  else await next_list_position(session, household_id)),
    )
    session.add(row)
    await session.flush()
    if row.default_grocery_list:
        await _clear_other_defaults(session, household_id, row.id)
    await session.commit()
    await session.refresh(row)
    return row


#: Every writable column on a list, so both surfaces accept the same body.
LIST_FIELDS = ("label", "color", "kind", "hide_on_device", "draft",
               "default_grocery_list", "position")


async def update_list(session: AsyncSession, row: ListModel,
                      body: dict) -> ListModel:
    if "kind" in body:
        body = {**body, "kind": kind_from(body["kind"])}
    if "label" in body:
        body = {**body, "label": label_from(body["label"])}

    for field in LIST_FIELDS:
        if field in body:
            setattr(row, field, body[field])
    if body.get("default_grocery_list"):
        await _clear_other_defaults(session, row.household_id, row.id)
    await session.commit()
    await session.refresh(row)
    return row


async def delete_list(session: AsyncSession, row: ListModel) -> int:
    list_id = row.id
    await session.execute(sql_delete(ListItem).where(ListItem.list_id == list_id))
    await session.delete(row)
    await session.commit()
    return list_id


async def clear_completed(session: AsyncSession, row: ListModel) -> list[int]:
    """Drop every completed item, then close the gaps it left behind."""
    doomed = (await session.execute(
        select(ListItem).where(ListItem.list_id == row.id,
                               ListItem.status == "completed")
    )).scalars().all()
    removed = [i.id for i in doomed]
    sections = {i.section for i in doomed}
    for item in doomed:
        await session.delete(item)
    await session.flush()
    await renumber(session, row.id, *sections)
    await session.commit()
    return removed


# ---- items ------------------------------------------------------------------

async def add_item(session: AsyncSession, list_id: int, body: dict) -> ListItem:
    """Append to the end of its section — the position rule both surfaces share."""
    label = label_from(body.get("label"))
    section = section_name(body.get("section"))
    item = ListItem(
        list_id=list_id,
        label=label,
        status=body.get("status") or "pending",
        section=section,
        position=await next_position(session, list_id, section),
    )
    session.add(item)
    await session.commit()
    await session.refresh(item)
    return item


async def update_item(session: AsyncSession, item: ListItem,
                      body: dict) -> ListItem:
    """
    Edit an item's label, status or section.

    A plain section change appends to the end of the new section and closes the
    gap in the old one; `move_item` is the way to control where it lands.
    """
    if "label" in body:
        item.label = label_from(body["label"])
    if "status" in body:
        status = body["status"]
        if status not in ("pending", "completed"):
            raise ListError("`status` must be pending or completed.")
        item.status = status
    if "section" in body:
        old_section = item.section
        new_section = section_name(body["section"])
        if new_section != old_section:
            item.section = new_section
            item.position = await next_position(session, item.list_id, new_section)
            await session.flush()
            await renumber(session, item.list_id, old_section, new_section)
    await session.commit()
    await session.refresh(item)
    return item


async def delete_item(session: AsyncSession, item: ListItem) -> int:
    item_id, list_id, section = item.id, item.list_id, item.section
    await session.delete(item)
    await session.flush()
    await renumber(session, list_id, section)
    await session.commit()
    return item_id


#: `move_item`'s "the caller said nothing about a section" sentinel — distinct
#: from `None`, which explicitly means "out of any section".
KEEP = object()


async def move_item(session: AsyncSession, household_id: int, item: ListItem,
                    after_item_id: Any = None, section: Any = KEEP) -> ListItem:
    """
    Place an item after `after_item_id` (`None` → first in the section).

    `section` left as `KEEP` means "wherever it is now, or the anchor's section";
    passing `None` explicitly moves it out of any section.
    """
    anchor: Optional[ListItem] = None
    if after_item_id not in (None, "", 0, "0"):
        anchor = await owned_item(session, household_id, int(after_item_id))
        if anchor.list_id != item.list_id:
            raise ListError("after_item_id belongs to a different list.")
        if anchor.id == item.id:
            raise ListError("An item cannot be moved after itself.")

    if section is not KEEP:
        target = section_name(section)
    elif anchor is not None:
        target = anchor.section
    else:
        target = item.section
    if anchor is not None and anchor.section != target:
        raise ListError("after_item_id is not in the target section.")

    old_section = item.section
    ordered = [i for i in await section_items(session, item.list_id, target)
               if i.id != item.id]
    index = 0
    if anchor is not None:
        index = next(n for n, i in enumerate(ordered) if i.id == anchor.id) + 1
    ordered.insert(index, item)

    item.section = target
    for pos, row in enumerate(ordered, 1):
        row.position = pos
    await session.flush()
    if old_section != target:
        await renumber(session, item.list_id, old_section)
    await session.commit()
    await session.refresh(item)
    return item


async def destroy_items(session: AsyncSession, household_id: int,
                        ids: Any) -> list[int]:
    """`DeleteMultipleListItemsParams` — every id, then renumber what they left."""
    if not isinstance(ids, list):
        raise ListError("ids must be a list.")

    removed: list[int] = []
    touched: set[tuple[int, Optional[str]]] = set()
    for raw in ids:
        item = await owned_item(session, household_id, int(raw))
        touched.add((item.list_id, item.section))
        removed.append(item.id)
        await session.delete(item)
    await session.flush()
    for list_id, section in touched:
        await renumber(session, list_id, section)
    await session.commit()
    return removed


async def move_items_to_section(session: AsyncSession, household_id: int,
                                ids: Any, section: Any) -> list[ListItem]:
    """
    `MoveItemsToSectionRequestParams`.

    Items land at the end of the target section in the order they were given.
    """
    if not isinstance(ids, list):
        raise ListError("item_ids must be a list.")
    target = section_name(section)

    items = [await owned_item(session, household_id, int(raw)) for raw in ids]
    if not items:
        return []
    if len({i.list_id for i in items}) > 1:
        raise ListError("All items must belong to the same list.")

    list_id = items[0].list_id
    touched = {i.section for i in items} | {target}
    start = await next_position(session, list_id, target)
    for offset, item in enumerate(items):
        item.section = target
        item.position = start + offset
    await session.flush()
    await renumber(session, list_id, *touched)
    await session.commit()
    for item in items:
        await session.refresh(item)
    return items


async def set_status(session: AsyncSession, household_id: int,
                     ids: Any, status: Any) -> list[ListItem]:
    """
    Mark several items pending or completed in one transaction.

    The caller for this is the Amazon hand-off (#135): you buy a cartful and
    tick off exactly what was in it. Doing that item-by-item over HTTP is N
    round trips, N refresh notifications to the panel, and a partial-failure
    state where some of the shopping is ticked off and some is not.

    Ownership is checked per id **before** anything is written, so a foreign or
    unknown id fails the whole call rather than leaving half of it applied —
    the same guarantee `destroy_items` gives.

    No renumbering: status does not affect ordering. Completed items are
    filtered by the UI, not moved, and `clear_completed` is what removes them.
    """
    if not isinstance(ids, list):
        raise ListError("item_ids must be a list.")
    if status not in ("pending", "completed"):
        raise ListError("`status` must be pending or completed.")

    items = [await owned_item(session, household_id, int(raw)) for raw in ids]
    for item in items:
        item.status = status
    await session.commit()
    for item in items:
        await session.refresh(item)
    return items
