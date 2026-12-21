"""
Calendar events: the domain, shared by the frame and the browser.

Extracted from `routers/calendar_events.py` under #72. This is the subtlest code
in the repository — occurrence expansion, single-instance overrides, EXDATE
handling and the wall-clock/DST rules — and it was being imported across a
package boundary by `webapi/calendar.py` and `routers/countdowns.py`. Sharing it
by import worked, but it left the rules living inside an HTTP router, which is
how the chores duplicate happened.

Everything here takes a session and a `household_id`. No `Frame`, no
`HTTPException`, no JSON:API. Errors are plain Python, as in
`services/profiles.py`; adapters translate them into whichever envelope their
surface owes.

Two rules that look wrong and are load-bearing:

**`ignoretz` on expansion.** DTSTART and any UNTIL/EXDATE have to stay on the
same naive, local footing — dateutil refuses to mix aware and naive, and real
payloads carry both `UNTIL=…Z` and bare `UNTIL=20260829`.

**`replace(tzinfo=…)` per occurrence.** That resolves the offset *for that
date*, so each occurrence keeps its wall clock across a DST transition. It is
the one place pytz would have needed `localize()`.
"""
from __future__ import annotations

import datetime as dt
import secrets
from typing import Iterator, Optional
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import CalendarEvent, Category, EventCategory

#: Hard stops on expansion so a malformed `FREQ=SECONDLY` can't hang a request.
MAX_INSTANCES = 750
MAX_SCAN = 20_000

# `DEFAULT_WINDOW_DAYS` deliberately does NOT live here. The device asks for a
# year either side (400) and the browser's agenda asks for six weeks (45); they
# are two surfaces' presentation choices, not a domain rule, and hoisting them
# into one constant would silently change one of them.


#: Attributes a client may set directly. Anything outside this set is either
#: derived (`kind`), structural (`master_id`), or ours to manage (`rrule`, which
#: goes through `rrule_text` so a bad rule cannot reach storage).
SETTABLE = {
    "summary", "description", "location", "all_day", "timezone", "status",
    "countdown_enabled", "editable", "reminder_minutes", "uid",
}


class CalendarError(ValueError):
    """Something the caller sent is unusable. Carries a message for a person."""


class EventNotFound(LookupError):
    """No such event in this household."""


class CategoryNotFound(LookupError):
    """No such profile in this household."""


def aware(value: dt.datetime | None) -> Optional[dt.datetime]:
    """SQLite hands back naive datetimes; everything we store is UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def parse_ts(value: Optional[str], field: str) -> Optional[dt.datetime]:
    if value is None or value == "":
        return None
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        raise CalendarError(f"`{field}` is not an ISO 8601 timestamp.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def zone_for(name: Optional[str]) -> dt.tzinfo:
    if not name:
        return dt.timezone.utc
    try:
        return ZoneInfo(name)
    except Exception:
        return dt.timezone.utc


def expansion_zone(ev: CalendarEvent, default_tz: Optional[str]) -> dt.tzinfo:
    """
    The zone a series' occurrences are generated in.

    Timed events expand on **local wall clock**: a 09:00 standup is 09:00 on
    both sides of a DST boundary, so the UTC instant has to move by an hour.

    All-day events expand on **UTC**, because that is where the device reads
    them. Verified on the real client 2026-08-07 by planting two all-day events
    and reading the month grid back (the frame was on `America/Los_Angeles` and
    the events on `America/New_York`, so all three candidate zones gave
    different answers):

        stored 2026-08-19T00:00:00Z (UTC midnight)     -> rendered Wed 19  ..ok
        stored 2026-08-21T04:00:00Z (NY local midnight) -> rendered Fri 21 AND
                                                           Sat 22, a two-day
                                                           smear             ..no

    So the client takes the UTC date and ignores both timezones. An all-day
    event is a floating DATE and UTC midnight is how we carry it in an
    instant-typed column; expanding it through any local zone shifts it off
    that anchor and, once the offset changes at a DST boundary, onto the wrong
    day. This is #25.
    """
    if ev.all_day:
        return dt.timezone.utc
    return zone_for(ev.timezone or default_tz)


def epoch(value: dt.datetime) -> int:
    return int(aware(value).timestamp())


def rrule_lines(raw: Optional[str]) -> Optional[list[str]]:
    if not raw:
        return None
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    return lines or None


def rrule_text(value) -> Optional[str]:
    """Accept the wire's array form, a single string, or null."""
    if value is None:
        return None
    if isinstance(value, str):
        lines = [ln.strip() for ln in value.splitlines() if ln.strip()]
    elif isinstance(value, (list, tuple)):
        lines = [str(ln).strip() for ln in value if str(ln).strip()]
    else:
        raise CalendarError("`rrule` must be a string or a list.")
    return "\n".join(lines) or None


def new_uid() -> str:
    """Matches the capture's `from-app-<32 hex>` shape."""
    return "from-app-" + secrets.token_hex(16)


def occurrences(ev: CalendarEvent, win_start: dt.datetime, win_end: dt.datetime,
                default_tz: Optional[str]) -> Iterator[dt.datetime]:
    """Occurrence start times (UTC) for `ev` that overlap [win_start, win_end]."""
    start = aware(ev.starts_at)
    end = aware(ev.ends_at)
    duration = (end - start) if end and end > start else dt.timedelta(0)

    if not ev.rrule:
        if start <= win_end and start + duration >= win_start:
            yield start
        return

    tz = expansion_zone(ev, default_tz)
    local_start = start.astimezone(tz).replace(tzinfo=None)
    try:
        # ignoretz keeps DTSTART and any UNTIL/EXDATE on the same (naive,
        # local) footing — dateutil refuses to mix aware and naive, and real
        # payloads carry both `UNTIL=…Z` and bare `UNTIL=20260829`.
        rules = rrulestr(ev.rrule, dtstart=local_start, forceset=True, ignoretz=True)
    except (ValueError, TypeError):
        # A recurrence we can't parse still has a first occurrence; showing it
        # beats dropping the event off the calendar entirely.
        if start <= win_end and start + duration >= win_start:
            yield start
        return

    # Iterate rather than `.between()`: an rruleset is lazy, so an absurd rule
    # costs us MAX_SCAN steps instead of materialising millions of dates.
    lo = (win_start - duration).astimezone(tz).replace(tzinfo=None)
    hi = win_end.astimezone(tz).replace(tzinfo=None)
    yielded = 0
    for scanned, occ in enumerate(rules):
        if occ > hi or yielded >= MAX_INSTANCES or scanned >= MAX_SCAN:
            return
        if occ < lo:
            continue
        yielded += 1
        # `replace(tzinfo=…)` on a ZoneInfo resolves the offset *for that
        # date*, so each occurrence gets its own DST offset and the wall clock
        # is preserved across a transition. (This is the one place pytz would
        # have been wrong and needed `localize()`.)
        yield occ.replace(tzinfo=tz).astimezone(dt.timezone.utc)


def exdate_line(occ_utc: dt.datetime, ev: CalendarEvent,
                 default_tz: Optional[str]) -> str:
    # Must match the zone `occurrences` expanded in, or the EXDATE names an
    # instant the rule never produced and deleting one occurrence silently
    # does nothing.
    tz = expansion_zone(ev, default_tz)
    return "EXDATE:" + occ_utc.astimezone(tz).strftime("%Y%m%dT%H%M%S")


# ---- countdowns -------------------------------------------------------------
#
# A countdown is not its own entity: it is a view over events carrying
# `countdown_enabled`. The day arithmetic lives here because the browser draws
# the same strip the panel does, and "how many days until" is a domain question
# with two ways to get it subtly wrong (below).

def days_remaining(event_date: dt.date, today: dt.date) -> int:
    """
    Whole calendar days between two *dates* — DST cannot perturb this.

    Subtracting UTC instants and taking `.days` gets two cases wrong: an event
    at 00:30 tomorrow is 1 day away even though it is barely 8 hours off, and a
    countdown spanning a DST change drifts by an hour into the wrong day.
    """
    return (event_date - today).days


def countdown_date(start: dt.datetime, ev: CalendarEvent,
                   zone: dt.tzinfo) -> dt.date:
    """
    The calendar date a countdown is counting down to.

    Timed events are read in the *target* zone: the viewer's "tomorrow" is what
    the number on screen means.

    All-day events are read in **UTC** instead. In iCalendar an all-day event is
    a floating DATE — a birthday is the 3rd of August everywhere — so reading its
    stored instant through any local zone can slide it onto the day before. This
    was once the event's own zone, guarded by a note that it was convention
    rather than evidence; the evidence arrived on 2026-08-07 when the device was
    observed rendering all-day events by their UTC date.
    """
    if ev.all_day:
        return start.astimezone(dt.timezone.utc).date()
    return start.astimezone(zone).date()


# ---- splitting a series: `apply_to=following` -------------------------------
#
# "This and all future" is the one scope that cannot be expressed as an override
# or an EXDATE, because it changes where the *rule* stops. RFC 5545 calendars
# implement it by splitting: the original series is truncated just before the
# chosen occurrence, and a new series starts at it carrying the edit. That is
# what these do, and both surfaces call them, so `following` cannot mean two
# different things depending on where it was asked for.

#: Rule parts that bound a series. They are mutually exclusive per RFC 5545, so
#: a split has to preserve whichever one the rule already used.
_BOUNDS = ("UNTIL", "COUNT")


def _rule_line(lines: list[str]) -> Optional[int]:
    for index, line in enumerate(lines):
        if line.upper().startswith("RRULE"):
            return index
    return None


def _parts_of(line: str) -> tuple[str, list[tuple[str, str]]]:
    """`RRULE:FREQ=WEEKLY;COUNT=5` → (`RRULE`, [(`FREQ`,`WEEKLY`), …])."""
    head, _, tail = line.partition(":")
    parts = []
    for chunk in tail.split(";"):
        if not chunk.strip():
            continue
        key, _, value = chunk.partition("=")
        parts.append((key.strip().upper(), value.strip()))
    return head, parts


def _rebuild(head: str, parts: list[tuple[str, str]]) -> str:
    return f"{head}:" + ";".join(f"{k}={v}" for k, v in parts)


def _local_stamp(occ_utc: dt.datetime, ev: CalendarEvent,
                 default_tz: Optional[str]) -> str:
    """
    A rule bound, in the same footing `occurrences` expands in.

    **Local wall time, no `Z`.** Expansion parses with `ignoretz=True`, so a
    `UNTIL=…Z` would be read as if it were local and land the cut-off off by the
    UTC offset — which is how a "this and following" edit silently keeps or
    loses one occurrence at the boundary. Same convention as `exdate_line`.
    """
    tz = expansion_zone(ev, default_tz)
    return occ_utc.astimezone(tz).strftime("%Y%m%dT%H%M%S")


def _count_before(ev: CalendarEvent, occurrence: dt.datetime,
                  default_tz: Optional[str]) -> int:
    """How many occurrences of `ev` start strictly before `occurrence`."""
    window_start = aware(ev.starts_at) - dt.timedelta(seconds=1)
    return sum(1 for occ in occurrences(ev, window_start, occurrence, default_tz)
               if occ < occurrence)


def truncate_before(master: CalendarEvent, occurrence: dt.datetime,
                    default_tz: Optional[str]) -> bool:
    """
    End the series just before `occurrence`. False if nothing would be left.

    A `COUNT` rule is re-counted rather than converted to `UNTIL`: the two are
    mutually exclusive, and rewriting one as the other changes what the rule
    means if the series is later edited again.
    """
    lines = rrule_lines(master.rrule) or []
    index = _rule_line(lines)
    if index is None:
        return False

    head, parts = _parts_of(lines[index])
    kept = [(k, v) for k, v in parts if k not in _BOUNDS]
    had_count = any(k == "COUNT" for k, _ in parts)

    if had_count:
        before = _count_before(master, occurrence, default_tz)
        if before <= 0:
            return False
        kept.append(("COUNT", str(before)))
    else:
        cutoff = occurrence - dt.timedelta(seconds=1)
        if cutoff < aware(master.starts_at):
            return False
        kept.append(("UNTIL", _local_stamp(cutoff, master, default_tz)))

    lines[index] = _rebuild(head, kept)
    master.rrule = "\n".join(lines)
    return True


def _remaining_rule(master: CalendarEvent, occurrence: dt.datetime,
                    default_tz: Optional[str]) -> Optional[str]:
    """The rule for the new series: the old one, with `COUNT` reduced."""
    lines = list(rrule_lines(master.rrule) or [])
    index = _rule_line(lines)
    if index is None:
        return None

    head, parts = _parts_of(lines[index])
    if any(k == "COUNT" for k, _ in parts):
        total = next(int(v) for k, v in parts if k == "COUNT")
        before = _count_before(master, occurrence, default_tz)
        left = max(total - before, 1)
        parts = [(k, str(left) if k == "COUNT" else v) for k, v in parts]
        lines[index] = _rebuild(head, parts)
    # EXDATEs are copied verbatim. One before the new DTSTART, or after the old
    # UNTIL, simply never matches — harmless, and cheaper than deciding which
    # side of the split each exclusion belongs to.
    return "\n".join(lines)


async def split_series(session: AsyncSession, master: CalendarEvent,
                       occurrence: dt.datetime,
                       default_tz: Optional[str]) -> CalendarEvent:
    """
    Split a series at `occurrence` and return the new series row.

    The original is truncated to end just before the occurrence; the new row
    starts at it, carries the same rule, and adopts any overrides from the
    occurrence onwards. If the split lands on the very first occurrence there is
    nothing in front of it, so the original row *is* the new series and is
    returned unchanged — "this and following" and "all" are the same edit there.
    """
    base_start = aware(master.starts_at)
    base_end = aware(master.ends_at)
    duration = (base_end - base_start) if base_end and base_end > base_start \
        else dt.timedelta(0)

    remaining = _remaining_rule(master, occurrence, default_tz)
    if not truncate_before(master, occurrence, default_tz):
        return master                      # split at the head: nothing to cut

    later = CalendarEvent(
        household_id=master.household_id,
        uid=new_uid(),                     # a new series is a new UID upstream
        summary=master.summary,
        description=master.description,
        location=master.location,
        starts_at=occurrence,
        ends_at=(occurrence + duration) if base_end else None,
        all_day=master.all_day,
        timezone=master.timezone,
        status=master.status,
        rrule=remaining,
        invited_emails=master.invited_emails,
        countdown_enabled=master.countdown_enabled,
        source_calendar_id=master.source_calendar_id,
        editable=master.editable,
        reminder_minutes=master.reminder_minutes,
    )
    session.add(later)
    await session.flush()

    for cid in (await category_ids_for([master.id], session)).get(master.id, []):
        session.add(EventCategory(event_id=later.id, category_id=cid))

    # Overrides from the split onwards belong to the new series; earlier ones
    # stay with the original.
    for row in (await session.execute(
        select(CalendarEvent).where(CalendarEvent.master_id == master.id)
    )).scalars().all():
        if row.recurrence_id is not None and aware(row.recurrence_id) >= occurrence:
            row.master_id = later.id
            row.uid = later.uid
    await session.flush()
    return later


async def owned(event_id: int, household_id: int, session: AsyncSession) -> CalendarEvent:
    ev = await session.get(CalendarEvent, event_id)
    if ev is None or ev.household_id != household_id:
        raise EventNotFound()
    return ev


async def resolve_event(
        event_id: str, household_id: int,
        session: AsyncSession) -> tuple[CalendarEvent, Optional[dt.datetime]]:
    """
    Turn a wire id into `(series_row, occurrence_start)`.

    `123` → the row itself; `123-1785729600` → row 123 plus the occurrence it
    names. If the id points at an override row we walk up to its master, so
    both spellings of "this instance" land in the same place.
    """
    base, _, suffix = str(event_id).partition("-")
    if not base.isdigit() or (suffix and not suffix.isdigit()):
        raise EventNotFound()

    ev = await owned(int(base), household_id, session)
    occurrence = (
        dt.datetime.fromtimestamp(int(suffix), dt.timezone.utc) if suffix else None
    )
    if ev.master_id is not None:
        master = await owned(ev.master_id, household_id, session)
        return master, occurrence or aware(ev.recurrence_id)
    return ev, occurrence


async def override_at(master: CalendarEvent, occurrence: dt.datetime,
                       session: AsyncSession) -> Optional[CalendarEvent]:
    rows = (await session.execute(
        select(CalendarEvent).where(CalendarEvent.master_id == master.id)
    )).scalars().all()
    for row in rows:
        if row.recurrence_id is not None and epoch(row.recurrence_id) == epoch(occurrence):
            return row
    return None


async def ensure_override(master: CalendarEvent, occurrence: dt.datetime,
                          session: AsyncSession) -> CalendarEvent:
    """
    The detached copy of one occurrence — `master_id` + `recurrence_id` are
    exactly what the model carries them for. It starts life as a clone of the
    series (categories included) so an edit to one field doesn't silently reset
    the rest.
    """
    existing = await override_at(master, occurrence, session)
    if existing is not None:
        return existing

    base_start = aware(master.starts_at)
    base_end = aware(master.ends_at)
    duration = (base_end - base_start) if base_end and base_end > base_start \
        else dt.timedelta(0)
    override = CalendarEvent(
        household_id=master.household_id,
        uid=master.uid,
        summary=master.summary,
        description=master.description,
        location=master.location,
        starts_at=occurrence,
        ends_at=(occurrence + duration) if base_end else None,
        all_day=master.all_day,
        timezone=master.timezone,
        status=master.status,
        rrule=None,                      # an override is one date, never a rule
        master_id=master.id,
        recurrence_id=occurrence,
        invited_emails=master.invited_emails,
        countdown_enabled=master.countdown_enabled,
        source_calendar_id=master.source_calendar_id,
        editable=master.editable,
        reminder_minutes=master.reminder_minutes,
    )
    session.add(override)
    await session.flush()
    for cid in (await category_ids_for([master.id], session)).get(master.id, []):
        session.add(EventCategory(event_id=override.id, category_id=cid))
    await session.flush()
    return override


async def category_ids_for(event_ids: list[int],
                           session: AsyncSession) -> dict[int, list[int]]:
    if not event_ids:
        return {}
    rows = (await session.execute(
        select(EventCategory)
        .where(EventCategory.event_id.in_(event_ids))
        .order_by(EventCategory.id)
    )).scalars().all()
    out: dict[int, list[int]] = {}
    for row in rows:
        out.setdefault(row.event_id, []).append(row.category_id)
    return out


def requested_category_ids(body: dict) -> Optional[list[int]]:
    """
    The client's own model carries categories as a JSON:API relationship
    (`CalendarEvent.Relationships.categories.data[]`). No write capture exists,
    so we also accept the flat `category_ids` list that the chore endpoints use.
    """
    raw = None
    rel = body.get("relationships") or {}
    if isinstance(rel, dict) and isinstance(rel.get("categories"), dict):
        raw = rel["categories"].get("data")
    if raw is None and "category_ids" in body:
        raw = body["category_ids"]
    if raw is None and "categories" in body:
        raw = body["categories"]
        if isinstance(raw, dict):
            raw = raw.get("data")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise CalendarError("`category_ids` must be a list.")

    ids: list[int] = []
    for item in raw:
        value = item.get("id") if isinstance(item, dict) else item
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            raise CalendarError(f"Bad category id: {item!r}.")
    return ids


def require_category(ids: Optional[list[int]]) -> list[int]:
    """
    Every event written through this API must name at least one profile (#31).

    The client's own editor refuses to save an event without one, so an event
    with no category is a state the device can *render* but never *modify* --
    the user meets it only at the moment they try to edit, with no clue why.
    Rejecting at the door is the honest failure: our API should not be able to
    mint rows the client it serves cannot handle.

    Not enforced on the ICS import path, deliberately. One-way imports are
    `editable=False`, so the device never offers to edit them and the trap
    doesn't exist; forcing a profile onto a subscribed calendar would be
    inventing ownership the feed never stated.
    """
    if not ids:
        raise CalendarError(
            "An event needs at least one profile: pass `category_ids`. "
            "The device cannot edit an event that has none.")
    return ids


async def set_categories(event: CalendarEvent, ids: list[int], household_id: int,
                          session: AsyncSession) -> None:
    for cid in ids:
        cat = await session.get(Category, cid)
        if cat is None or cat.household_id != household_id:
            raise CategoryNotFound(cid)
    existing = (await session.execute(
        select(EventCategory).where(EventCategory.event_id == event.id)
    )).scalars().all()
    for row in existing:
        await session.delete(row)
    await session.flush()
    for cid in dict.fromkeys(ids):
        session.add(EventCategory(event_id=event.id, category_id=cid))


def apply_attributes(ev: CalendarEvent, body: dict) -> None:
    for field in SETTABLE:
        if field in body and body[field] is not None:
            setattr(ev, field, body[field])
    if "invited_emails" in body:
        value = body["invited_emails"]
        if isinstance(value, (list, tuple)):
            value = ",".join(str(v).strip() for v in value if str(v).strip())
        ev.invited_emails = value or None
    if "starts_at" in body:
        ev.starts_at = parse_ts(body["starts_at"], "starts_at")
    if "ends_at" in body:
        ev.ends_at = parse_ts(body["ends_at"], "ends_at")
