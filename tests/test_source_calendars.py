"""
External calendar ingest: source CRUD, ICS parsing, and idempotent re-sync.

No test touches the network — `ics_fetcher` is overridden with a callable that
returns fixture text.
"""
import datetime as dt

import pytest

from skylight_local.routers.source_calendars import ics_fetcher

WINDOW = {"after": "2026-08-01T00:00:00Z", "before": "2026-12-01T00:00:00Z"}


# ---- fixtures ---------------------------------------------------------------

def serve(app, text):
    """Point the sync endpoint at fixture ICS instead of the network."""
    async def _fake(url: str) -> str:
        return text
    app.dependency_overrides[ics_fetcher] = lambda: _fake


def fail(app, exc):
    async def _fake(url: str) -> str:
        raise exc
    app.dependency_overrides[ics_fetcher] = lambda: _fake


def cal(*vevents: str, extra: str = "") -> str:
    body = "\r\n".join(vevents)
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//test//EN\r\n"
        f"{extra}"
        f"{body}\r\n"
        "END:VCALENDAR\r\n"
    )


TIMED = (
    "BEGIN:VEVENT\r\n"
    "UID:timed-1\r\n"
    "SUMMARY:Dentist\r\n"
    "DESCRIPTION:Bring the\\ncard\r\n"
    "LOCATION:Main St\r\n"
    "DTSTART;TZID=America/New_York:20260901T140000\r\n"
    "DTEND;TZID=America/New_York:20260901T150000\r\n"
    "END:VEVENT"
)

ALL_DAY = (
    "BEGIN:VEVENT\r\n"
    "UID:allday-1\r\n"
    "SUMMARY:Birthday\r\n"
    "DTSTART;VALUE=DATE:20260904\r\n"
    "DTEND;VALUE=DATE:20260905\r\n"
    "END:VEVENT"
)

# UNTIL as a UTC instant — the form that has to be restated in local time or the
# consumer's `ignoretz=True` expansion clips it four hours early.
WEEKLY_UNTIL_Z = (
    "BEGIN:VEVENT\r\n"
    "UID:weekly-z\r\n"
    "SUMMARY:Standup\r\n"
    "DTSTART;TZID=America/New_York:20260901T090000\r\n"
    "DTEND;TZID=America/New_York:20260901T091500\r\n"
    "RRULE:FREQ=WEEKLY;BYDAY=TU;UNTIL=20260929T235959Z\r\n"
    "END:VEVENT"
)

# UNTIL as a bare DATE — the other form Skylight emits.
DAILY_UNTIL_DATE = (
    "BEGIN:VEVENT\r\n"
    "UID:daily-date\r\n"
    "SUMMARY:Streak\r\n"
    "DTSTART;VALUE=DATE:20260901\r\n"
    "RRULE:FREQ=DAILY;UNTIL=20260905\r\n"
    "END:VEVENT"
)

WITH_EXDATE = (
    "BEGIN:VEVENT\r\n"
    "UID:exdated\r\n"
    "SUMMARY:Piano\r\n"
    "DTSTART;TZID=America/New_York:20260901T090000\r\n"
    "DTEND;TZID=America/New_York:20260901T100000\r\n"
    "RRULE:FREQ=DAILY;COUNT=5\r\n"
    "EXDATE;TZID=America/New_York:20260903T090000\r\n"
    "EXDATE:20260904T130000Z\r\n"
    "END:VEVENT"
)


async def make_source(client, hdr, **overrides):
    payload = {"provider": "ics", "url": "https://example.invalid/feed.ics"}
    payload.update(overrides)
    r = await client.post("/hq/source_calendars", headers=hdr, json=payload)
    assert r.status_code == 200, r.text
    return int(r.json()["data"]["id"])


async def make_category(client, hdr, label="Alex"):
    r = await client.post("/hq/categories", headers=hdr, json={"label": label})
    return int(r.json()["data"]["id"])


async def events(client, hdr):
    r = await client.get("/hq/calendar_events", headers=hdr, params=WINDOW)
    assert r.status_code == 200, r.text
    return r.json()["data"]


# ---- CRUD -------------------------------------------------------------------

async def test_create_list_patch_delete(client, bound):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr)

    r = await client.post("/hq/source_calendars", headers=hdr, json={
        "provider": "webcal",
        "url": "webcal://example.invalid/f.ics",
        "email": "me@example.com",
        "category_id": cid,
        "direction": "one_way",
    })
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["type"] == "source_calendar"
    attrs = data["attributes"]
    assert attrs["provider"] == "webcal"
    assert attrs["email"] == "me@example.com"
    assert attrs["category_id"] == cid
    assert attrs["direction"] == "one_way"
    assert attrs["last_synced_at"] is None
    assert data["relationships"]["category"]["data"] == {"id": str(cid), "type": "category"}
    sid = int(data["id"])

    r = await client.get("/hq/source_calendars", headers=hdr)
    assert [s["id"] for s in r.json()["data"]] == [str(sid)]
    assert [c["id"] for c in r.json()["included"]] == [str(cid)]

    r = await client.patch(f"/hq/source_calendars/{sid}", headers=hdr,
                           json={"email": "you@example.com"})
    assert r.status_code == 200
    assert r.json()["data"]["attributes"]["email"] == "you@example.com"

    # `two_way` on a URL feed is now refused rather than accepted-and-ignored:
    # there is nothing to write an edit back through, so the old behaviour was
    # "let someone edit it, then silently revert it on the next sync" (#56).
    r = await client.patch(f"/hq/source_calendars/{sid}", headers=hdr,
                           json={"direction": "two_way"})
    assert r.status_code == 422, r.text
    assert "two_way" in r.text and "reverted" in r.text

    assert (await client.delete(f"/hq/source_calendars/{sid}",
                                headers=hdr)).status_code == 200
    assert (await client.get("/hq/source_calendars", headers=hdr)).json()["data"] == []
    assert (await client.patch(f"/hq/source_calendars/{sid}", headers=hdr,
                               json={})).status_code == 404


async def test_create_validates_provider_url_and_direction(client, bound):
    _n, _t, hdr = bound
    bad = [
        {"provider": "carrier-pigeon", "url": "https://x.invalid/f.ics"},
        {"provider": "ics"},                                   # url required
        {"provider": "ics", "url": "file:///etc/passwd"},      # unsupported scheme
        {"provider": "ics", "url": "https://x.invalid/f.ics", "direction": "sideways"},
    ]
    for payload in bad:
        r = await client.post("/hq/source_calendars", headers=hdr, json=payload)
        assert r.status_code == 422, (payload, r.text)
        assert "errors" in r.json()["detail"]

    # An OAuth-style provider has no URL yet, and that's allowed.
    r = await client.post("/hq/source_calendars", headers=hdr,
                          json={"provider": "google", "email": "me@example.com"})
    assert r.status_code == 200
    assert r.json()["data"]["attributes"]["url"] is None


async def test_category_must_belong_to_household(client, bound):
    _n, _t, hdr = bound
    from skylight_local import db as dbmod
    from skylight_local.models import Category, Household

    async with dbmod.sessionmaker()() as s:
        other = Household(name="Nextdoor")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        cat = Category(household_id=other.id, label="Theirs", color="#fff")
        s.add(cat)
        await s.commit()
        await s.refresh(cat)
        foreign = cat.id

    r = await client.post("/hq/source_calendars", headers=hdr, json={
        "provider": "ics", "url": "https://x.invalid/f.ics", "category_id": foreign})
    assert r.status_code == 404


async def test_set_default_for_new_events_is_exclusive(client, bound):
    _n, _t, hdr = bound
    a = await make_source(client, hdr)
    b = await make_source(client, hdr, url="https://example.invalid/other.ics")

    r = await client.post("/hq/source_calendars/set_default_for_new_events",
                          headers=hdr, json={"source_calendar_id": a})
    assert r.status_code == 200
    flags = {s["id"]: s["attributes"]["default_for_new_events"] for s in r.json()["data"]}
    assert flags == {str(a): True, str(b): False}

    r = await client.post("/hq/source_calendars/set_default_for_new_events",
                          headers=hdr, json={"source_calendar_id": b})
    flags = {s["id"]: s["attributes"]["default_for_new_events"] for s in r.json()["data"]}
    assert flags == {str(a): False, str(b): True}

    # null clears the flag entirely
    r = await client.post("/hq/source_calendars/set_default_for_new_events",
                          headers=hdr, json={"source_calendar_id": None})
    assert not any(s["attributes"]["default_for_new_events"] for s in r.json()["data"])

    r = await client.post("/hq/source_calendars/set_default_for_new_events",
                          headers=hdr, json={})
    assert r.status_code == 422
    r = await client.post("/hq/source_calendars/set_default_for_new_events",
                          headers=hdr, json={"source_calendar_id": 99999})
    assert r.status_code == 404


@pytest.mark.parametrize("method,path", [
    ("GET", "/hq/source_calendars"),
    ("POST", "/hq/source_calendars"),
    ("PATCH", "/hq/source_calendars/1"),
    ("DELETE", "/hq/source_calendars/1"),
    ("POST", "/hq/source_calendars/set_default_for_new_events"),
    ("POST", "/hq/source_calendars/1/sync"),
])
async def test_auth_required(client, bound, method, path):
    r = await client.request(method, path, json={})
    assert r.status_code == 401


async def test_other_households_source_is_404(client, bound):
    _n, _t, hdr = bound
    from skylight_local import db as dbmod
    from skylight_local.models import Household, SourceCalendar

    async with dbmod.sessionmaker()() as s:
        other = Household(name="Nextdoor")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        sc = SourceCalendar(household_id=other.id, provider="ics",
                            url="https://x.invalid/f.ics", direction="one_way")
        s.add(sc)
        await s.commit()
        await s.refresh(sc)
        foreign = sc.id

    assert (await client.get("/hq/source_calendars", headers=hdr)).json()["data"] == []
    assert (await client.patch(f"/hq/source_calendars/{foreign}", headers=hdr,
                               json={"direction": "two_way"})).status_code == 404
    assert (await client.delete(f"/hq/source_calendars/{foreign}",
                                headers=hdr)).status_code == 404
    assert (await client.post(f"/hq/source_calendars/{foreign}/sync",
                              headers=hdr)).status_code == 404
    assert (await client.post("/hq/source_calendars/set_default_for_new_events",
                              headers=hdr,
                              json={"source_calendar_id": foreign})).status_code == 404


# ---- parsing ----------------------------------------------------------------

async def test_sync_imports_timed_and_all_day(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    serve(app, cal(TIMED, ALL_DAY))

    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.status_code == 200, r.text
    assert r.json()["meta"]["created"] == 2
    assert r.json()["meta"]["deleted"] == 0
    assert r.json()["data"]["attributes"]["last_synced_at"] is not None

    by_summary = {e["attributes"]["summary"]: e["attributes"]
                  for e in await events(client, hdr)}

    dentist = by_summary["Dentist"]
    assert dentist["starts_at"] == "2026-09-01T18:00:00.000Z"     # 14:00 EDT
    assert dentist["ends_at"] == "2026-09-01T19:00:00.000Z"
    assert dentist["all_day"] is False
    assert dentist["timezone"] == "America/New_York"
    assert dentist["description"] == "Bring the\ncard"            # \n unescaped
    assert dentist["location"] == "Main St"
    assert dentist["uid"] == "timed-1"
    assert dentist["recurring"] is False

    # All-day anchors at *UTC* midnight and DTEND stays exclusive. A bare DATE
    # keeps its digits: the device reads all-day events by their UTC date, so
    # anchoring at local midnight (04:00Z here) smears them across two days on
    # screen. Measured on the real client, see #25.
    birthday = by_summary["Birthday"]
    assert birthday["all_day"] is True
    assert birthday["starts_at"] == "2026-09-04T00:00:00.000Z"
    assert birthday["ends_at"] == "2026-09-05T00:00:00.000Z"


async def test_sync_recurring_until_z_is_restated_in_local_time(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    serve(app, cal(WEEKLY_UNTIL_Z))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)

    rows = await events(client, hdr)
    assert all(e["attributes"]["recurring"] for e in rows)
    # 20260929T235959Z is 19:59:59 in New York — restated so the consumer's
    # `ignoretz=True` expansion compares like with like.
    assert rows[0]["attributes"]["rrule"] == [
        "RRULE:FREQ=WEEKLY;BYDAY=TU;UNTIL=20260929T195959"]
    starts = [e["attributes"]["starts_at"] for e in rows]
    assert starts == ["2026-09-01T13:00:00.000Z", "2026-09-08T13:00:00.000Z",
                      "2026-09-15T13:00:00.000Z", "2026-09-22T13:00:00.000Z",
                      "2026-09-29T13:00:00.000Z"]


async def test_sync_recurring_until_date_form(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    serve(app, cal(DAILY_UNTIL_DATE))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)

    rows = await events(client, hdr)
    # A bare `UNTIL=20260905` is already naive; it must survive untouched.
    assert rows[0]["attributes"]["rrule"] == ["RRULE:FREQ=DAILY;UNTIL=20260905"]
    assert len(rows) == 5
    assert rows[0]["attributes"]["all_day"] is True
    assert rows[0]["attributes"]["starts_at"] == "2026-09-01T00:00:00.000Z"


async def test_sync_exdates_are_normalised_and_honoured(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    serve(app, cal(WITH_EXDATE))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)

    rows = await events(client, hdr)
    # One line per date, local wall-clock — identical in shape to what the
    # delete-one-occurrence path in calendar_events.py appends. The second
    # EXDATE arrived as UTC (13:00Z == 09:00 EDT) and is converted.
    assert rows[0]["attributes"]["rrule"] == [
        "RRULE:FREQ=DAILY;COUNT=5",
        "EXDATE:20260903T090000",
        "EXDATE:20260904T090000",
    ]
    assert [e["attributes"]["starts_at"] for e in rows] == [
        "2026-09-01T13:00:00.000Z", "2026-09-02T13:00:00.000Z",
        "2026-09-05T13:00:00.000Z"]


async def test_sync_handles_folded_lines_and_status(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    folded = (
        "BEGIN:VEVENT\r\n"
        "UID:folded\r\n"
        "SUMMARY:A very long title that the\r\n"
        "  server folded across lines\r\n"
        "DTSTART:20260901T140000Z\r\n"
        "DURATION:PT1H30M\r\n"
        "STATUS:CANCELLED\r\n"
        "BEGIN:VALARM\r\n"
        "ACTION:DISPLAY\r\n"
        "DESCRIPTION:Do not leak me\r\n"
        "TRIGGER:-PT15M\r\n"
        "END:VALARM\r\n"
        "END:VEVENT"
    )
    serve(app, cal(folded))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)

    attrs = (await events(client, hdr))[0]["attributes"]
    assert attrs["summary"] == "A very long title that the server folded across lines"
    assert attrs["description"] == ""            # VALARM's DESCRIPTION stays put
    assert attrs["ends_at"] == "2026-09-01T15:30:00.000Z"   # DURATION honoured
    assert attrs["status"] == "cancelled"


async def test_malformed_ics_is_422_not_500(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)

    for payload in [
        "not a calendar at all",
        "",
        # truncated download: syntactically an empty calendar, which would wipe
        # every imported row if we accepted it
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:x\r\n",
        cal("BEGIN:VEVENT\r\nUID:no-start\r\nSUMMARY:When?\r\nEND:VEVENT"),
        cal("BEGIN:VEVENT\r\nUID:bad\r\nDTSTART:tomorrow-ish\r\nEND:VEVENT"),
    ]:
        serve(app, payload)
        r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
        assert r.status_code == 422, (payload[:40], r.text)
        assert "errors" in r.json()["detail"]


async def test_unfetchable_feed_is_502_and_leaves_rows_alone(client, bound, app):
    _n, _t, hdr = bound
    from skylight_local.ingest import FetchError

    sid = await make_source(client, hdr)
    serve(app, cal(TIMED))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert len(await events(client, hdr)) == 1

    fail(app, FetchError("connection refused"))
    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.status_code == 502
    assert len(await events(client, hdr)) == 1


async def test_sync_without_url_is_422(client, bound, app):
    _n, _t, hdr = bound
    r = await client.post("/hq/source_calendars", headers=hdr,
                          json={"provider": "google", "email": "me@example.com"})
    sid = int(r.json()["data"]["id"])
    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.status_code == 422


# ---- idempotency and deletion -----------------------------------------------

async def test_resync_updates_in_place_without_duplicating(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    serve(app, cal(TIMED, ALL_DAY))

    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.json()["meta"] == {"created": 2, "updated": 0, "deleted": 0,
                                "total": 2, "skipped": [],
                                "url": "https://example.invalid/feed.ics"}
    first = {e["attributes"]["uid"]: e["id"] for e in await events(client, hdr)}

    # Byte-identical feed: nothing new, nothing removed.
    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.json()["meta"]["created"] == 0
    assert r.json()["meta"]["updated"] == 2
    assert r.json()["meta"]["deleted"] == 0
    again = {e["attributes"]["uid"]: e["id"] for e in await events(client, hdr)}
    assert again == first                      # same rows, same ids

    # Same UID, changed fields: updated in place, id preserved.
    moved = TIMED.replace("SUMMARY:Dentist", "SUMMARY:Dentist (moved)") \
                 .replace("20260901T140000", "20260901T160000") \
                 .replace("20260901T150000", "20260901T170000")
    serve(app, cal(moved, ALL_DAY))
    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.json()["meta"]["created"] == 0

    rows = {e["attributes"]["uid"]: e for e in await events(client, hdr)}
    assert len(rows) == 2
    assert rows["timed-1"]["id"] == first["timed-1"]
    assert rows["timed-1"]["attributes"]["summary"] == "Dentist (moved)"
    assert rows["timed-1"]["attributes"]["starts_at"] == "2026-09-01T20:00:00.000Z"


async def test_events_removed_upstream_are_deleted(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    serve(app, cal(TIMED, ALL_DAY))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert len(await events(client, hdr)) == 2

    serve(app, cal(ALL_DAY))
    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.json()["meta"]["deleted"] == 1
    assert [e["attributes"]["uid"] for e in await events(client, hdr)] == ["allday-1"]

    # A VEVENT that is still in the feed but cancelled is kept, with the status
    # the feed gave it — the source is still asserting it exists.
    serve(app, cal(ALL_DAY.replace("SUMMARY:Birthday",
                                   "SUMMARY:Birthday\r\nSTATUS:CANCELLED")))
    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.json()["meta"]["deleted"] == 0
    assert (await events(client, hdr))[0]["attributes"]["status"] == "cancelled"


async def test_locally_created_events_survive_a_sync(client, bound, app):
    """Reconciliation is scoped to the source; hand-made events are untouched."""
    _n, _t, hdr = bound
    cat = (await client.post("/hq/categories", headers=hdr,
                             json={"label": "Mine"})).json()["data"]["id"]
    await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Mine", "starts_at": "2026-09-10T14:00:00Z",
        "category_ids": [int(cat)]})
    sid = await make_source(client, hdr)
    serve(app, cal(TIMED))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    serve(app, cal())
    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.json()["meta"]["deleted"] == 1
    assert [e["attributes"]["summary"] for e in await events(client, hdr)] == ["Mine"]


async def test_deleting_a_source_removes_its_events(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    serve(app, cal(TIMED))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert len(await events(client, hdr)) == 1

    assert (await client.delete(f"/hq/source_calendars/{sid}",
                                headers=hdr)).status_code == 200
    assert await events(client, hdr) == []


# ---- category and editability ------------------------------------------------

async def test_imported_events_get_the_source_category_and_are_read_only(
        client, bound, app):
    _n, _t, hdr = bound
    cid = await make_category(client, hdr, "Kid")
    sid = await make_source(client, hdr, category_id=cid)
    serve(app, cal(TIMED))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)

    row = (await events(client, hdr))[0]
    assert row["attributes"]["editable"] is False
    assert row["attributes"]["calendar_id"] == sid
    assert row["relationships"]["categories"]["data"] == [
        {"id": str(cid), "type": "category"}]

    r = await client.get("/hq/calendar_events", headers=hdr, params=WINDOW)
    assert [c["id"] for c in r.json()["included"]] == [str(cid)]


async def test_a_url_feed_cannot_be_two_way(client, bound):
    """
    #56: `two_way` promises an edit reaches the calendar. A fetched `.ics`
    document has no write path at all, so the promise cannot be kept — and the
    old behaviour was to mark the events editable anyway and revert the edit on
    the next sync. Refusing at the door is the honest version.
    """
    _n, _t, hdr = bound
    r = await client.post("/hq/source_calendars", headers=hdr, json={
        "provider": "ics", "url": "https://example.invalid/feed.ics",
        "direction": "two_way"})
    assert r.status_code == 422, r.text
    assert "written back" in r.text


async def test_an_imported_url_feed_event_is_not_editable(client, bound, app):
    """The corollary: one-way imports stay read-only, which they already were."""
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    serve(app, cal(TIMED))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert (await events(client, hdr))[0]["attributes"]["editable"] is False


async def test_repointing_the_source_recategorises_imported_events(client, bound, app):
    _n, _t, hdr = bound
    first = await make_category(client, hdr, "Kid")
    second = await make_category(client, hdr, "Parent")
    sid = await make_source(client, hdr, category_id=first)
    serve(app, cal(TIMED))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)

    r = await client.patch(f"/hq/source_calendars/{sid}", headers=hdr,
                           json={"category_id": second})
    assert r.status_code == 200
    row = (await events(client, hdr))[0]
    assert row["relationships"]["categories"]["data"] == [
        {"id": str(second), "type": "category"}]

    # …and a re-sync keeps it there rather than reverting.
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    row = (await events(client, hdr))[0]
    assert row["relationships"]["categories"]["data"] == [
        {"id": str(second), "type": "category"}]


# ---- overrides ---------------------------------------------------------------

async def test_recurrence_id_overrides_do_not_collide_with_their_master(
        client, bound, app):
    """
    Google exports a moved occurrence as a second VEVENT with the same UID plus
    RECURRENCE-ID. Keyed on UID alone the two would fight over one row, so the
    key includes the recurrence id and the override lands as `master_id` +
    `recurrence_id` — the shape calendar_events.py already substitutes in.
    """
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    master = (
        "BEGIN:VEVENT\r\n"
        "UID:series\r\n"
        "SUMMARY:Piano\r\n"
        "DTSTART;TZID=America/New_York:20260901T090000\r\n"
        "DTEND;TZID=America/New_York:20260901T100000\r\n"
        "RRULE:FREQ=DAILY;COUNT=3\r\n"
        "END:VEVENT"
    )
    override = (
        "BEGIN:VEVENT\r\n"
        "UID:series\r\n"
        "SUMMARY:Piano (late)\r\n"
        "RECURRENCE-ID;TZID=America/New_York:20260902T090000\r\n"
        "DTSTART;TZID=America/New_York:20260902T110000\r\n"
        "DTEND;TZID=America/New_York:20260902T120000\r\n"
        "END:VEVENT"
    )
    serve(app, cal(master, override))
    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.json()["meta"]["created"] == 2

    rows = await events(client, hdr)
    assert [(e["attributes"]["summary"], e["attributes"]["starts_at"]) for e in rows] == [
        ("Piano", "2026-09-01T13:00:00.000Z"),
        ("Piano (late)", "2026-09-02T15:00:00.000Z"),
        ("Piano", "2026-09-03T13:00:00.000Z"),
    ]

    # Re-sync: still three occurrences, still two rows.
    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.json()["meta"] == {"created": 0, "updated": 2, "deleted": 0,
                                "total": 2, "skipped": [],
                                "url": "https://example.invalid/feed.ics"}
    assert len(await events(client, hdr)) == 3


async def test_duplicate_uid_in_one_feed_is_reported_not_doubled(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    serve(app, cal(TIMED, TIMED.replace("SUMMARY:Dentist", "SUMMARY:Dentist again")))

    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    assert r.json()["meta"]["created"] == 1
    assert r.json()["meta"]["skipped"] == ["duplicate uid timed-1"]
    assert [e["attributes"]["summary"] for e in await events(client, hdr)] == ["Dentist"]


async def test_two_sources_can_share_a_uid(client, bound, app):
    """`(source, uid)` is the key — the same UID in two feeds is two events."""
    _n, _t, hdr = bound
    a = await make_source(client, hdr)
    b = await make_source(client, hdr, url="https://example.invalid/other.ics")
    serve(app, cal(TIMED))
    await client.post(f"/hq/source_calendars/{a}/sync", headers=hdr)
    await client.post(f"/hq/source_calendars/{b}/sync", headers=hdr)

    rows = await events(client, hdr)
    assert len(rows) == 2
    assert {e["attributes"]["calendar_id"] for e in rows} == {a, b}


async def test_x_wr_timezone_supplies_the_zone_for_floating_times(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    floating = (
        "BEGIN:VEVENT\r\n"
        "UID:floating\r\n"
        "SUMMARY:Floating\r\n"
        "DTSTART:20260901T090000\r\n"
        "DTEND:20260901T100000\r\n"
        "END:VEVENT"
    )
    serve(app, cal(floating, extra="X-WR-TIMEZONE:America/Los_Angeles\r\n"))
    await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)

    attrs = (await events(client, hdr))[0]["attributes"]
    assert attrs["timezone"] == "America/Los_Angeles"
    assert attrs["starts_at"] == "2026-09-01T16:00:00.000Z"      # 09:00 PDT


async def test_last_synced_at_advances(client, bound, app):
    _n, _t, hdr = bound
    sid = await make_source(client, hdr)
    serve(app, cal(TIMED))
    before = dt.datetime.now(dt.timezone.utc)
    r = await client.post(f"/hq/source_calendars/{sid}/sync", headers=hdr)
    stamp = r.json()["data"]["attributes"]["last_synced_at"]
    assert stamp is not None
    parsed = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert parsed >= before - dt.timedelta(seconds=5)

    listed = (await client.get("/hq/source_calendars", headers=hdr)).json()["data"][0]
    assert listed["attributes"]["last_synced_at"] == stamp
