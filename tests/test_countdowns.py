"""
Countdowns: the days-remaining view over countdown-enabled calendar events.

Wall-clock dependent behaviour is tested two ways. `_days_remaining` /
`_event_date` are pure functions, so the DST and midnight cases are pinned with
fixed instants there; the endpoint tests then work in dates relative to *now*
so they stay true whenever they are run.
"""
import base64
import datetime as dt
from zoneinfo import ZoneInfo

from sqlalchemy import select

from skylight_local.routers.countdowns import _days_remaining, _event_date

NY = ZoneInfo("America/New_York")


# ---- helpers ----------------------------------------------------------------

def _in_days(n: int, hour: int = 12, tz=NY) -> str:
    """An ISO instant `n` calendar days from today, at `hour` local time."""
    day = dt.datetime.now(tz).date() + dt.timedelta(days=n)
    local = dt.datetime.combine(day, dt.time(hour), tzinfo=tz)
    return local.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _profile(client, hdr, label="Alex"):
    """
    Every event needs a profile (#31), so each test that makes one needs a
    category to hang it on.
    """
    r = await client.post("/hq/categories", headers=hdr, json={"label": label})
    assert r.status_code == 200, r.text
    return int(r.json()["data"]["id"])


async def _set_household_timezone(name: str) -> None:
    from skylight_local import db as dbmod
    from skylight_local.models import Household

    async with dbmod.sessionmaker()() as s:
        household = (await s.execute(select(Household))).scalars().first()
        household.timezone = name
        await s.commit()


async def _event(client, hdr, summary, days_out, *, hour=12, countdown=True,
                 rrule=None, all_day=False, timezone="America/New_York",
                 category_ids=None):
    if category_ids is None:
        category_ids = [await _profile(client, hdr, f"P-{summary}")]
    body = {
        "category_ids": category_ids,
        "summary": summary,
        "starts_at": _in_days(days_out, hour),
        "ends_at": _in_days(days_out, hour + 1) if hour < 23 else None,
        "timezone": timezone,
        "countdown_enabled": countdown,
        "all_day": all_day,
    }
    if rrule:
        body["rrule"] = rrule
    r = await client.post("/hq/calendar_events", headers=hdr, json=body)
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


async def _countdowns(client, hdr, **params):
    r = await client.get("/hq/calendar_events/countdowns", headers=hdr, params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _set_show_countdowns(client, hdr, name, value):
    r = await client.put(f"/hq/frames/{name}/settings", headers=hdr,
                         json={"show_countdowns": value})
    assert r.status_code == 200, r.text


# ---- the day arithmetic, pinned to fixed instants ---------------------------

def test_days_remaining_is_a_calendar_difference_across_midnight():
    """
    23:00 EDT on the 7th → 00:30 EDT on the 8th is 1.5 hours, but one *day*.

    Subtracting the UTC instants and taking `.days` yields 0, which is the bug
    this endpoint has to avoid.
    """
    now = dt.datetime(2026, 8, 8, 3, 0, tzinfo=dt.timezone.utc)      # 23:00 EDT 8/7
    occ = dt.datetime(2026, 8, 8, 4, 30, tzinfo=dt.timezone.utc)     # 00:30 EDT 8/8
    assert (occ - now).days == 0
    assert _days_remaining(occ.astimezone(NY).date(), now.astimezone(NY).date()) == 1


def test_days_remaining_is_unperturbed_by_a_dst_boundary():
    """
    America/New_York leaves DST at 02:00 on 2026-11-01, so the run-up to a
    November event is 25 hours long in one place. Counting dates ignores that;
    counting elapsed time does not.
    """
    now = dt.datetime(2026, 10, 31, 20, 0, tzinfo=dt.timezone.utc)   # 16:00 EDT 10/31
    occ = dt.datetime(2026, 11, 2, 5, 30, tzinfo=dt.timezone.utc)    # 00:30 EST 11/2
    assert (occ - now).days == 1                                     # what UTC says
    assert _days_remaining(occ.astimezone(NY).date(), now.astimezone(NY).date()) == 2

    # And the boundary itself: 23:00 EDT 10/31 → 23:00 EST 11/1 is 25 hours.
    eve = dt.datetime(2026, 11, 1, 3, 0, tzinfo=dt.timezone.utc)
    nxt = dt.datetime(2026, 11, 2, 4, 0, tzinfo=dt.timezone.utc)
    assert _days_remaining(nxt.astimezone(NY).date(), eve.astimezone(NY).date()) == 1


def test_event_date_follows_the_target_zone_for_timed_events():
    class _Ev:
        all_day = False
        timezone = "America/New_York"

    occ = dt.datetime(2026, 8, 8, 4, 30, tzinfo=dt.timezone.utc)     # 00:30 EDT 8/8
    assert _event_date(occ, _Ev(), NY) == dt.date(2026, 8, 8)
    assert _event_date(occ, _Ev(), ZoneInfo("America/Los_Angeles")) \
        == dt.date(2026, 8, 7)                                       # 21:30 PDT 8/7


def test_event_date_for_all_day_events_is_read_in_utc():
    """
    An all-day event is a floating DATE, anchored at UTC midnight, and the
    device reads it back by its UTC date (#25). No viewer's zone may move it.

    This asserted the opposite until 2026-08-07 — it read the date in the
    event's own zone, which was a guess made when the capture turned out to
    contain no all-day events at all. Planting all-day events on the real
    device settled it: UTC midnight renders on the right day, local midnight
    smears across two.
    """
    class _Ev:
        all_day = True
        timezone = "America/New_York"

    occ = dt.datetime(2026, 8, 8, 0, 0, tzinfo=dt.timezone.utc)      # UTC midnight
    for viewer in (NY, ZoneInfo("America/Los_Angeles"), ZoneInfo("Pacific/Auckland")):
        assert _event_date(occ, _Ev(), viewer) == dt.date(2026, 8, 8)


# ---- the endpoint -----------------------------------------------------------

async def test_only_countdown_enabled_events_appear(client, bound):
    _n, _t, hdr = bound
    await _event(client, hdr, "Vacation", 30)
    await _event(client, hdr, "Dentist", 10, countdown=False)

    body = await _countdowns(client, hdr)
    assert [e["attributes"]["summary"] for e in body["data"]] == ["Vacation"]
    assert body["data"][0]["type"] == "calendar_event"
    assert body["data"][0]["attributes"]["countdown_enabled"] is True
    assert "included" in body


async def test_days_remaining_and_ordering(client, bound):
    _n, _t, hdr = bound
    await _event(client, hdr, "Later", 40)
    await _event(client, hdr, "Sooner", 5)
    await _event(client, hdr, "Today", 0)

    body = await _countdowns(client, hdr)
    assert [(e["attributes"]["summary"], e["attributes"]["days_remaining"])
            for e in body["data"]] == [("Today", 0), ("Sooner", 5), ("Later", 40)]


async def test_an_event_later_today_still_counts_as_zero_days(client, bound):
    """Local midnight, not `now`, is the floor — 09:00 today is still today
    when the device asks at 17:00."""
    _n, _t, hdr = bound
    await _event(client, hdr, "Breakfast", 0, hour=0)
    body = await _countdowns(client, hdr)
    assert [e["attributes"]["days_remaining"] for e in body["data"]] == [0]


async def test_past_events_are_excluded(client, bound):
    _n, _t, hdr = bound
    await _event(client, hdr, "Gone", -3)
    await _event(client, hdr, "Yesterday", -1)
    await _event(client, hdr, "Ahead", 2)

    body = await _countdowns(client, hdr)
    assert [e["attributes"]["summary"] for e in body["data"]] == ["Ahead"]


async def test_the_household_zone_shifts_the_day_count(client, bound):
    """
    An event at 00:30 New York is the same instant as 21:30 the previous day in
    Los Angeles, so two zones legitimately disagree about which day it is. The
    *household's* zone is what settles it.
    """
    _n, _t, hdr = bound
    la = ZoneInfo("America/Los_Angeles")
    occ = dt.datetime.fromisoformat(_in_days(3, 0).replace("Z", "+00:00"))
    await _event(client, hdr, "Midnight", 3, hour=0)

    body = await _countdowns(client, hdr)
    assert body["data"][0]["attributes"]["days_remaining"] == 3

    await _set_household_timezone("America/Los_Angeles")
    expected = (occ.astimezone(la).date() - dt.datetime.now(la).date()).days
    body = await _countdowns(client, hdr)
    assert body["data"][0]["attributes"]["days_remaining"] == expected


async def test_the_clients_own_timezone_is_not_trusted(client, bound):
    """
    #38, end to end. Precedence is household → frame → `?timezone=`, which is
    backwards from what it looks like it should be.

    The app sends its own cached zone on this request and that cache is
    demonstrably wrong — a frame minted before activation seeded the column kept
    the client default of `America/Los_Angeles` through a settings write, a
    restart and two reboots, and pushes it back at us on every settings write.
    So neither the query parameter nor the frame's column can decide what
    "today" means.
    """
    name, _t, hdr = bound
    await _event(client, hdr, "Midnight", 3, hour=0)

    baseline = (await _countdowns(client, hdr))["data"][0]["attributes"]["days_remaining"]

    # The app asking in its stale zone changes nothing.
    body = await _countdowns(client, hdr, timezone="America/Los_Angeles")
    assert body["data"][0]["attributes"]["days_remaining"] == baseline

    # Neither does it having overwritten the frame's own column with that value.
    await client.put(f"/hq/frames/{name}/settings", headers=hdr,
                     json={"timezone": "America/Los_Angeles"})
    body = await _countdowns(client, hdr)
    assert body["data"][0]["attributes"]["days_remaining"] == baseline


# ---- show_countdowns windows ------------------------------------------------

async def test_always_shows_everything_ahead(client, bound):
    name, _t, hdr = bound
    await _set_show_countdowns(client, hdr, name, "always")
    await _event(client, hdr, "Soon", 5)
    await _event(client, hdr, "Far", 500)

    body = await _countdowns(client, hdr)
    assert sorted(e["attributes"]["summary"] for e in body["data"]) == ["Far", "Soon"]


async def test_three_month_window_hides_anything_further_out(client, bound):
    name, _t, hdr = bound
    await _set_show_countdowns(client, hdr, name, "3_months")
    await _event(client, hdr, "Inside", 80)
    await _event(client, hdr, "Outside", 120)

    body = await _countdowns(client, hdr)
    assert [e["attributes"]["summary"] for e in body["data"]] == ["Inside"]


async def test_one_month_window_hides_anything_further_out(client, bound):
    name, _t, hdr = bound
    await _set_show_countdowns(client, hdr, name, "1_month")
    await _event(client, hdr, "Inside", 20)
    await _event(client, hdr, "Outside", 45)

    body = await _countdowns(client, hdr)
    assert [e["attributes"]["summary"] for e in body["data"]] == ["Inside"]


async def test_window_is_months_not_a_fixed_day_count(client, bound):
    """
    "1 month prior" is calendar arithmetic: the horizon is 28-31 days out
    depending on the month, and an event on the horizon itself is included.
    """
    from dateutil.relativedelta import relativedelta

    name, _t, hdr = bound
    await _set_show_countdowns(client, hdr, name, "1_month")
    today = dt.datetime.now(NY).date()
    span = ((today + relativedelta(months=1)) - today).days
    await _event(client, hdr, "OnTheEdge", span)
    await _event(client, hdr, "JustPast", span + 1)

    body = await _countdowns(client, hdr)
    assert [e["attributes"]["summary"] for e in body["data"]] == ["OnTheEdge"]


async def test_unknown_show_countdowns_value_shows_everything(client, bound):
    name, _t, hdr = bound
    await _set_show_countdowns(client, hdr, name, "someday_maybe")
    await _event(client, hdr, "Far", 300)

    body = await _countdowns(client, hdr)
    assert [e["attributes"]["summary"] for e in body["data"]] == ["Far"]


# ---- recurrence -------------------------------------------------------------

async def test_recurring_series_counts_down_to_its_next_occurrence(client, bound):
    _n, _t, hdr = bound
    # Started well before today; weekly, so the next occurrence is <= 7 days out.
    await _event(client, hdr, "Swim", -21, rrule="RRULE:FREQ=WEEKLY;INTERVAL=1")

    body = await _countdowns(client, hdr)
    assert len(body["data"]) == 1
    days = body["data"][0]["attributes"]["days_remaining"]
    assert 0 <= days <= 7
    # One entry for the series, and it carries the instance id shape the events
    # endpoint uses so the client can PATCH it.
    assert "-" in body["data"][0]["id"]


async def test_recurring_series_yields_one_entry_not_many(client, bound):
    _n, _t, hdr = bound
    await _event(client, hdr, "Daily", 1, rrule="RRULE:FREQ=DAILY;INTERVAL=1")
    body = await _countdowns(client, hdr)
    assert len(body["data"]) == 1
    assert body["data"][0]["attributes"]["days_remaining"] == 1


async def test_a_fully_past_series_does_not_appear(client, bound):
    _n, _t, hdr = bound
    until = (dt.datetime.now(NY).date() - dt.timedelta(days=2)).strftime("%Y%m%dT000000Z")
    await _event(client, hdr, "Over", -30,
                 rrule=f"RRULE:FREQ=WEEKLY;INTERVAL=1;UNTIL={until}")
    body = await _countdowns(client, hdr)
    assert body["data"] == []


async def test_deleted_occurrence_is_skipped_for_the_next_one(client, bound):
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "Daily", 1, rrule="RRULE:FREQ=DAILY;INTERVAL=1")

    body = await _countdowns(client, hdr)
    instance_id = body["data"][0]["id"]
    assert body["data"][0]["attributes"]["days_remaining"] == 1

    r = await client.delete(f"/hq/calendar_events/{instance_id}", headers=hdr,
                            params={"apply_to": "single"})
    assert r.status_code == 200, r.text

    body = await _countdowns(client, hdr)
    assert body["data"][0]["attributes"]["days_remaining"] == 2
    assert str(eid) in body["data"][0]["id"]


# ---- PATCH ------------------------------------------------------------------

async def test_patch_toggles_the_flag(client, bound):
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "Trip", 12, countdown=False)
    assert (await _countdowns(client, hdr))["data"] == []

    r = await client.patch(f"/hq/calendar_events/{eid}/countdown", headers=hdr,
                           json={"countdown_enabled": True})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["countdown_enabled"] is True
    assert len((await _countdowns(client, hdr))["data"]) == 1

    r = await client.patch(f"/hq/calendar_events/{eid}/countdown", headers=hdr,
                           json={"countdown_enabled": False})
    assert r.json()["data"]["attributes"]["countdown_enabled"] is False
    assert (await _countdowns(client, hdr))["data"] == []


async def test_patch_without_a_value_flips_the_flag(client, bound):
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "Trip", 12, countdown=False)
    r = await client.patch(f"/hq/calendar_events/{eid}/countdown", headers=hdr)
    assert r.json()["data"]["attributes"]["countdown_enabled"] is True
    r = await client.patch(f"/hq/calendar_events/{eid}/countdown", headers=hdr)
    assert r.json()["data"]["attributes"]["countdown_enabled"] is False


async def test_patch_accepts_the_clients_envelope_and_string_booleans(client, bound):
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "Trip", 12, countdown=False)
    r = await client.patch(f"/hq/calendar_events/{eid}/countdown", headers=hdr,
                           json={"data": {"attributes": {"countdown_enabled": "true"}}})
    assert r.json()["data"]["attributes"]["countdown_enabled"] is True

    r = await client.patch(f"/hq/calendar_events/{eid}/countdown", headers=hdr,
                           json={"countdown_enabled": "nope"})
    assert r.status_code == 422


async def test_patch_a_single_occurrence_detaches_it(client, bound):
    _n, _t, hdr = bound
    await _event(client, hdr, "Daily", 1, countdown=False,
                 rrule="RRULE:FREQ=DAILY;INTERVAL=1")
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": _in_days(0), "before": _in_days(10)})
    instance_id = r.json()["data"][0]["id"]

    r = await client.patch(f"/hq/calendar_events/{instance_id}/countdown", headers=hdr,
                           json={"countdown_enabled": True, "apply_to": "single"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["countdown_enabled"] is True

    body = await _countdowns(client, hdr)
    assert len(body["data"]) == 1
    assert body["data"][0]["attributes"]["days_remaining"] == 1


# ---- include ----------------------------------------------------------------

async def test_categories_are_side_loaded(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/categories", headers=hdr, json={"label": "Alex"})
    cid = int(r.json()["data"]["id"])
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Recital", "starts_at": _in_days(9),
        "timezone": "America/New_York", "countdown_enabled": True,
        "category_ids": [cid]})
    assert r.status_code == 200, r.text

    body = await _countdowns(client, hdr)
    assert [c["id"] for c in body["included"]] == [str(cid)]
    assert body["data"][0]["relationships"]["categories"]["data"] == [
        {"id": str(cid), "type": "category"}]

    body = await _countdowns(client, hdr, include="categories")
    assert [c["id"] for c in body["included"]] == [str(cid)]

    body = await _countdowns(client, hdr, include="calendar_account")
    assert body["included"] == []


# ---- conditional GET --------------------------------------------------------

async def test_conditional_get_returns_304(client, bound):
    _n, _t, hdr = bound
    await _event(client, hdr, "Trip", 12)

    r = await client.get("/hq/calendar_events/countdowns", headers=hdr)
    assert r.status_code == 200
    tag = r.headers["ETag"]

    r = await client.get("/hq/calendar_events/countdowns",
                         headers={**hdr, "If-None-Match": tag})
    assert r.status_code == 304
    assert r.headers["ETag"] == tag

    # A change to the payload invalidates the tag.
    await _event(client, hdr, "Another", 3)
    r = await client.get("/hq/calendar_events/countdowns",
                         headers={**hdr, "If-None-Match": tag})
    assert r.status_code == 200
    assert r.headers["ETag"] != tag


# ---- auth / isolation -------------------------------------------------------

async def test_auth_is_required(client, bound):
    _n, _t, hdr = bound
    eid = await _event(client, hdr, "Trip", 12)
    assert (await client.get("/hq/calendar_events/countdowns")).status_code == 401
    assert (await client.patch(
        f"/hq/calendar_events/{eid}/countdown")).status_code == 401
    bad = {"Authorization": "Basic " + base64.b64encode(b"x:nope").decode()}
    assert (await client.get("/hq/calendar_events/countdowns",
                             headers=bad)).status_code == 401


async def test_other_households_countdowns_are_invisible(client, bound, household):
    from skylight_local import db as dbmod
    from skylight_local.models import ActivationCode, CalendarEvent, Household

    _n, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Nextdoor", timezone="America/New_York")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        ev = CalendarEvent(
            household_id=other.id, uid="theirs", summary="Their trip",
            starts_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=9),
            timezone="America/New_York", countdown_enabled=True)
        s.add(ev)
        s.add(ActivationCode(code="654321", household_id=other.id))
        await s.commit()
        await s.refresh(ev)
        foreign_id = ev.id

    await _event(client, hdr, "Ours", 4)
    body = await _countdowns(client, hdr)
    assert [e["attributes"]["summary"] for e in body["data"]] == ["Ours"]

    r = await client.patch(f"/hq/calendar_events/{foreign_id}/countdown", headers=hdr,
                           json={"countdown_enabled": False})
    assert r.status_code == 404

    r = await client.post("/hq/frames/bind",
                          data={"code": "654321", "role": "calendar_or_photo_frame"})
    hdr2 = {"Authorization": "Basic " + base64.b64encode(
        f"x:{r.json()['data']['attributes']['token']}".encode()).decode()}
    body = await _countdowns(client, hdr2)
    assert [e["attributes"]["summary"] for e in body["data"]] == ["Their trip"]


async def test_unknown_event_is_404(client, bound):
    _n, _t, hdr = bound
    r = await client.patch("/hq/calendar_events/999999/countdown", headers=hdr,
                           json={"countdown_enabled": True})
    assert r.status_code == 404


def test_a_stale_client_timezone_does_not_decide_what_today_is():
    """
    #38. The app sends its own cached timezone on this request, and that cache
    is demonstrably wrong: a frame minted before activation seeded the column
    fell back to the client default of `America/Los_Angeles` and kept it through
    a settings write, an app restart and two device reboots. It pushes that
    value back on every `PUT /settings`, so the frame's column gets overwritten
    too.

    The household's zone is the one value the device never writes.
    """
    from skylight_local.models import Frame, Household
    from skylight_local.routers.countdowns import countdown_timezone

    household = Household(id=1, name="Home", timezone="America/New_York")

    # The reported state: the frame's column has been overwritten by the app,
    # and the app is asking with the same stale value.
    stale = Frame(id=1, name="f", household_id=1, timezone="America/Los_Angeles")
    assert countdown_timezone(stale, household, "America/Los_Angeles") \
        == "America/New_York"

    # With no household zone, the frame's is better than the client's.
    assert countdown_timezone(stale, None, "Pacific/Kiritimati") \
        == "America/Los_Angeles"

    # And the client's is used only when there is nothing else at all.
    bare = Frame(id=2, name="g", household_id=1, timezone=None)
    assert countdown_timezone(bare, None, "Europe/London") == "Europe/London"
