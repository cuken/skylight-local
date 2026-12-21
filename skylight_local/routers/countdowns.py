"""
Countdowns — the "N days until X" strip on the calendar.

A countdown is not its own entity: it is a *view* over calendar events that
carry `countdown_enabled`. Everything about the payload therefore comes from
the events router — the same recurrence expansion, the same instance ids, the
same `calendar_event` serialiser — with one computed attribute layered on top.

Two things are worth knowing before reading further:

* **The populated response shape is unverified.** The only capture of
  `GET /hq/calendar_events/countdowns` was taken from a household with no
  countdowns configured, so `data` was `[]`. We emit `calendar_event`
  resources plus a `days_remaining` attribute because that's the smallest
  guess consistent with the empty envelope (`data` + `included`, no `meta`);
  it is a guess all the same.

* **`days_remaining` is a calendar-day difference, not a duration.** It is
  `event_date - today` where both dates are read in the target timezone, so an
  event at 00:30 tomorrow is 1 day away even though it is barely 8 hours
  off, and a countdown that spans a DST change doesn't drift by an hour into
  the wrong day. Subtracting UTC instants and taking `.days` gets both cases
  wrong.

All-day events get their date from UTC rather than the viewer's zone — see
`_event_date`. The capture contains no all-day events at all (all 27 are
`all_day: false`), so this was guessed once and got it wrong; it is now
measured against the real device. See `calendar_events.expansion_zone`.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from dateutil.relativedelta import relativedelta
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import current_frame
from ..db import get_session
from ..jsonapi import document
from ..models import CalendarEvent, Frame, Household
# Countdowns are a projection of the events endpoint, so they reuse its
# expansion and serialisation rather than growing a second copy that drifts.
# These names were promoted to public in `calendar_events` for this — see the
# "Shared surface" note in its docstring.
# The HTTP-shaped pieces still come from the events router — they are the same
# envelope, and countdowns are a projection of that endpoint. The domain comes
# from the service, so there is one expander rather than one per surface.
from .calendar_events import (
    DEFAULT_WINDOW_DAYS,
    apply_to,
    included_categories,
    instance_resource,
    parse_body,
    resolve_event,
    single_document,
)
from ..services.calendar import (
    aware,
    category_ids_for,
    countdown_date as svc_countdown_date,
    days_remaining as svc_days_remaining,
    ensure_override,
    epoch,
    occurrences,
    zone_for,
)
from ..http_cache import conditional
from ..reqbody import parse_body

router = APIRouter(prefix="/hq")

#: `Frame.show_countdowns` (Settings → Calendar → "Show countdowns"). The
#: captured values are `always`, `3_months` and `1_month`; the latter two hide
#: a countdown until it comes within that horizon. Months, not fixed day
#: counts — "3 months prior" to 30 June is 30 March, not 92 days earlier.
SHOW_COUNTDOWN_HORIZONS: dict[str, relativedelta] = {
    "3_months": relativedelta(months=3),
    "1_month": relativedelta(months=1),
}

_TRUE = {"1", "true", "t", "yes", "y", "on"}
_FALSE = {"0", "false", "f", "no", "n", "off"}


# ---- day arithmetic ---------------------------------------------------------

#: The day arithmetic moved to `services/calendar.py` under #50 so the browser
#: counts days the same way the panel does. These are the only bindings.
_days_remaining = svc_days_remaining


_event_date = svc_countdown_date


def countdown_timezone(frame: Frame, household: Optional[Household],
                       requested: Optional[str]) -> Optional[str]:
    """
    Which timezone the day arithmetic is done in.

    The household's wins, then the frame's, and the client's query parameter
    only as a last resort. That order looks backwards, and #38 is why.

    The app sends its *own cached* timezone on this request, and that cache can
    be wrong: a frame minted before activation seeded the column fell back to
    the client default of `America/Los_Angeles` and kept it through a settings
    write, an app restart and two device reboots. It also pushes that value back
    on every `PUT /settings`, so the frame's own column gets overwritten by it.

    The household's timezone is the one value the device never writes, so it is
    the only one here we can trust. Honouring the query parameter lets a stale
    client cache decide where the day boundary falls, and "days remaining" goes
    off by one near midnight — for a number whose entire job is to be that one.
    """
    return ((household.timezone if household else None)
            or frame.timezone
            or requested)


# ---- GET /hq/calendar_events/countdowns -------------------------------------

@router.get("/calendar_events/countdowns")
async def list_countdowns(
    request: Request,
    include: Optional[str] = Query(default=None),
    timezone: Optional[str] = Query(default=None),
    frame: Frame = Depends(current_frame),
    session: AsyncSession = Depends(get_session),
):
    """
    Every countdown-enabled event that is still ahead of us, soonest first.

    A recurring series contributes exactly one entry — its next occurrence —
    because a countdown to "every Monday" is a countdown to the coming Monday.
    Conditional: an unchanged result answers `304`.
    """
    household = await session.get(Household, frame.household_id)
    default_tz = countdown_timezone(frame, household, timezone)
    zone = zone_for(default_tz)

    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(zone).date()
    # An unrecognised setting shows everything rather than silently hiding the
    # user's countdowns.
    horizon_delta = SHOW_COUNTDOWN_HORIZONS.get(frame.show_countdowns or "always")
    horizon_days = (_days_remaining(today + horizon_delta, today)
                    if horizon_delta is not None else None)

    # Expansion starts at local midnight, not `now`: an event at 09:00 today is
    # still today's countdown at 17:00.
    day_start = dt.datetime.combine(today, dt.time.min, tzinfo=zone) \
        .astimezone(dt.timezone.utc)
    scan_end = now + dt.timedelta(days=DEFAULT_WINDOW_DAYS)

    rows = (await session.execute(
        select(CalendarEvent)
        .where(CalendarEvent.household_id == frame.household_id)
        .order_by(CalendarEvent.starts_at, CalendarEvent.id)
    )).scalars().all()

    masters = {ev.id: ev for ev in rows if ev.master_id is None}
    overrides = [ev for ev in rows if ev.master_id is not None]
    cats = await category_ids_for([ev.id for ev in rows], session)

    # One entry per series. An override carries its own flag (toggling the
    # countdown on a single occurrence detaches it), so it competes with the
    # series for that series' slot — and it suppresses the occurrence it
    # replaced whether or not its own flag is set.
    replaced = {(ov.master_id, epoch(ov.recurrence_id))
                for ov in overrides if ov.recurrence_id is not None}
    best: dict[int, tuple] = {}

    def offer(master: CalendarEvent, row: CalendarEvent,
              occurrence: Optional[dt.datetime], start: dt.datetime,
              ends_at: Optional[dt.datetime]) -> None:
        days = _days_remaining(_event_date(start, row, zone), today)
        if days < 0:                                   # already been and gone
            return
        if horizon_days is not None and days > horizon_days:
            return                                     # outside the show window
        current = best.get(master.id)
        if current is None or (days, start) < (current[0], current[1]):
            best[master.id] = (days, start, master, row, occurrence, ends_at)

    for ov in overrides:
        master = masters.get(ov.master_id)
        if master is None or ov.recurrence_id is None or not ov.countdown_enabled:
            continue
        offer(master, ov, aware(ov.recurrence_id),
              aware(ov.starts_at), aware(ov.ends_at))

    for master in masters.values():
        if not master.countdown_enabled:
            continue
        base_start = aware(master.starts_at)
        base_end = aware(master.ends_at)
        if not master.rrule:
            # No window at all for one-offs: under `always`, a trip 18 months
            # out is exactly the sort of thing people put a countdown on.
            offer(master, master, None, base_start, base_end)
            continue
        duration = (base_end - base_start) if base_end and base_end > base_start \
            else dt.timedelta(0)
        for occ in occurrences(master, day_start, scan_end, default_tz):
            if (master.id, epoch(occ)) in replaced:
                continue
            date_ = _event_date(occ, master, zone)
            if _days_remaining(date_, today) < 0:
                continue                               # a long event still running
            # First occurrence that isn't in the past *is* the countdown; if it
            # falls outside the show window, no later one can be closer.
            offer(master, master, occ, occ, (occ + duration) if base_end else None)
            break

    data = []
    for days, start, master, row, occurrence, ends_at in sorted(
            best.values(), key=lambda c: (c[0], c[1], c[3].id)):
        item = instance_resource(master, row, occurrence, start, ends_at, cats)
        # The only attribute we add to the captured `calendar_event` block.
        item["attributes"]["days_remaining"] = days
        data.append(item)

    # `include` is honoured in the one direction we can be sure about: asking
    # for something that isn't categories means we don't side-load categories.
    # Absent (the capture sends it empty) we behave like the events endpoint
    # and side-load them anyway rather than starve the client of colours.
    wanted = {t.strip() for t in (include or "").split(",") if t.strip()}
    if wanted and "categories" not in wanted:
        included: list[dict] = []
    else:
        used = {int(c["id"]) for item in data
                for c in item["relationships"]["categories"]["data"]}
        included = await included_categories(used, frame, session)

    return conditional(document(data, included=included), request)


# ---- PATCH /hq/calendar_events/{id}/countdown -------------------------------

def _requested_flag(body: dict, current: bool) -> bool:
    """
    Explicit value wins; a bodyless PATCH flips the flag.

    `countdown_enabled` is the attribute name the client's own
    `CalendarEvent.Attributes` serialiser uses, so that spelling is canonical;
    `enabled`/`countdown` are accepted as conveniences.
    """
    for key in ("countdown_enabled", "enabled", "countdown"):
        if key in body and body[key] is not None:
            value = body[key]
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return bool(value)
            text = str(value).strip().lower()
            if text in _TRUE:
                return True
            if text in _FALSE:
                return False
            raise HTTPException(422, detail={
                "errors": [f"`{key}` must be a boolean, got {value!r}."]})
    return not current


@router.patch("/calendar_events/{event_id}/countdown")
@router.put("/calendar_events/{event_id}/countdown")
async def set_countdown(event_id: str, request: Request,
                        frame: Frame = Depends(current_frame),
                        session: AsyncSession = Depends(get_session)):
    """
    Turn a countdown on or off.

    It lives here rather than in the events router because the whole feature —
    the flag, the window and the view — reads as one unit, and `PATCH
    /hq/calendar_events/{id}` can already set `countdown_enabled` for anyone
    who prefers the general path. Series/instance semantics are the events
    router's: a bare id means the series, an instance id means that occurrence
    (which detaches it into an override), and `apply_to` overrides both.
    """
    master, occurrence = await resolve_event(event_id, frame, session)
    body = await parse_body(request)
    scope = apply_to(body, request, occurrence)

    target = master
    if scope == "single" and master.rrule and occurrence is not None:
        target = await ensure_override(master, occurrence, session)

    target.countdown_enabled = _requested_flag(body, target.countdown_enabled)
    await session.commit()
    await session.refresh(target)
    return await single_document(master, target, occurrence, frame, session)
