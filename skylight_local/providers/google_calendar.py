"""
Google Calendar API v3 -> our model.

This is the *pure* half of Google sync: turning an `events.list` page into
`ParsedEvent`s and tracking the sync token. It does no network I/O and knows
nothing about OAuth — credentials and the HTTP client belong to the account
linking work, and the polling loop to the scheduler. Everything here is
testable against a recorded JSON page.

Three decisions drive the whole module.

**`singleEvents=false`.** We ask Google for the *unexpanded* series: the master
carries its `recurrence` array and overrides arrive separately with
`recurringEventId` + `originalStartTime`. That maps straight onto our
`rrule` / `master_id` / `recurrence_id` columns. Letting Google pre-expand would
throw away the structure `routers/calendar_events.py` is built on, and would
turn one row into hundreds.

**A delta is not a document.** `ingest.sync_source_calendar` deletes any row
whose key is missing from the feed, which is right for a whole ICS file and
catastrophic for an incremental page: three changed events do not mean the
calendar now holds three events. So this module never infers deletions from
absence — a deletion has to be stated, as `status: "cancelled"`. See
`GooglePage.deletions`.

**Recurrence goes through `ingest`'s normalisation, not around it.** Google
hands back real RFC 5545 lines, and the consumer expands them with
`ignoretz=True`, which *discards* a timezone rather than converting it. So a
UTC `UNTIL` or `EXDATE` has to be restated as wall clock in the event's own
zone or occurrences silently vanish. `_rewrite_until` and `_date_lines` already
do exactly that and carry the reasoning; they are reused deliberately.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from ..ingest import (ParsedEvent, SyncResult, _date_lines, _epoch,
                      _rewrite_until, _zone, drop_event, existing_by_key,
                      upsert_events)
from ..models import SourceCalendar
from .base import ProviderPage, SyncTokenExpired  # noqa: F401  (re-exported)

#: Google's event statuses. `cancelled` is a deletion in a delta; the other two
#: are both "this event exists", and we keep upstream's own vocabulary rather
#: than inventing one -- `ingest._STATUS` maps the ICS spellings the same way.
STATUS_CANCELLED = "cancelled"

#: One `events.list` response, normalised. The shape turned out to be nothing to
#: do with Google -- every provider's delta says the same things -- so it lives
#: in `base` and this is the name the Google code and its tests already use.
GooglePage = ProviderPage


def _parse_point(point: dict, fallback_tz: str) -> tuple[dt.datetime, bool, str]:
    """
    A Google `start`/`end` object -> (aware UTC instant, all_day, tz name).

    Google gives either `date` (whole day, RFC 5545 DATE semantics, end
    exclusive) or `dateTime` (RFC 3339, always carrying an offset) usually
    alongside a `timeZone`.

    All-day events anchor at **UTC midnight**, not local midnight. That is not a
    stylistic choice: the device reads an all-day event by its UTC date and
    ignores both its own timezone and the event's, so local midnight renders it
    on the wrong day for half the year. Measured on real hardware -- see
    `calendar_events.expansion_zone` and issue #25.
    """
    tz_name = point.get("timeZone") or fallback_tz

    if point.get("date"):
        day = dt.date.fromisoformat(point["date"])
        return (dt.datetime.combine(day, dt.time.min, tzinfo=dt.timezone.utc),
                True, tz_name)

    raw = point.get("dateTime")
    if not raw:
        raise ValueError("start/end has neither `date` nor `dateTime`")
    # fromisoformat handles the trailing Z only from 3.11; normalise it.
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    moment = dt.datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        # Shouldn't happen -- RFC 3339 requires an offset -- but a naive value
        # read as UTC is a smaller error than raising and dropping the event.
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return moment.astimezone(dt.timezone.utc), False, tz_name


def _recurrence_text(lines: list[str], event_tz: dt.tzinfo) -> Optional[str]:
    """
    Google's `recurrence` array -> the newline-joined set we store.

    Passed through `ingest`'s helpers rather than stored verbatim: the consumer
    expands with `ignoretz=True`, so a UTC `UNTIL` or `EXDATE` must be restated
    as wall clock in the event's zone. Both helpers carry the full argument for
    why this is not a no-op.
    """
    out: list[str] = []
    has_rule = False
    for line in lines or []:
        name, _, value = line.partition(":")
        name = name.split(";", 1)[0].strip().upper()
        if name in ("RRULE", "EXRULE"):
            has_rule = True
            out.append(f"{name}:" + (_rewrite_until(value, event_tz)
                                     if name == "RRULE" else value))
        elif name in ("EXDATE", "RDATE"):
            params = {}
            for part in line.partition(":")[0].split(";")[1:]:
                k, _, v = part.partition("=")
                params[k.strip().upper()] = v.strip()
            value_tz = _zone(params.get("TZID")) or event_tz
            out.extend(_date_lines(name, value, value_tz, event_tz))
    # Exclusions with no rule would make `rrulestr` yield an empty set and the
    # event would vanish -- same guard as the ICS path.
    return "\n".join(out) if has_rule else None


def normalise_event(item: dict, *, default_tz: str = "UTC") -> Optional[ParsedEvent]:
    """
    One Google event resource -> `ParsedEvent`, or None if it carries no times.

    Returns None for entries we cannot place on a calendar (no `start`), which
    happens for cancelled *instances* in a delta -- those are surfaced through
    `GooglePage.deletions` instead, where the caller can act on them.
    """
    if not item.get("start"):
        return None

    try:
        starts_at, all_day, tz_name = _parse_point(item["start"], default_tz)
    except ValueError:
        return None

    ends_at = None
    if item.get("end"):
        try:
            ends_at, _, _ = _parse_point(item["end"], tz_name)
        except ValueError:
            ends_at = None

    event_tz = _zone(tz_name) or dt.timezone.utc

    recurrence_id = None
    if item.get("originalStartTime"):
        try:
            recurrence_id, _, _ = _parse_point(item["originalStartTime"], tz_name)
        except ValueError:
            recurrence_id = None

    # An override shares its master's iCalUID, which is exactly what our
    # (uid, recurrence_id) key expects -- the pair identifies the instance.
    uid = item.get("iCalUID") or item.get("id") or ""

    status = "cancelled" if item.get("status") == STATUS_CANCELLED else "approved"

    return ParsedEvent(
        uid=str(uid)[:255],
        summary=(item.get("summary") or "(no title)")[:512],
        description=item.get("description") or None,
        location=(item.get("location") or None),
        starts_at=starts_at,
        ends_at=ends_at,
        all_day=all_day,
        timezone=tz_name,
        rrule=_recurrence_text(item.get("recurrence") or [], event_tz),
        status=status,
        recurrence_id=recurrence_id,
    )


def parse_events_page(payload: dict, *, default_tz: str = "UTC") -> GooglePage:
    """
    An `events.list` response -> `GooglePage`.

    Cancelled entries become `deletions` rather than events. In a full sync
    Google omits them entirely; in a delta they are how a removal is
    communicated, and they may carry nothing but `id`, `status` and
    `recurringEventId` -- so a deletion is keyed without needing a parseable
    start.
    """
    page = GooglePage(
        next_sync_token=payload.get("nextSyncToken"),
        next_page_token=payload.get("nextPageToken"),
    )

    for item in payload.get("items") or []:
        if item.get("status") == STATUS_CANCELLED:
            recurrence_id = None
            if item.get("originalStartTime"):
                try:
                    recurrence_id, _, _ = _parse_point(
                        item["originalStartTime"],
                        (item.get("originalStartTime") or {}).get("timeZone")
                        or default_tz)
                except ValueError:
                    recurrence_id = None
            uid = item.get("iCalUID") or item.get("id")
            if uid:
                page.deletions.append((str(uid)[:255], recurrence_id))
            continue

        event = normalise_event(item, default_tz=default_tz)
        if event is not None:
            page.events.append(event)

    return page


async def apply_page(source: SourceCalendar, page: GooglePage,
                     session: AsyncSession, *,
                     full_sync: bool = False,
                     protect: Optional[set] = None,
                     now: Optional[dt.datetime] = None) -> SyncResult:
    """
    Persist one normalised page against `source`.

    **This is the delete-safe half, and the reason it is not
    `ingest.sync_source_calendar`.** That function ends by removing every row
    whose key is absent from what it just parsed -- correct for a whole ICS
    document, which asserts the complete state of the calendar. An incremental
    page asserts nothing of the kind: it says "these things changed", and a page
    holding three events does not mean the calendar now holds three. Running the
    ICS reconcile over a delta would delete the household's entire calendar on
    the first quiet poll. So absence is never a deletion here.

    `full_sync=True` restores the document semantics -- for a first sync, or a
    resync after `SyncTokenExpired` -- where Google *is* enumerating everything
    and absence does mean gone. Even then the caller must have paged all the way
    through first: a partial enumeration would prune everything after page one.

    `protect` is a set of `(uid, recurrence_id_epoch)` keys that a full sync may
    not prune. It exists for one case and it is not hypothetical: an event
    created here and not yet pushed upstream is, correctly, absent from the
    provider's enumeration -- so without this, the two-way write queue would be
    emptied by the very sync that ran while it was waiting.
    """
    result = SyncResult()

    before = await existing_by_key(source, session) if full_sync else {}
    seen = await upsert_events(source, page.events, session, result)

    # Stated deletions: Google marks a removed event (or a removed single
    # occurrence) `status: "cancelled"` in the delta. This is the ONLY deletion
    # signal we honour on an incremental page.
    by_key = await existing_by_key(source, session)
    for uid, recurrence_id in page.deletions:
        row = by_key.get((uid, _epoch(recurrence_id)))
        if row is not None:
            await drop_event(row, session)
            result.deleted += 1

    if full_sync:
        # Now -- and only now -- absence is authoritative.
        keep = protect or set()
        for key, row in before.items():
            if key not in seen and key not in keep and key in by_key:
                await drop_event(row, session)
                result.deleted += 1

    await session.flush()
    source.last_synced_at = now or dt.datetime.now(dt.timezone.utc)
    return result
