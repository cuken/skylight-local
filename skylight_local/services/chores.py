"""
Chores: the domain, shared by the frame and the browser.

Extracted from `routers/chores.py` under #72, and that extraction is not
housekeeping — it is the fix for a bug that reached production. `webapi/chores.py`
borrowed this module's read helpers across a package boundary and then wrote its
*own* create, which forgot to set `group` and `series`. The client's serialiser
drops a row with nulls there, so a chore created in the web app was in the
database, rendered in the web app, and served correctly on `/hq/chores` with a
fresh ETag — and never appeared on the frame. Nothing errored anywhere.

Everything here takes a session and a `household_id`. It knows nothing about
HTTP: no `Frame`, no `HTTPException`, no JSON:API. The two routers are adapters
over it and are where the surfaces are *allowed* to differ — wire shape, body
parsing, and error envelope, because the device tolerates things a browser
should not be allowed to send.

Errors are plain Python, following `services/profiles.py`: adapters translate
them into whichever envelope their surface owes.

Four classes of chore, distinguished by how they are scheduled and when they
expire:

* `timed`   — a specific date *and* a time (`start` + `start_time`).
* `allday`  — a specific date, no time.
* `anytime` — neither; it sits on the chart until somebody does it.
* `late`    — **derived, never stored.** A dated chore whose day has passed
  without being completed. It keeps rolling forward onto the current day,
  indefinitely, and still counts toward that day's goal.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from dateutil.parser import isoparse, parse as parse_datetime
from dateutil.rrule import rrulestr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Category, Chore, Household, RewardPoint

#: Synthetic id of a generated occurrence: ``<master id>-<YYYY-MM-DD>``.
OCCURRENCE_ID = re.compile(r"^(\d+)-(\d{4}-\d{2}-\d{2})$")

#: Guard against a runaway RRULE (e.g. FREQ=SECONDLY with no UNTIL).
MAX_OCCURRENCES = 500

STATUSES = ("pending", "completed", "skipped")

#: What the client calls a status, mapped to what we store.
#:
#: The panel spells it ``complete``, and `/hq/chores/{series}/completions` used
#: to 422 every tap because of it (#79). There is no capture of that call and no
#: kotlinx serialiser for it — it is form-encoded — so the spellings here are
#: the ones observed in the wild, and the list grows when a log shows a new one.
#: Unknown values still raise: accepting anything at all would turn a typo into
#: a silent no-op, which is the failure mode this endpoint already had.
STATUS_SYNONYMS = {
    "complete": "completed",
    "incomplete": "pending",
    "done": "completed",
    "undone": "pending",
    "false": "pending",
    "true": "completed",
}


# ---- errors -----------------------------------------------------------------

class ChoreError(ValueError):
    """Something the caller sent is unusable. Carries a message for a person."""


class ChoreNotFound(LookupError):
    """No such chore in this household."""


class CategoryNotFound(LookupError):
    """No such profile in this household."""


# ---- date plumbing ----------------------------------------------------------

def utc(value: Optional[dt.datetime]) -> Optional[dt.datetime]:
    """SQLite hands datetimes back naive; treat those as UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc)


def day_start(day: dt.date) -> dt.datetime:
    """We store a chore's *date* as UTC midnight; the clock lives in start_time."""
    return dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc)


def date_of(value: Optional[dt.datetime]) -> Optional[dt.date]:
    v = utc(value)
    return None if v is None else v.date()


def date_in(value: Optional[dt.datetime], tz: Optional[ZoneInfo]) -> Optional[dt.date]:
    """
    The calendar date a timestamp fell on **in the household's zone**.

    `date_of` answers the same question in UTC, which is right for a chore's
    `start` — that is stored as UTC midnight standing in for a plain date — and
    wrong for `completed_at`, which is a real instant. West of Greenwich the two
    disagree for the last hours of every evening.
    """
    v = utc(value)
    if v is None:
        return None
    return v.astimezone(tz).date() if tz else v.date()


def zone_for(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def today_in(now: dt.datetime, tz: ZoneInfo) -> dt.date:
    return utc(now).astimezone(tz).date()


def parse_date(value) -> Optional[dt.date]:
    """Accept ``2026-08-06``, a full ISO timestamp, or ``None``/empty."""
    if value in (None, ""):
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return isoparse(str(value)).date()
    except ValueError:
        try:
            return parse_datetime(str(value)).date()
        except (ValueError, OverflowError):
            raise ChoreError(f"Unparseable date: {value!r}")


def parse_time(value) -> Optional[str]:
    """``start_time`` is a wall clock on the wire (``"13:00"``), not a datetime."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not re.match(r"^\d{1,2}:\d{2}(:\d{2})?$", text):
        raise ChoreError(f"Unparseable time: {value!r}")
    hh, mm = text.split(":")[:2]
    return f"{int(hh):02d}:{mm}"


async def household_zone(session: AsyncSession, household_id: int,
                         override: Optional[str] = None) -> ZoneInfo:
    household = await session.get(Household, household_id)
    return zone_for(override or (household.timezone if household else None))


# ---- classification ---------------------------------------------------------

def classify(chore: Chore, *, on: Optional[dt.date] = None,
             today: Optional[dt.date] = None, status: Optional[str] = None,
             is_late: Optional[bool] = None) -> str:
    """
    The chore's class *as the device sees it*.

    ``late`` is derived, never a stored ``kind``: a dated chore, still open,
    that either sits on a day already behind us *or* has been rolled forward
    onto today by :func:`promote_late_chores` — after the roll its date is
    today, so the ``is_late`` breadcrumb is the only thing left saying it was
    supposed to be done earlier.

    ``on``/``status``/``is_late`` are overridable because a *generated*
    occurrence doesn't own the master row's date, status or breadcrumb.
    """
    day = on if on is not None else date_of(chore.start)
    if day is None:
        return "anytime"
    status = status or chore.status
    late = bool(chore.is_late) if is_late is None else is_late
    if status == "pending" and (late or (today is not None and day < today)):
        return "late"
    return "timed" if chore.start_time else "allday"


def recurrence_lines(chore: Chore) -> list[str]:
    if not chore.recurrence_set:
        return []
    return [ln for ln in chore.recurrence_set.splitlines() if ln.strip()]


# ---- rollover ---------------------------------------------------------------

async def promote_late_chores(session: AsyncSession, household_id: int,
                              now: Optional[dt.datetime] = None) -> int:
    """
    Roll incomplete dated chores forward onto the current day.

    A ``timed``/``allday`` chore that nobody finished doesn't quietly disappear
    off the bottom of yesterday — upstream keeps dragging it onto today, marked
    late, until it is done or deleted.

    Recurring **masters** are deliberately skipped: their ``start`` is the
    ``DTSTART`` of the rrule, and moving it would silently rewrite the whole
    series. Their past-due occurrences are surfaced as late by the expander
    instead (and a write to one materialises a concrete row, which *does* roll).

    Idempotent. Returns the number of rows rolled.
    """
    now = utc(now) or dt.datetime.now(dt.timezone.utc)
    tz = await household_zone(session, household_id)
    today = today_in(now, tz)

    rows = (await session.execute(
        select(Chore).where(
            Chore.household_id == household_id,
            Chore.status == "pending",
            Chore.start.is_not(None),
            Chore.recurring.is_(False),
        )
    )).scalars().all()

    rolled = 0
    for chore in rows:
        if date_of(chore.start) < today:
            chore.start = day_start(today)
            chore.is_late = True
            rolled += 1
    if rolled:
        await session.commit()
    return rolled


# ---- expansion --------------------------------------------------------------

def rule_for(text: str, start: dt.date):
    """
    Parse an RFC 5545 rule anchored at ``start``.

    ``ignoretz`` is the whole point, and it is not optional. Both spellings of
    ``UNTIL`` occur in the wild — the chores capture has the bare
    ``UNTIL=20260829``, the meals capture has ``UNTIL=20260805T000000Z`` — and
    dateutil rejects the combination of an aware ``UNTIL`` with a naive
    ``DTSTART`` (its error message blames an aware DTSTART, which is
    misleading). Dropping the zone on both sides accepts both forms.
    """
    return rrulestr(text, dtstart=dt.datetime.combine(start, dt.time.min),
                    ignoretz=True)


def clean_recurrence_set(raw) -> Optional[str]:
    """
    Validate a rule at *write* time, so unparseable rules can't reach storage.

    Read-side expansion degrades to "no occurrences" on a bad rule, which makes
    a chore silently vanish from the chart rather than erroring — a rotten
    failure mode to debug.
    """
    if raw is None:
        return None
    text = "\n".join(str(v) for v in raw) if isinstance(raw, (list, tuple)) else str(raw)
    text = text.strip()
    if not text:
        return None
    try:
        rule_for(text, dt.date(2020, 1, 1))
    except Exception:
        raise ChoreError(
            "recurrence_set is not a valid RFC 5545 recurrence rule.")
    return text


def expand(chore: Chore, after: dt.date, before: dt.date,
           overridden: set[dt.date]) -> list[dt.date]:
    """Dates this recurring master occupies inside ``[after, before]``."""
    start = date_of(chore.start)
    lines = recurrence_lines(chore)
    if start is None or not lines:
        return []
    try:
        rule = rule_for("\n".join(lines), start)
    except Exception:
        # Backstop only — clean_recurrence_set() rejects these on the way in.
        return []

    limit = date_of(chore.recurring_until)
    stop = min(before, limit) if limit else before
    if stop < after:
        return []

    out: list[dt.date] = []
    for moment in rule.between(dt.datetime(after.year, after.month, after.day),
                               dt.datetime(stop.year, stop.month, stop.day,
                                           23, 59, 59),
                               inc=True):
        day = moment.date()
        if day not in overridden:
            out.append(day)
        if len(out) >= MAX_OCCURRENCES:
            break
    return out


def in_window(day: Optional[dt.date], after: dt.date, before: dt.date) -> bool:
    return day is not None and after <= day <= before


async def collect(session: AsyncSession, household_id: int, after: dt.date,
                  before: dt.date, today: dt.date, *, include_late: bool,
                  include_up_for_grabs: bool, tz: Optional[ZoneInfo] = None
                  ) -> list[tuple[Chore, Optional[dt.date]]]:
    """
    Every (row, date) pair visible in the window. ``date`` is None for anytime.

    ``tz`` is the household's zone, and it is needed for one comparison only:
    whether a completed ``anytime`` chore was completed *inside* the window.
    ``after``/``before``/``today`` are local dates, so dating the completion in
    UTC compared two different calendars. `completion_by_category` already
    converted; this did not, so for the last hours of a New York evening a
    chore ticked off just now counted toward the "3/7" in the header and
    simultaneously vanished from the list under it.
    """
    rows = (await session.execute(
        select(Chore)
        .where(Chore.household_id == household_id)
        .order_by(Chore.position, Chore.id)
    )).scalars().all()

    # A concrete row in a series that isn't the master overrides the generated
    # occurrence for its date — that's how "complete just this Tuesday" works,
    # and (via status=skipped) how "delete just this Tuesday" works too. Skipped
    # rows therefore have to be counted here before they are filtered out below.
    #
    # Keyed on `series` alone, never on the owner (#219). `create_many` gives
    # each profile its own `series`, so one series is one master already; the
    # owner is not part of that identity and can change under you. Claiming an
    # Up For Grabs chore moves the override to whoever claimed it, and while
    # the owner was in this key the master went on emitting a pending
    # occurrence beside the completed one — the chore was ticked and would not
    # go away.
    overrides: dict[str, set[dt.date]] = {}
    for row in rows:
        if row.recurring or not row.series or row.start is None:
            continue
        overrides.setdefault(row.series, set()).add(date_of(row.start))

    out: list[tuple[Chore, Optional[dt.date]]] = []
    for row in rows:
        if row.status == "skipped":
            continue
        if row.up_for_grabs and not include_up_for_grabs:
            continue
        if row.recurring:
            own = overrides.get(row.series or "", set())
            for day in expand(row, after, before, own):
                if not include_late and day < today and day != date_of(row.start):
                    continue
                out.append((row, day))
            continue
        day = date_of(row.start)
        if day is None:
            # anytime: no date, so no window. It persists until it's done —
            # once done it drops out unless it was done inside the window.
            done = date_in(row.completed_at, tz)
            if row.status == "pending" or in_window(done, after, before):
                out.append((row, None))
            continue
        if not in_window(day, after, before):
            continue
        if not include_late and classify(row, on=day, today=today) == "late":
            continue
        out.append((row, day))
    return out


def completion_by_category(pairs: Iterable[tuple[Chore, Optional[dt.date]]],
                           day: dt.date, tz: ZoneInfo) -> dict[str, dict]:
    """
    Per-profile ``completed``/``total`` for one day.

    **Denominator: what is on the profile's plate today** — every dated chore
    whose effective date *is* ``day`` (rollover puts late ones there), plus
    every ``anytime`` chore still open or completed today.

    The alternative reading, "all chores assigned to the profile", was rejected:
    ``anytime`` chores never expire, so that denominator only grows and the
    fraction stops meaning anything after a week.

    ``up_for_grabs`` chores are excluded: they aren't committed to anybody yet.
    """
    tally: dict[str, dict] = {}
    for chore, on in pairs:
        if chore.up_for_grabs:
            continue
        if on is None:
            done_on = None
            if chore.completed_at is not None:
                done_on = utc(chore.completed_at).astimezone(tz).date()
            if chore.status == "completed" and done_on != day:
                continue
        elif on != day:
            continue

        bucket = tally.setdefault(str(chore.category_id), {"completed": 0, "total": 0})
        bucket["total"] += 1
        generated = on is not None and on != date_of(chore.start)
        if not generated and chore.status == "completed":
            bucket["completed"] += 1
    return tally


# ---- ownership --------------------------------------------------------------

def unassigned(body: dict) -> bool:
    """
    Whether this write means "Up For Grabs".

    Either way of saying it counts, because both surfaces say it differently:
    the web app ticks the box, and the device simply does not name a profile.
    Treating them as one fact is what keeps `up_for_grabs` and a null
    `category_id` from ever disagreeing — the contradiction #158 was about.

    A blank string counts as absent: form bodies send the key with an empty
    value, which is already how the update path reads it.
    """
    if body.get("up_for_grabs"):
        return True
    return "category_id" not in body or body.get("category_id") in (None, "")


async def owned_category(session: AsyncSession, household_id: int,
                         cid) -> Category:
    """
    Resolve a category id. Only call this where a category is genuinely required
    (creation); an update that omits it must leave the existing assignment alone
    rather than 422 — the client PATCHes chores without resending category_id,
    which previously made reassignment impossible. Observed 2026-08-07.
    """
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        raise ChoreError("category_id is required.")
    category = await session.get(Category, cid)
    if category is None or category.household_id != household_id:
        raise CategoryNotFound(cid)
    return category


async def owned(session: AsyncSession, household_id: int, cid: int) -> Chore:
    chore = await session.get(Chore, cid)
    if chore is None or chore.household_id != household_id:
        raise ChoreNotFound(cid)
    return chore


async def resolve(session: AsyncSession, household_id: int, cid: str) -> Chore:
    """
    Resolve a wire id to a writable row.

    A plain integer is a real row. ``<id>-<date>`` is a generated occurrence, so
    materialise it: a concrete sibling in the same ``series``/``group`` pinned to
    that date. Subsequent reads prefer it over the generated one.
    """
    cid = str(cid)
    if cid.isdigit():
        return await owned(session, household_id, int(cid))

    match = OCCURRENCE_ID.match(cid)
    if not match:
        raise ChoreNotFound(cid)
    master = await owned(session, household_id, int(match.group(1)))
    day = dt.date.fromisoformat(match.group(2))

    # Matched on `series` alone, never on the owner (#219). `create_many` gives
    # every profile its own `series` and shares only the `group`, so the series
    # already identifies one master — while the owner is something a write can
    # legitimately change. Claiming an Up For Grabs chore does exactly that, and
    # with `category_id` in this lookup the override became invisible to the
    # next tap: a second row for the same day, every time.
    existing = (await session.execute(
        select(Chore).where(
            Chore.household_id == household_id,
            Chore.series == master.series,
            Chore.recurring.is_(False),
            Chore.start == day_start(day),
        )
    )).scalars().first()
    if existing is not None:
        return existing

    occurrence = Chore(
        household_id=master.household_id,
        category_id=master.category_id,
        group=master.group,
        series=master.series,
        summary=master.summary,
        description=master.description,
        emoji=master.emoji,
        kind="timed" if master.start_time else "allday",
        start=day_start(day),
        start_time=master.start_time,
        status="pending",
        recurring=False,
        up_for_grabs=master.up_for_grabs,
        star_value=master.star_value,
        routine_block=master.routine_block,
        position=master.position,
    )
    session.add(occurrence)
    await session.flush()
    return occurrence


# ---- writes -----------------------------------------------------------------

#: The hour each routine block sits at, taken from the client's own enum
#: (`RoutineTimePeriodDataModel`: `Morning(6)`, `Afternoon(14)`, `Evening(20)`)
#: rather than chosen here. The client maps a chore into a period by comparing
#: hours, so these values *are* the contract — a routine at any other time gets
#: filed under whichever period is nearest.
ROUTINE_HOURS: dict[str, str] = {
    "morning": "06:00",
    "afternoon": "14:00",
    "evening": "20:00",
}


#: `BYHOUR=6` in a submitted rule — how the *device* says "morning routine".
#:
#: The web app sends `routine_block` outright, but the frame expresses the same
#: intent by putting the block's hour in the recurrence rule and nothing else
#: (#215). Stored verbatim that hour is invisible: `classify()` reads
#: `start_time`, the serialiser sends `routine_block`, and neither looks inside
#: the rule — so the chore came back as an ordinary chore and the edit appeared
#: to do nothing.
_BYHOUR = re.compile(r"\bBYHOUR=([0-9,\s]+)", re.IGNORECASE)


def routine_block_for_hour(hour: int) -> str:
    """
    The block an hour belongs to, nearest wins.

    Nearest rather than exact because that is what the client does: its
    `RoutinesRecurrencePresenter` files a chore into a period by comparing
    hours, so a routine at 07:00 is a morning one to the device and must be a
    morning one here too.
    """
    return min(ROUTINE_HOURS,
               key=lambda name: abs(int(ROUTINE_HOURS[name][:2]) - hour))


def _sole_byhour(rule: Optional[str]) -> Optional[int]:
    """The single hour a rule pins itself to, or None if it names 0 or 2+."""
    if not rule:
        return None
    hours: list[int] = []
    for match in _BYHOUR.finditer(rule):
        hours += [int(h) for h in match.group(1).replace(" ", "").split(",") if h]
    # Two hours is not one block, and guessing between them would file the
    # chore under a period the device disagrees with. Leave it alone.
    return hours[0] if len(hours) == 1 and 0 <= hours[0] <= 23 else None


def _strip_byhour(rule: str) -> str:
    """
    Drop `BYHOUR` once its hour has been promoted to `start_time`.

    One fact, one representation (#158). The hour now lives in `start_time`,
    which is where every other routine keeps it and the only place anything
    reads it from; leaving a second copy in the rule invites the two to
    disagree. Safe for expansion: `expand()` works in whole dates, and BYHOUR
    does not change which *days* a daily rule yields.
    """
    cleaned = _BYHOUR.sub("", rule)
    cleaned = re.sub(r";{2,}", ";", cleaned)
    cleaned = re.sub(r"[;\s]+$", "", cleaned, flags=re.MULTILINE)
    return re.sub(r"(?<=:);", "", cleaned)


def kind_for(start: Optional[dt.date], start_time: Optional[str]) -> str:
    if start is None:
        return "anytime"
    return "timed" if start_time else "allday"


def apply_fields(chore: Chore, body: dict) -> None:
    """Shared create/update field mapping. Absent keys are left alone."""
    if "summary" in body:
        chore.summary = (body.get("summary") or "").strip()
    for wire, attr in (("description", "description"),
                       ("emoji_icon", "emoji"),
                       ("position", "position")):
        if wire in body:
            setattr(chore, attr, body[wire])
    if "routine_block" in body:
        chore.routine_block = body["routine_block"]
        # A routine is keyed by its HOUR, not by its name (#185). The client's
        # `RoutineTimePeriodDataModel` is `Morning(6), Afternoon(14),
        # Evening(20)` and `RoutinesRecurrencePresenter` files a chore into a
        # period by matching the hour, nearest wins. Sending the block name
        # buys nothing — the client has no field for it — and sending no time
        # at all is what made these chores invisible: flagged as routines and
        # belonging to no period.
        #
        # Set here rather than in the serializer so `classify()` sees it too.
        # It reads `start_time` to decide `chore_class`, so deriving on the way
        # out would emit a time and an `allday` class that contradict it.
        if chore.routine_block and not body.get("start_time"):
            chore.start_time = ROUTINE_HOURS.get(chore.routine_block.lower())
    if "up_for_grabs" in body:
        chore.up_for_grabs = bool(body["up_for_grabs"])
    # One fact, one representation (#158). Up For Grabs *is* having no owner, so
    # the flag and the column are never allowed to disagree: a chore that was
    # both flagged and assigned was counted as nobody's work while still showing
    # under somebody's name on the device.
    #
    # Only when this write said something about ownership — a rename must not
    # reopen an assignment, and an occurrence copied off a master must not have
    # its owner recomputed.
    if "up_for_grabs" in body or "category_id" in body:
        # Read from the *write*, not from the chore's current flag: claiming a
        # task names an owner without mentioning the flag, and consulting the
        # old value there would null the assignment that was just made.
        if body.get("up_for_grabs"):
            chore.category_id = None
        chore.up_for_grabs = chore.category_id is None
    if "in_task_box" in body:
        chore.in_task_box = bool(body["in_task_box"])
    if "repeats_on_completed" in body:
        chore.repeats_on_completed = bool(body["repeats_on_completed"])
    for wire in ("reward_points", "star_value"):
        if wire in body:
            chore.star_value = int(body[wire] or 0)

    if "start" in body:
        day = parse_date(body["start"])
        chore.start = day_start(day) if day else None
        # A chore that's been given a fresh date is no longer late.
        chore.is_late = False
    if "start_time" in body:
        chore.start_time = parse_time(body["start_time"])
    if "recurring_until" in body:
        day = parse_date(body["recurring_until"])
        chore.recurring_until = day_start(day) if day else None
    if "recurrence_set" in body:
        chore.recurrence_set = clean_recurrence_set(body["recurrence_set"])
        # The device names a routine only by the hour inside its rule (#215).
        # Promote that to the two fields everything actually reads, unless this
        # write already said which block it wants -- an explicit `routine_block`
        # or `start_time` is the author speaking, and beats an inference.
        if "routine_block" not in body and "start_time" not in body:
            hour = _sole_byhour(chore.recurrence_set)
            if hour is not None:
                chore.routine_block = routine_block_for_hour(hour)
                chore.start_time = ROUTINE_HOURS[chore.routine_block]
                chore.recurrence_set = _strip_byhour(chore.recurrence_set) or None
    if "recurring" in body:
        chore.recurring = bool(body["recurring"])
    if chore.recurring and not chore.recurrence_set:
        chore.recurring = False

    # `routine` as a plain boolean — how the **phone app** says it (#255).
    #
    # Its Add Task screen offers Chore / Routine / Task Box as three modes of
    # one form and posts them all to `chores/create_multiple`, with `routine`
    # alongside `summary`. There is no routine resource, so the boolean has to
    # land on the only representation we have, which is `routine_block`.
    #
    # Applied **last**, after `start_time` and `recurrence_set`, because the
    # block is derived from the hour and both of those can carry one. An
    # explicit `routine_block` still wins: it is the author naming the block
    # outright, and an inference must not overrule that.
    #
    # A routine with no hour at all is the #185 bug — flagged as a routine,
    # belonging to no period, and dropped by the client. So when nothing in the
    # write says when, the earliest block is used and its hour is stamped, which
    # is the same repair `db._heal_chore_invariants` applies to existing rows.
    if "routine" in body and "routine_block" not in body:
        if body["routine"]:
            hour = None
            if chore.start_time:
                hour = int(str(chore.start_time)[:2])
            elif chore.recurrence_set:
                hour = _sole_byhour(chore.recurrence_set)
            chore.routine_block = (routine_block_for_hour(hour)
                                   if hour is not None else "morning")
            if not chore.start_time:
                chore.start_time = ROUTINE_HOURS[chore.routine_block]
        else:
            # Only the flag. `start_time` is left alone: the author may have
            # chosen that time for its own sake, and clearing it would silently
            # turn a timed chore into an all-day one.
            chore.routine_block = None

    chore.kind = kind_for(date_of(chore.start), chore.start_time)


async def next_position(session: AsyncSession, household_id: int) -> int:
    return (await session.execute(
        select(func.coalesce(func.max(Chore.position), -1) + 1)
        .where(Chore.household_id == household_id)
    )).scalar_one()


async def create(session: AsyncSession, household_id: int, body: dict) -> Chore:
    """
    Create one chore, for whichever surface asked.

    **`group` and `series` default to the row's own id, and that is not
    cosmetic.** The client's serialiser drops a chore with nulls there, so a row
    missing them is stored, served with a correct ETag, fetched by the device
    and then silently never rendered. That is exactly what a second, hand-rolled
    create did in production (2026-08-09), and why this function exists.
    """
    if not (body.get("summary") or "").strip():
        raise ChoreError("Summary is required.")

    # Up For Grabs is the absence of an owner, so it is the one create that must
    # not demand one (#158). The device says the same thing by omitting the
    # category, and its form bodies send the key with an empty value — which is
    # why blank counts as absent here, exactly as it does on update.
    if unassigned(body):
        category_id = None
    else:
        category_id = (await owned_category(
            session, household_id, body.get("category_id"))).id

    chore = Chore(household_id=household_id, category_id=category_id, summary="")
    apply_fields(chore, {**body, "category_id": category_id})
    if "position" not in body:
        chore.position = await next_position(session, household_id)
    session.add(chore)
    await session.flush()
    # The capture shows a standalone chore whose group and series are its own id.
    chore.group = chore.group or str(chore.id)
    chore.series = chore.series or str(chore.id)
    await session.commit()
    return chore


async def create_many(session: AsyncSession, household_id: int, body: dict,
                      category_ids: list) -> tuple[list[Chore], str]:
    """
    Assign one chore to N profiles.

    That's N rows — each profile ticks off their own — sharing a ``group`` so
    the client can still edit or delete the assignment as one thing.
    """
    if not (body.get("summary") or "").strip():
        raise ChoreError("Summary is required.")
    if not category_ids:
        # Nobody named is not a malformed request -- it is Up For Grabs (#238).
        # The panel posts here whether or not a profile is picked, so refusing
        # made "add a chore and assign it to no one" fail outright, which is the
        # ordinary way to add a household chore.
        #
        # Delegated rather than reimplemented: `create` already resolves this
        # through `unassigned()`, and #158's rule -- that `up_for_grabs` and a
        # null `category_id` are one fact -- is enforced there. A second place
        # that builds an unowned chore is a second place for them to disagree.
        if not unassigned(body):
            # A profile *was* named and still nothing reached us: the id was
            # blank or unusable, and silently making it nobody's would hide it.
            raise ChoreError("category_ids is required.")
        chore = await create(session, household_id, body)
        return [chore], chore.group

    categories = [await owned_category(session, household_id, cid)
                  for cid in category_ids]
    base = await next_position(session, household_id)

    created: list[Chore] = []
    for category in categories:
        chore = Chore(household_id=household_id, category_id=category.id,
                      summary="", position=base)
        apply_fields(chore, body)
        chore.position = body.get("position", base)
        session.add(chore)
        created.append(chore)
    await session.flush()

    group = str(created[0].id)
    for chore in created:
        chore.group = group
        chore.series = chore.series or str(chore.id)
    await session.commit()
    return created, group


async def set_status(chore: Chore, status: str, session: AsyncSession,
                     now: dt.datetime) -> None:
    """
    Completion is a ledger event, not a flag.

    Crossing into ``completed`` stamps ``completed_at`` and writes a
    ``RewardPoint`` row for the chore's ``star_value``; crossing back out writes
    the compensating negative row rather than deleting history.

    **Points need somebody to credit.** ``reward_points.category_id`` is NOT
    NULL, so an owner-less chore with a star value used to take this straight
    into an ``IntegrityError`` and a 500 — which is what every starred Up For
    Grabs chore did when ticked from the panel (#217). Callers claim the chore
    first; if none did, the tick still lands and only the ledger row is skipped.
    Losing a point nobody can be credited with beats refusing the tick.
    """
    previous = chore.status
    if status == previous:
        return
    chore.status = status
    # A ledger row needs both a value and a recipient.
    scores = bool(chore.star_value) and chore.category_id is not None
    if status == "completed":
        chore.completed_at = now
        if scores:
            session.add(RewardPoint(
                household_id=chore.household_id,
                category_id=chore.category_id,
                delta=chore.star_value,
                reason=f"Completed: {chore.summary}",
                chore_id=chore.id,
            ))
    else:
        chore.completed_at = None
        if previous == "completed" and scores:
            session.add(RewardPoint(
                household_id=chore.household_id,
                category_id=chore.category_id,
                delta=-chore.star_value,
                reason=f"Un-completed: {chore.summary}",
                chore_id=chore.id,
            ))


# ---- deletion ---------------------------------------------------------------

#: What a delete can be asked to reach: this row alone, the whole multi-profile
#: assignment, or the whole recurring definition.
SCOPES = ("one", "group", "series")


async def purge(session: AsyncSession, chores: list[Chore]) -> int:
    """Detach the reward ledger before deleting — history outlives the chore."""
    ids = [c.id for c in chores]
    if not ids:
        return 0
    for point in (await session.execute(
        select(RewardPoint).where(RewardPoint.chore_id.in_(ids))
    )).scalars().all():
        point.chore_id = None
    for chore in chores:
        await session.delete(chore)
    return len(chores)


async def scope_targets(session: AsyncSession, household_id: int, chore: Chore,
                        scope: str) -> list[Chore]:
    """The rows a `scope` names, starting from one of them."""
    if scope not in SCOPES:
        raise ChoreError(f"Unknown scope {scope!r}; expected one of "
                         f"{', '.join(SCOPES)}.")
    column = {"group": Chore.group, "series": Chore.series}.get(scope)
    key = {"group": chore.group, "series": chore.series}.get(scope)
    if column is None or not key:
        return [chore]
    return list((await session.execute(
        select(Chore).where(Chore.household_id == household_id, column == key)
    )).scalars().all())


async def delete_chore(session: AsyncSession, household_id: int, cid: str,
                       scope: str = "one") -> int:
    """
    Delete a chore, or the group/series it belongs to.

    Deleting a *generated* occurrence keeps the series intact: it materialises
    the occurrence as `skipped`, which the expander then hides — the RFC 5545
    EXDATE effect without rewriting the rule. That is why the generated case
    cannot simply delete a row: there is no row to delete.
    """
    generated = not str(cid).isdigit()
    chore = await resolve(session, household_id, str(cid))

    if generated and scope == "one":
        chore.status = "skipped"
        await session.commit()
        return 1

    count = await purge(session, await scope_targets(session, household_id,
                                                     chore, scope))
    await session.commit()
    return count


async def destroy_many(session: AsyncSession, household_id: int,
                       ids: Optional[list] = None, group: Optional[str] = None,
                       series: Optional[str] = None) -> int:
    """Bulk delete by ids, or by `group`/`series`, without double-counting."""
    targets: list[Chore] = []
    seen: set[int] = set()

    for cid in ids or []:
        chore = await resolve(session, household_id, str(cid))
        if chore.id not in seen:
            seen.add(chore.id)
            targets.append(chore)
    for column, key in ((Chore.group, group), (Chore.series, series)):
        if not key:
            continue
        for chore in (await session.execute(
            select(Chore).where(Chore.household_id == household_id,
                                column == str(key))
        )).scalars().all():
            if chore.id not in seen:
                seen.add(chore.id)
                targets.append(chore)

    count = await purge(session, targets)
    await session.commit()
    return count


def status_from(body: dict) -> Optional[str]:
    """
    The status a write is asking for, or `None` if it did not say.

    Spelling is normalised through `STATUS_SYNONYMS` first (#79) — the device
    says `complete` where we store `completed`, and rejecting that made every
    tap on the panel a 422 while the web app, which sends our spelling, worked
    fine.
    """
    if "status" in body:
        raw = str(body["status"]).strip().lower()
        status = STATUS_SYNONYMS.get(raw, raw)
        if status not in STATUSES:
            raise ChoreError(f"Unknown status {body['status']!r}.")
        return status
    if "completed" in body:
        return "completed" if body["completed"] else "pending"
    return None
