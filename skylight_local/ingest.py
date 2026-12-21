"""
External calendar ingest — fetch an iCalendar feed and fold it into
`calendar_events`.

Two decisions shape everything here:

* **`routers/calendar_events.py` is the consumer, and it is not changing.** It
  expands a series with
  `rrulestr(ev.rrule, dtstart=<naive local start>, forceset=True, ignoretz=True)`,
  and it writes its own exclusions as `EXDATE:%Y%m%dT%H%M%S` in the event's
  timezone. `ignoretz` means dateutil throws the tz away rather than converting
  it, so a `UNTIL=…Z` or a UTC `EXDATE` coming off the wire would be compared
  against *local* occurrence times and silently land on the wrong instant. So
  the parser normalises the whole recurrence set to naive wall-clock in the
  event's own timezone before storing it — same footing as the DTSTART we store,
  and byte-identical in shape to the EXDATE lines the delete path appends.

* **Stdlib only.** RFC 5545 unfolding plus `NAME;PARAM=VAL:VALUE` is a few dozen
  lines; `icalendar`/`vobject` would be a new dependency for no new capability.
  `dateutil` is already a dependency and does the recurrence work.

Timezone resolution for a VEVENT, most specific first: the `TZID` parameter on
DTSTART, then the calendar-level `X-WR-TIMEZONE`, then the frame/household
timezone, then UTC.

All-day events are anchored at **UTC** midnight — a DATE value keeps its digits
and becomes `00:00Z` on the same date. This is **inferred, not captured**: every
`calendar_event` in `reference/` is `all_day: false`, so there is no observed
all-day event to copy. The device reads an all-day event by its UTC date, so
`01:00Z` on the 30th renders as the 29th in New York; converting a DATE from a
local zone would smear it across two days and land on the wrong one entirely
east of Greenwich. This is #25, and
`test_all_day_series_holds_utc_midnight_across_a_dst_boundary` holds it.

(This paragraph said the opposite — *local* midnight — until #63, while the code
below and the #25 test had said UTC since they were written. A comment that
contradicts its own code is worse than none, since the next person believes it.)

(An earlier revision of this file justified the same behaviour by pointing at
`starts_at: "2026-08-03T04:00:00.000Z"` in the capture as a stored all-day
event. That was wrong: the resource carrying it is `all_day: false` with a
one-hour `ends_at` — a timed event that merely starts at midnight EDT. The
behaviour stands; the citation never did.)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional
from zoneinfo import ZoneInfo

import pathlib

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import CalendarEvent, EventCategory, SourceCalendar

#: Providers we accept on `POST /hq/source_calendars`. `google`, `icloud`,
#: `outlook` and `teamsnap` are the four the client's own account UI offers
#: (`CalendarsResponse.CalendarData.Attributes.provider`); `webcal`, `ics` and
#: `caldav` are ours, for a plain feed URL.
PROVIDERS = ("webcal", "ics", "caldav", "google", "icloud", "outlook",
             "teamsnap", "holidays")

#: Providers whose sync we implement by fetching `url` and parsing iCalendar.
#: Everything else needs an OAuth token exchange we don't have — but any of them
#: may still carry a secret .ics URL, so the check is on the URL, not the name.
FETCH_SCHEMES = ("http://", "https://", "webcal://", "webcals://")

MAX_FEED_BYTES = 8 * 1024 * 1024


class IcsError(ValueError):
    """The feed isn't iCalendar we can use. Surfaces as 422."""


class FetchError(RuntimeError):
    """The feed couldn't be retrieved. Surfaces as 502."""


# ---- fetching ---------------------------------------------------------------

Fetcher = Callable[[str], Awaitable[str]]


def normalise_url(url: str) -> str:
    """`webcal://` is just `https://` with a scheme that opens a calendar app."""
    raw = (url or "").strip()
    if raw.lower().startswith("webcal://"):
        return "https://" + raw[len("webcal://"):]
    if raw.lower().startswith("webcals://"):
        return "https://" + raw[len("webcals://"):]
    return raw


#: The bundled US holiday calendar (#63). A `Fetcher` like any other, which is
#: the point: a holidays source is a `source_calendar` and inherits
#: categorisation, the profile colour, the scheduler and deletion. Only where
#: the iCalendar comes from differs, and `Fetcher` is the seam that already
#: exists for exactly this — it is injected in tests today.
#:
#: Resolved relative to the source tree, which is right for a checkout or an
#: editable install. A non-editable install (the Docker image) has no `data/`
#: beside the package, so set `SKYLIGHT_HOLIDAYS_FILE` to wherever the image
#: copies `data/us_holidays.ics`.
HOLIDAYS_PATH = pathlib.Path(os.environ.get(
    "SKYLIGHT_HOLIDAYS_FILE",
    str(pathlib.Path(__file__).resolve().parent.parent / "data" / "us_holidays.ics")))


async def fetch_bundled_holidays(url: str = "") -> str:
    """Read the committed ICS. No network, no feed to go away, no rate limit."""
    try:
        return HOLIDAYS_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        raise FetchError(
            f"the bundled holiday calendar is missing: {exc}. Regenerate it "
            f"with tools/generate_holidays.py") from exc


#: Providers whose iCalendar ships with us rather than arriving over the wire.
BUNDLED_PROVIDERS = ("holidays",)


def is_bundled(source) -> bool:
    """True when this source needs no URL because we carry its calendar."""
    return getattr(source, "provider", None) in BUNDLED_PROVIDERS


def fetcher_for(source) -> Fetcher:
    """Which fetcher a source uses. Named providers first, then the URL."""
    if is_bundled(source):
        return fetch_bundled_holidays
    return fetch_ics


async def fetch_ics(url: str) -> str:
    """Default fetcher. Tests override the dependency rather than calling this."""
    target = normalise_url(url)
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            response = await client.get(
                target, headers={"Accept": "text/calendar, text/plain;q=0.8, */*;q=0.5"})
    except httpx.HTTPError as exc:
        raise FetchError(f"could not reach {target}: {exc}") from exc
    if response.status_code >= 400:
        raise FetchError(f"{target} returned HTTP {response.status_code}")
    if len(response.content) > MAX_FEED_BYTES:
        raise FetchError(f"{target} returned more than {MAX_FEED_BYTES} bytes")
    return response.text


# ---- iCalendar parsing ------------------------------------------------------

def _unfold(text: str) -> list[str]:
    """RFC 5545 §3.1: a line beginning with a space or tab continues the last."""
    out: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and out:
            out[-1] += raw[1:]
        else:
            out.append(raw)
    return [ln for ln in out if ln.strip()]


def _split_params(blob: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for chunk in blob.split(";"):
        if not chunk:
            continue
        key, _, value = chunk.partition("=")
        params[key.strip().upper()] = value.strip().strip('"')
    return params


def _content_line(line: str) -> Optional[tuple[str, dict[str, str], str]]:
    """
    `NAME;PARAM=VALUE;PARAM="quoted:colon":VALUE`.

    Split by hand rather than by regex: a parameter value may be quoted and may
    contain the `:` that would otherwise end the name/params section, which is
    exactly how `TZID="America/New_York"` and `ALTREP="http://…"` arrive.
    """
    quoted = False
    for index, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif char == ":" and not quoted:
            head, value = line[:index], line[index + 1:]
            name, _, params = head.partition(";")
            name = name.strip().upper()
            if not name:
                return None
            return name, _split_params(params), value
    return None


def _untext(value: str) -> str:
    """Undo TEXT escaping (RFC 5545 §3.3.11)."""
    out: list[str] = []
    i = 0
    while i < len(value):
        char = value[i]
        if char == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append({"n": "\n", "N": "\n"}.get(nxt, nxt))
            i += 2
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _zone(name: Optional[str]) -> Optional[dt.tzinfo]:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except Exception:
        return None


_DT_FORMATS = ("%Y%m%dT%H%M%S", "%Y%m%d")


def _parse_value_dt(raw: str) -> tuple[dt.datetime, bool, bool]:
    """
    One DATE or DATE-TIME value.

    Returns `(naive datetime, is_date_only, was_utc)`. The `Z` suffix is stripped
    and reported rather than applied, because what the caller does with it
    depends on the event's timezone.
    """
    text = raw.strip()
    utc = text.endswith(("Z", "z"))
    if utc:
        text = text[:-1]
    for fmt in _DT_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt), fmt == "%Y%m%d", utc
        except ValueError:
            continue
    raise IcsError(f"unparseable date value: {raw!r}")


_DURATION = re.compile(
    r"^(?P<sign>[+-])?P(?:(?P<weeks>\d+)W)?(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$")


def _parse_duration(raw: str) -> dt.timedelta:
    match = _DURATION.match(raw.strip().upper())
    if not match or raw.strip().upper() in ("P", "PT"):
        raise IcsError(f"unparseable DURATION: {raw!r}")
    parts = {k: int(v) for k, v in match.groupdict().items()
             if k != "sign" and v is not None}
    delta = dt.timedelta(weeks=parts.get("weeks", 0), days=parts.get("days", 0),
                         hours=parts.get("hours", 0), minutes=parts.get("minutes", 0),
                         seconds=parts.get("seconds", 0))
    return -delta if match.group("sign") == "-" else delta


@dataclass
class ParsedEvent:
    """One VEVENT, already mapped onto `CalendarEvent`'s columns."""
    uid: str
    summary: str
    starts_at: dt.datetime                   # aware, UTC
    description: Optional[str] = None
    location: Optional[str] = None
    ends_at: Optional[dt.datetime] = None    # aware, UTC; exclusive for all-day
    all_day: bool = False
    timezone: str = "UTC"
    rrule: Optional[str] = None              # full recurrence set, newline joined
    status: str = "approved"
    recurrence_id: Optional[dt.datetime] = None   # aware, UTC; set on overrides


@dataclass
class ParsedCalendar:
    events: list[ParsedEvent] = field(default_factory=list)
    calendar_timezone: Optional[str] = None


#: RFC 5545 STATUS → what the device sees.
#:
#: CONFIRMED (and status-less) → `"approved"`, which is the `CalendarEvent.status`
#: model default as of 4daccd8.
#:
#: Precisely what `reference/API-REFERENCE.md` supports: its `GET /hq/calendar_events`
#: block holds two `calendar_event` resources, both carrying `"approved"` — and
#: they are two expanded instances of the *same* series (one shared
#: `uid`, `from-app-4e32f7…`), so the capture attests one event, not two. The
#: block is also truncated mid-resource. It is consistent with "approved is
#: universal" and too small to establish it on its own.
#:
#: TENTATIVE and CANCELLED appear nowhere in the capture at all. Those two rows
#: are convention — lowercased RFC 5545 names — and nothing more.
_STATUS = {"CONFIRMED": "approved", "TENTATIVE": "tentative", "CANCELLED": "cancelled"}


def _local(naive: dt.datetime, was_utc: bool, tz: dt.tzinfo) -> dt.datetime:
    """A parsed value as naive wall-clock in `tz`."""
    if was_utc:
        return (naive.replace(tzinfo=dt.timezone.utc)
                .astimezone(tz).replace(tzinfo=None))
    return naive


def _rewrite_until(rrule_value: str, tz: dt.tzinfo) -> str:
    """
    Restate a UTC `UNTIL` as naive wall-clock in `tz`.

    DO NOT "simplify" this away as a no-op. It looks redundant — the value is
    already a correct instant — and it is not.

    The consumer, `calendar_events._occurrences`, expands with
    `rrulestr(..., dtstart=<naive local start>, ignoretz=True)`. **`ignoretz`
    discards the timezone rather than converting it**: dateutil parses
    `UNTIL=20260929T235959Z`, drops the `Z`, and keeps the digits `23:59:59`,
    which are then compared against occurrence times expressed in *local* wall
    clock. For America/New_York that shifts the boundary four hours the wrong
    way, and a 21:00 occurrence on the last day silently disappears. dateutil
    can't convert instead, because mixing a naive DTSTART with an aware UNTIL
    raises — which is exactly why the consumer passes `ignoretz` in the first
    place.

    This is not hypothetical. The one recurring series in the
    `GET /hq/calendar_events` capture is `"timezone": "America/New_York"` with
    `"rrule": ["RRULE:FREQ=WEEKLY;INTERVAL=1;UNTIL=20261121T235959Z;WKST=SU;BYDAY=MO"]`
    — a UTC `UNTIL` on a zoned event, i.e. exactly the shape that goes wrong.

    So the conversion has to happen here, before the value is ever stored:
    restate it in the same frame of reference the consumer will read it in.
    A date-only `UNTIL=20260829` and a naive `UNTIL=...` are already in that
    frame and are passed through untouched.
    """
    parts = []
    for piece in rrule_value.split(";"):
        key, _, value = piece.partition("=")
        if key.strip().upper() == "UNTIL" and value:
            try:
                naive, date_only, was_utc = _parse_value_dt(value)
            except IcsError:
                parts.append(piece)
                continue
            if date_only or not was_utc:
                parts.append(piece)
                continue
            # UTC instant → local wall clock, because `ignoretz` on the far end
            # will read whatever digits we store as local ones.
            parts.append("UNTIL=" + _local(naive, True, tz).strftime("%Y%m%dT%H%M%S"))
            continue
        parts.append(piece)
    return ";".join(parts)


def _date_lines(name: str, value: str, value_tz: dt.tzinfo,
                event_tz: dt.tzinfo) -> list[str]:
    """
    EXDATE/RDATE → one line per date, naive wall-clock in the event's timezone.

    Same reason as `_rewrite_until`, and the same warning: this is not a no-op.
    `calendar_events._occurrences` parses the recurrence set with
    `ignoretz=True`, which **discards** a timezone instead of converting it, so
    an `EXDATE:20260904T130000Z` left alone would exclude 13:00 *local* — an
    occurrence that doesn't exist — while the real 09:00 one keeps showing. The
    excluded date has to be stored in the frame of reference the consumer reads.

    The output format (`%Y%m%dT%H%M%S`, one date per line) is deliberately
    byte-identical to what `calendar_events._exdate_line` writes when a user
    deletes a single occurrence, so a feed's exclusions and a user's are
    indistinguishable downstream and the `rrule` array the client receives reads
    the same either way.

    DATE values are never converted — shifting a whole-day exclusion across a
    zone would move it onto the wrong day.
    """
    out = []
    for raw in value.split(","):
        if not raw.strip():
            continue
        naive, date_only, was_utc = _parse_value_dt(raw)
        if date_only:
            wall = naive
        else:
            # → local wall clock; `ignoretz` on the far end reads the digits we
            # store as local ones regardless of what we label them.
            source_tz = dt.timezone.utc if was_utc else value_tz
            wall = naive.replace(tzinfo=source_tz).astimezone(event_tz).replace(tzinfo=None)
        out.append(f"{name}:" + wall.strftime("%Y%m%d" if date_only else "%Y%m%dT%H%M%S"))
    return out


def _synthetic_uid(summary: str, start: str) -> str:
    """
    A UID for a feed that omits one.

    Must be stable across syncs or idempotency breaks, so it's a digest of the
    fields rather than a random token.
    """
    digest = hashlib.sha256(f"{summary}\x00{start}".encode()).hexdigest()[:32]
    return f"ics-{digest}"


def _vevent(lines: list[tuple[str, dict[str, str], str]],
            calendar_tz: Optional[str], default_tz: str) -> ParsedEvent:
    props: dict[str, tuple[dict[str, str], str]] = {}
    exdates: list[tuple[dict[str, str], str]] = []
    rdates: list[tuple[dict[str, str], str]] = []
    rules: list[tuple[str, str]] = []

    for name, params, value in lines:
        if name == "EXDATE":
            exdates.append((params, value))
        elif name == "RDATE":
            rdates.append((params, value))
        elif name in ("RRULE", "EXRULE"):
            rules.append((name, value))
        else:
            props.setdefault(name, (params, value))

    if "DTSTART" not in props:
        raise IcsError("VEVENT without DTSTART")

    start_params, start_value = props["DTSTART"]
    start_naive, start_date_only, start_utc = _parse_value_dt(start_value)
    all_day = start_date_only or start_params.get("VALUE", "").upper() == "DATE"

    tz_name = start_params.get("TZID") or calendar_tz or default_tz or "UTC"
    tz = _zone(tz_name)
    if tz is None:
        # Windows-style TZIDs ("Eastern Standard Time") aren't IANA names. Fall
        # back to the household zone rather than storing a label the consumer
        # can't resolve — `calendar_events._zone` would silently read it as UTC.
        tz_name = default_tz if _zone(default_tz) else "UTC"
        tz = _zone(tz_name) or dt.timezone.utc

    # A floating (no-Z, no-TZID) event is wall-clock in `tz`; a `Z` value is an
    # absolute instant. Either way we store UTC and remember `tz_name`, and the
    # consumer converts back for expansion.
    #
    # An **all-day** event is neither: it is a bare DATE, and the device reads
    # such events by their UTC date (measured on the real client 2026-08-07 --
    # see `calendar_events.expansion_zone`). Anchoring one at local midnight
    # instead puts it at 04:00Z, which still has the right UTC date in the east
    # but smears the event across two days on the device and lands on the wrong
    # one entirely for any zone east of Greenwich. So a DATE keeps its digits
    # and becomes UTC midnight. This is #25.
    if start_utc or all_day:
        start_utc_dt = start_naive.replace(tzinfo=dt.timezone.utc)
    else:
        start_utc_dt = start_naive.replace(tzinfo=tz).astimezone(dt.timezone.utc)

    end_utc_dt: Optional[dt.datetime] = None
    if "DTEND" in props:
        end_params, end_value = props["DTEND"]
        end_naive, _end_date_only, end_was_utc = _parse_value_dt(end_value)
        end_tz = _zone(end_params.get("TZID")) or tz
        # `all_day` anchors both ends at UTC midnight, as above -- a DTEND read
        # in a different zone from its DTSTART would change the event's length.
        end_utc_dt = (end_naive.replace(tzinfo=dt.timezone.utc)
                      if end_was_utc or all_day
                      else end_naive.replace(tzinfo=end_tz).astimezone(dt.timezone.utc))
    elif "DURATION" in props:
        end_utc_dt = start_utc_dt + _parse_duration(props["DURATION"][1])
    elif all_day:
        # RFC 5545 §3.6.1: a DATE-valued DTSTART with no DTEND is one whole day,
        # and DTEND is exclusive. Convention, not capture — see the module
        # docstring; `reference/` has no all-day events to check against.
        end_utc_dt = start_utc_dt + dt.timedelta(days=1)

    recurrence_set: list[str] = []
    for name, value in rules:
        recurrence_set.append(f"{name}:" + (_rewrite_until(value, tz)
                                            if name == "RRULE" else value))
    for params, value in exdates:
        recurrence_set.extend(
            _date_lines("EXDATE", value, _zone(params.get("TZID")) or tz, tz))
    for params, value in rdates:
        recurrence_set.extend(
            _date_lines("RDATE", value, _zone(params.get("TZID")) or tz, tz))
    # Exclusions without a rule would make `rrulestr` produce an empty set and
    # the event would vanish; only keep the set when it actually recurs.
    rrule_text = "\n".join(recurrence_set) if rules else None

    recurrence_id: Optional[dt.datetime] = None
    if "RECURRENCE-ID" in props:
        rid_params, rid_value = props["RECURRENCE-ID"]
        rid_naive, _rid_date_only, rid_utc = _parse_value_dt(rid_value)
        rid_tz = _zone(rid_params.get("TZID")) or tz
        recurrence_id = (rid_naive.replace(tzinfo=dt.timezone.utc) if rid_utc
                         else rid_naive.replace(tzinfo=rid_tz).astimezone(dt.timezone.utc))

    summary = _untext(props.get("SUMMARY", ({}, ""))[1]).strip() or "(no title)"
    uid = props.get("UID", ({}, ""))[1].strip() or _synthetic_uid(summary, start_value)
    raw_status = props.get("STATUS", ({}, ""))[1].strip().upper()

    return ParsedEvent(
        uid=uid[:255],
        summary=summary[:512],
        description=_untext(props.get("DESCRIPTION", ({}, ""))[1]) or None,
        location=(_untext(props.get("LOCATION", ({}, ""))[1]) or None),
        starts_at=start_utc_dt,
        ends_at=end_utc_dt,
        all_day=all_day,
        timezone=tz_name,
        rrule=rrule_text,
        status=_STATUS.get(raw_status, raw_status.lower() or "approved"),
        recurrence_id=recurrence_id,
    )


def parse_ics(text: str, default_tz: str = "UTC") -> ParsedCalendar:
    """
    Parse a VCALENDAR into `ParsedEvent`s.

    Raises `IcsError` — never returns an empty calendar — when the payload isn't
    a complete VCALENDAR. That matters: a truncated download is *syntactically*
    an empty calendar, and treating it as one would delete every imported event
    on the next sync. Requiring the closing `END:VCALENDAR` makes truncation a
    422 instead of a data loss.
    """
    if not text or not text.strip():
        raise IcsError("empty response")
    lines = _unfold(text)
    parsed = [pl for pl in (_content_line(ln) for ln in lines) if pl is not None]
    names = [(name, value.strip().upper()) for name, _p, value in parsed]
    if ("BEGIN", "VCALENDAR") not in names:
        raise IcsError("not an iCalendar document (no BEGIN:VCALENDAR)")
    if ("END", "VCALENDAR") not in names:
        raise IcsError("truncated iCalendar document (no END:VCALENDAR)")

    calendar_tz: Optional[str] = None
    for name, params, value in parsed:
        if name == "X-WR-TIMEZONE" and _zone(value.strip()):
            calendar_tz = value.strip()
            break

    out = ParsedCalendar(calendar_timezone=calendar_tz)
    depth: list[str] = []
    current: Optional[list[tuple[str, dict[str, str], str]]] = None

    for name, params, value in parsed:
        token = value.strip().upper()
        if name == "BEGIN":
            depth.append(token)
            if token == "VEVENT" and len(depth) >= 1:
                current = []
            continue
        if name == "END":
            if token == "VEVENT" and current is not None:
                out.events.append(_vevent(current, calendar_tz, default_tz))
                current = None
            if depth:
                depth.pop()
            continue
        # Only collect properties of the VEVENT itself — a VALARM nested inside
        # one has its own DESCRIPTION and DURATION that must not leak upward.
        if current is not None and depth[-1:] == ["VEVENT"]:
            current.append((name, params, value))

    return out


# ---- persistence ------------------------------------------------------------

@dataclass
class SyncResult:
    created: int = 0
    updated: int = 0
    deleted: int = 0
    skipped: list[str] = field(default_factory=list)

    def as_meta(self) -> dict:
        return {"created": self.created, "updated": self.updated,
                "deleted": self.deleted, "total": self.created + self.updated,
                "skipped": self.skipped}


def _epoch(value: Optional[dt.datetime]) -> Optional[int]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return int(value.timestamp())


_COPIED = ("summary", "description", "location", "starts_at", "ends_at",
           "all_day", "timezone", "rrule", "status")


async def drop_event(event: CalendarEvent, session: AsyncSession) -> None:
    for link in (await session.execute(
        select(EventCategory).where(EventCategory.event_id == event.id)
    )).scalars().all():
        await session.delete(link)
    await session.delete(event)


async def set_event_category(event: CalendarEvent, category_id: Optional[int],
                        session: AsyncSession) -> None:
    """
    Imported events carry exactly the source's category.

    Reconciled on every sync rather than only on create, so re-pointing a source
    at a different profile takes effect without re-importing. Nothing
    user-authored is lost: imported events are `editable=False`.
    """
    links = (await session.execute(
        select(EventCategory).where(EventCategory.event_id == event.id)
    )).scalars().all()
    wanted = [category_id] if category_id else []
    if sorted(link.category_id for link in links) == sorted(wanted):
        return
    for link in links:
        await session.delete(link)
    await session.flush()
    for cid in wanted:
        session.add(EventCategory(event_id=event.id, category_id=cid))


async def sync_source_calendar(source: SourceCalendar, session: AsyncSession,
                               fetcher: Fetcher, *, default_tz: str = "UTC",
                               now: Optional[dt.datetime] = None) -> SyncResult:
    """
    Fetch `source.url`, parse it, and reconcile `calendar_events` against it.

    Idempotent by `(source_calendar_id, uid, recurrence_id)`: a re-sync of an
    unchanged feed touches nothing and creates nothing. Rows whose key is no
    longer in the feed are **deleted** — they're `editable=False` imports, so
    there is no local edit to preserve, and a tombstone would keep showing on
    the device (`GET /hq/calendar_events` doesn't filter on `status`). A VEVENT
    that is still present but carries `STATUS:CANCELLED` is kept, with
    `status="cancelled"`, because the feed is still asserting it exists.
    """
    # A bundled provider has nothing to fetch by design — its fetcher ignores
    # the url and reads the committed file (#63).
    if not is_bundled(source) and not (source.url or "").strip():
        raise FetchError(f"source calendar {source.id} has no url to fetch")
    text = await fetcher(source.url)
    calendar = parse_ics(text, default_tz=default_tz)

    result = SyncResult()
    by_key = await existing_by_key(source, session)
    seen = await upsert_events(source, calendar.events, session, result)

    for key, row in by_key.items():
        if key not in seen:
            await drop_event(row, session)
            result.deleted += 1

    await session.flush()
    source.last_synced_at = now or dt.datetime.now(dt.timezone.utc)
    return result


async def existing_by_key(source: SourceCalendar, session: AsyncSession
                          ) -> dict[tuple[str, Optional[int]], CalendarEvent]:
    """Every row this source owns, keyed by `(uid, recurrence_id epoch)`."""
    rows = (await session.execute(
        select(CalendarEvent).where(
            CalendarEvent.source_calendar_id == source.id,
            CalendarEvent.household_id == source.household_id,
        )
    )).scalars().all()
    return {(row.uid, _epoch(row.recurrence_id)): row for row in rows}


async def upsert_events(source: SourceCalendar, events: list[ParsedEvent],
                        session: AsyncSession, result: SyncResult
                        ) -> set[tuple[str, Optional[int]]]:
    """
    Create or update rows for `events`, and return the keys touched.

    **Deletion is deliberately not here.** Whether a key's absence means "delete
    it" depends entirely on what the caller fetched: for a whole ICS document
    absence is authoritative, but for an incremental API delta it means only
    "unchanged", and treating it as a deletion would wipe the calendar. Both
    callers share this upsert and differ *only* in that decision -- see
    `providers/google_calendar.apply_page`.
    """
    editable = (source.direction or "one_way") == "two_way"
    by_key = await existing_by_key(source, session)
    seen: set[tuple[str, Optional[int]]] = set()
    masters: dict[str, CalendarEvent] = {}

    # Masters first: an override needs its master's row id.
    ordered = sorted(events, key=lambda e: e.recurrence_id is not None)
    for parsed in ordered:
        key = (parsed.uid, _epoch(parsed.recurrence_id))
        if key in seen:                     # duplicate UID in the feed
            result.skipped.append(f"duplicate uid {parsed.uid}")
            continue
        seen.add(key)

        row = by_key.get(key)
        if row is None:
            row = CalendarEvent(
                household_id=source.household_id,
                uid=parsed.uid,
                summary=parsed.summary,
                starts_at=parsed.starts_at,
                source_calendar_id=source.id,
            )
            session.add(row)
            result.created += 1
        else:
            result.updated += 1

        for name in _COPIED:
            setattr(row, name, getattr(parsed, name))
        row.editable = editable
        row.source_calendar_id = source.id
        row.recurrence_id = parsed.recurrence_id
        if parsed.recurrence_id is None:
            row.master_id = None
        await session.flush()

        if parsed.recurrence_id is None:
            masters[parsed.uid] = row
        else:
            master = masters.get(parsed.uid) or by_key.get((parsed.uid, None))
            row.master_id = master.id if master is not None else None

        await set_event_category(row, source.category_id, session)

    await session.flush()
    return seen
