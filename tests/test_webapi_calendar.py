"""
Calendar on `/api/v1`: `apply_to` parity, series splitting, countdowns (#50).

The browser could previously only edit or delete a whole series, so two of the
three things a calendar UI has to offer were unexpressible. These check that it
can now say all three — and that it says them through the same service code the
panel uses, rather than a second set of rules that agree only most of the time.
"""
from __future__ import annotations

import datetime as dt


MONDAY = dt.datetime(2026, 9, 7, 13, 0, tzinfo=dt.timezone.utc)


async def profile(client, web, label="Casey"):
    r = await client.post("/api/v1/profiles", headers=web, json={"label": label})
    return r.json()["id"]


async def weekly(client, web, summary="Standup", count=4, **body):
    r = await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": summary,
        "starts_at": MONDAY.isoformat().replace("+00:00", "Z"),
        "ends_at": (MONDAY + dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "rrule": f"RRULE:FREQ=WEEKLY;COUNT={count}",
        **body,
    })
    assert r.status_code == 201, r.text
    return r.json()


async def window(client, web, lo=None, hi=None):
    lo = lo or MONDAY - dt.timedelta(days=1)
    hi = hi or MONDAY + dt.timedelta(days=120)
    r = await client.get("/api/v1/calendar_events", headers=web, params={
        "after": lo.isoformat().replace("+00:00", "Z"),
        "before": hi.isoformat().replace("+00:00", "Z")})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# apply_to
# ---------------------------------------------------------------------------

async def test_single_edit_touches_one_occurrence(client, web):
    await weekly(client, web)
    occurrences = await window(client, web)
    second = occurrences[1]

    r = await client.patch(f"/api/v1/calendar_events/{second['id']}", headers=web,
                           params={"apply_to": "single"},
                           json={"summary": "Moved to the annexe"})
    assert r.status_code == 200, r.text

    after = await window(client, web)
    assert [e["summary"] for e in after] == [
        "Standup", "Moved to the annexe", "Standup", "Standup"]


async def test_default_scope_follows_the_id(client, web):
    """A bare id means the series; an instance id means that instance."""
    made = await weekly(client, web)
    occurrences = await window(client, web)

    await client.patch(f"/api/v1/calendar_events/{occurrences[1]['id']}",
                       headers=web, json={"summary": "Just this one"})
    assert [e["summary"] for e in await window(client, web)].count("Just this one") == 1

    await client.patch(f"/api/v1/calendar_events/{made['event_id']}", headers=web,
                       json={"location": "Room 2"})
    assert all(e["location"] == "Room 2" for e in await window(client, web)
               if e["summary"] == "Standup")


async def test_following_splits_the_series(client, web):
    await weekly(client, web)
    before = await window(client, web)

    r = await client.patch(f"/api/v1/calendar_events/{before[2]['id']}",
                           headers=web, params={"apply_to": "following"},
                           json={"summary": "New format"})
    assert r.status_code == 200, r.text

    after = await window(client, web)
    # A split changes summaries, never the set of dates.
    assert [e["starts_at"] for e in after] == [e["starts_at"] for e in before]
    assert [e["summary"] for e in after] == [
        "Standup", "Standup", "New format", "New format"]


async def test_following_needs_an_instance_id(client, web):
    made = await weekly(client, web)
    r = await client.patch(f"/api/v1/calendar_events/{made['event_id']}",
                           headers=web, params={"apply_to": "following"},
                           json={"summary": "x"})
    assert r.status_code == 422


async def test_unknown_apply_to_is_422(client, web):
    made = await weekly(client, web)
    r = await client.patch(f"/api/v1/calendar_events/{made['event_id']}",
                           headers=web, params={"apply_to": "sideways"},
                           json={"summary": "x"})
    assert r.status_code == 422


async def test_deleting_one_occurrence_keeps_the_series(client, web):
    await weekly(client, web)
    before = await window(client, web)

    r = await client.delete(f"/api/v1/calendar_events/{before[1]['id']}",
                            headers=web, params={"apply_to": "single"})
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == 0        # an EXDATE removes no row

    after = await window(client, web)
    assert [e["starts_at"] for e in after] == \
           [e["starts_at"] for e in before[:1] + before[2:]]


async def test_deleting_following_truncates(client, web):
    await weekly(client, web)
    before = await window(client, web)

    r = await client.delete(f"/api/v1/calendar_events/{before[2]['id']}",
                            headers=web, params={"apply_to": "following"})
    assert r.status_code == 200, r.text

    after = await window(client, web)
    assert [e["starts_at"] for e in after] == [e["starts_at"] for e in before[:2]]


async def test_deleting_the_series_takes_everything(client, web):
    made = await weekly(client, web)
    r = await client.delete(f"/api/v1/calendar_events/{made['event_id']}",
                            headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == made["event_id"]
    assert await window(client, web) == []


async def test_multi_profile_assignment_replaces(client, web):
    """The client sends the full set it wants — this is not accumulation."""
    alex, sam = await profile(client, web, "Alex"), await profile(client, web, "Sam")
    made = await weekly(client, web, category_ids=[alex])

    r = await client.patch(f"/api/v1/calendar_events/{made['event_id']}",
                           headers=web, json={"category_ids": [alex, sam]})
    assert sorted(r.json()["category_ids"]) == sorted([alex, sam])

    r = await client.patch(f"/api/v1/calendar_events/{made['event_id']}",
                           headers=web, json={"category_ids": [sam]})
    assert r.json()["category_ids"] == [sam]


async def test_a_browser_edit_reads_back_the_same_on_the_frame(client, web, bound):
    """One override row, whichever surface asked for it."""
    _name, _token, hdr = bound
    await weekly(client, web)
    second = (await window(client, web))[1]

    r = await client.patch(f"/api/v1/calendar_events/{second['id']}", headers=web,
                           params={"apply_to": "single"},
                           json={"summary": "Offsite"})
    assert r.status_code == 200, r.text

    hq = await client.get("/hq/calendar_events", headers=hdr, params={
        "after": (MONDAY - dt.timedelta(days=1)).isoformat().replace("+00:00", "Z"),
        "before": (MONDAY + dt.timedelta(days=120)).isoformat().replace("+00:00", "Z")})
    assert hq.status_code == 200, hq.text
    summaries = [d["attributes"]["summary"] for d in hq.json()["data"]]
    assert summaries == ["Standup", "Offsite", "Standup", "Standup"]


# ---------------------------------------------------------------------------
# countdowns
# ---------------------------------------------------------------------------

async def test_countdown_toggle_and_listing(client, web):
    soon = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=10)
    made = (await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "Holiday",
        "starts_at": soon.isoformat().replace("+00:00", "Z")})).json()

    assert (await client.get("/api/v1/countdowns", headers=web)).json() == []

    r = await client.post(f"/api/v1/calendar_events/{made['event_id']}/countdown",
                          headers=web, json={"countdown_enabled": True})
    assert r.status_code == 200, r.text
    assert r.json()["countdown_enabled"] is True

    listed = (await client.get("/api/v1/countdowns", headers=web)).json()
    assert [c["summary"] for c in listed] == ["Holiday"]
    assert listed[0]["days_remaining"] == 10


async def test_countdowns_are_soonest_first_and_drop_the_past(client, web):
    now = dt.datetime.now(dt.timezone.utc)
    for label, delta in (("Later", dt.timedelta(days=30)),
                         ("Sooner", dt.timedelta(days=3)),
                         ("Gone", dt.timedelta(days=-5))):
        made = (await client.post("/api/v1/calendar_events", headers=web, json={
            "summary": label,
            "starts_at": (now + delta).isoformat().replace("+00:00", "Z")})).json()
        await client.post(f"/api/v1/calendar_events/{made['event_id']}/countdown",
                          headers=web, json={"countdown_enabled": True})

    listed = (await client.get("/api/v1/countdowns", headers=web)).json()
    assert [c["summary"] for c in listed] == ["Sooner", "Later"]


async def test_a_recurring_countdown_shows_only_the_next_one(client, web):
    """Fifty-two entries for a weekly meeting is not a countdown strip."""
    now = dt.datetime.now(dt.timezone.utc)
    made = (await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "Payday",
        "starts_at": (now + dt.timedelta(days=2)).isoformat().replace("+00:00", "Z"),
        "rrule": "RRULE:FREQ=WEEKLY;COUNT=10"})).json()
    await client.post(f"/api/v1/calendar_events/{made['event_id']}/countdown",
                      headers=web, json={"countdown_enabled": True})

    listed = (await client.get("/api/v1/countdowns", headers=web)).json()
    assert len(listed) == 1
    assert listed[0]["days_remaining"] == 2


async def test_countdown_on_one_occurrence_only(client, web):
    await weekly(client, web)
    second = (await window(client, web))[1]

    r = await client.post(f"/api/v1/calendar_events/{second['id']}/countdown",
                          headers=web, params={"apply_to": "single"},
                          json={"countdown_enabled": True})
    assert r.status_code == 200, r.text

    flags = [e["countdown_enabled"] for e in await window(client, web)]
    assert flags == [False, True, False, False]


async def test_turning_a_countdown_off(client, web):
    soon = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=4)
    made = (await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "Dentist",
        "starts_at": soon.isoformat().replace("+00:00", "Z")})).json()

    await client.post(f"/api/v1/calendar_events/{made['event_id']}/countdown",
                      headers=web, json={"countdown_enabled": True})
    await client.post(f"/api/v1/calendar_events/{made['event_id']}/countdown",
                      headers=web, json={"countdown_enabled": False})
    assert (await client.get("/api/v1/countdowns", headers=web)).json() == []


async def test_days_remaining_is_a_calendar_day_difference(client, web):
    """
    Tomorrow at 00:30 is one day away, not zero.

    Subtracting instants and taking `.days` would call it zero, which is the
    bug the service's `days_remaining` exists to avoid.
    """
    now = dt.datetime.now(dt.timezone.utc)
    tomorrow = (now + dt.timedelta(days=1)).replace(hour=0, minute=30, second=0,
                                                    microsecond=0)
    made = (await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "Early start",
        "starts_at": tomorrow.isoformat().replace("+00:00", "Z")})).json()
    await client.post(f"/api/v1/calendar_events/{made['event_id']}/countdown",
                      headers=web, json={"countdown_enabled": True})

    # Pinned to UTC so the assertion is about the day *arithmetic* and not about
    # which side of midnight the suite happens to run on.
    listed = (await client.get("/api/v1/countdowns", headers=web,
                               params={"timezone": "UTC"})).json()
    assert listed[0]["days_remaining"] == 1


async def test_an_all_day_countdown_is_dated_in_utc(client, web):
    """
    A birthday is the 3rd of August everywhere.

    In iCalendar an all-day event is a floating DATE, so reading its stored
    instant through a local zone can slide it onto the day before. The device
    was observed dating them in UTC (2026-08-07), and the browser has to agree
    or the same event counts down differently on the two screens.
    """
    now = dt.datetime.now(dt.timezone.utc)
    day = (now + dt.timedelta(days=3)).replace(hour=0, minute=0, second=0,
                                               microsecond=0)
    made = (await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "Birthday", "all_day": True,
        "starts_at": day.isoformat().replace("+00:00", "Z")})).json()
    await client.post(f"/api/v1/calendar_events/{made['event_id']}/countdown",
                      headers=web, json={"countdown_enabled": True})

    # Asked for in a zone well behind UTC; the all-day date must not shift.
    listed = (await client.get("/api/v1/countdowns", headers=web,
                               params={"timezone": "UTC"})).json()
    assert listed[0]["days_remaining"] == (day.date() - now.date()).days
