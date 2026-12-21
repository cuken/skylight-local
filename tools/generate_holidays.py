"""
Generate `data/us_holidays.ics` — the bundled US federal holiday calendar (#63).

Google publishes a US holidays feed and pointing at it would be one line. This
project already declined to route the refresh push through Pushy on exactly that
reasoning: not using someone else's infrastructure to run our own hardware. A
bundled file is offline-safe, deterministic, diffable, and costs a regeneration
once a year.

    ./.venv/bin/python tools/generate_holidays.py            # 2024..2035
    ./.venv/bin/python tools/generate_holidays.py 2030 2040

The rules are 5 U.S.C. § 6103. The **observed** date is the point: a holiday on
a Saturday is observed the Friday before and one on a Sunday the Monday after,
which is the date people actually get off and therefore the date the calendar
should show. Both are emitted — the actual one carries the name, the observed
one says "(observed)" — because a household wants to see both.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import sys

#: (name, month, day) for the fixed-date holidays.
FIXED = [
    ("New Year's Day", 1, 1),
    ("Juneteenth", 6, 19),
    ("Independence Day", 7, 4),
    ("Veterans Day", 11, 11),
    ("Christmas Day", 12, 25),
]

#: (name, month, weekday, nth) — nth == -1 means the last one in the month.
#: `weekday` is Monday=0, as `date.weekday()` returns.
FLOATING = [
    ("Martin Luther King, Jr. Day", 1, 0, 3),
    ("Presidents' Day", 2, 0, 3),
    ("Memorial Day", 5, 0, -1),
    ("Labor Day", 9, 0, 1),
    ("Columbus Day", 10, 0, 2),
    ("Thanksgiving Day", 11, 3, 4),
]


def nth_weekday(year: int, month: int, weekday: int, nth: int) -> dt.date:
    if nth == -1:
        day = dt.date(year, month, 1)
        nxt = dt.date(year + (month == 12), (month % 12) + 1, 1)
        day = nxt - dt.timedelta(days=1)
        while day.weekday() != weekday:
            day -= dt.timedelta(days=1)
        return day
    day = dt.date(year, month, 1)
    while day.weekday() != weekday:
        day += dt.timedelta(days=1)
    return day + dt.timedelta(weeks=nth - 1)


def observed(day: dt.date) -> dt.date | None:
    """The federal observance, when it differs (5 U.S.C. § 6103(b))."""
    if day.weekday() == 5:                       # Saturday -> Friday before
        return day - dt.timedelta(days=1)
    if day.weekday() == 6:                       # Sunday -> Monday after
        return day + dt.timedelta(days=1)
    return None


def holidays(year: int) -> list[tuple[str, dt.date]]:
    out: list[tuple[str, dt.date]] = []
    for name, month, day in FIXED:
        actual = dt.date(year, month, day)
        out.append((name, actual))
        moved = observed(actual)
        if moved:
            out.append((f"{name} (observed)", moved))
    for name, month, weekday, nth in FLOATING:
        out.append((name, nth_weekday(year, month, weekday, nth)))
    return sorted(out, key=lambda pair: (pair[1], pair[0]))


def uid(name: str, day: dt.date) -> str:
    """
    Stable across regenerations.

    `sync_source_calendar` reconciles on `(source, uid, recurrence_id)`, so a
    uid derived from the content means re-running this tool updates rows rather
    than deleting and recreating every holiday — and a year that has not changed
    produces no writes at all.
    """
    digest = hashlib.sha1(f"{name}:{day.isoformat()}".encode()).hexdigest()[:16]
    return f"{digest}@holidays.skylight-local"


def calendar(first: int, last: int) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//skylight-local//US Holidays//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:US Holidays",
    ]
    for year in range(first, last + 1):
        for name, day in holidays(year):
            # All-day, so DTEND is the *next* day: iCalendar's DTEND is
            # exclusive. Getting this wrong is the classic off-by-one, and
            # `ingest.py` anchors all-day events at local midnight for the
            # matching reason on the read side.
            lines += [
                "BEGIN:VEVENT",
                f"UID:{uid(name, day)}",
                "DTSTAMP:20260101T000000Z",     # fixed: a rebuild must diff clean
                f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
                f"DTEND;VALUE=DATE:{day + dt.timedelta(days=1):%Y%m%d}",
                f"SUMMARY:{name}",
                "TRANSP:TRANSPARENT",
                "CATEGORIES:Holiday",
                "END:VEVENT",
            ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


if __name__ == "__main__":
    import pathlib

    first = int(sys.argv[1]) if len(sys.argv) > 1 else 2024
    last = int(sys.argv[2]) if len(sys.argv) > 2 else 2035
    target = pathlib.Path(__file__).resolve().parent.parent / "data" / "us_holidays.ics"
    target.parent.mkdir(exist_ok=True)
    target.write_text(calendar(first, last), encoding="utf-8")
    count = sum(len(holidays(y)) for y in range(first, last + 1))
    print(f"wrote {target} — {count} events, {first}–{last}")
