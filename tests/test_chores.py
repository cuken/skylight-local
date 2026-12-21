"""
Chores: four classes, rollover, per-day goal.

The interesting behaviour is all at the edges — a `late` chore is derived rather
than stored, `create_multiple` fans one assignment out across profiles, and
completion has to move points into the reward ledger.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.models import Category, Chore, Household, RewardPoint
# From the service, not the router. These are shared with `/api/v1`, and
# importing them through `routers.chores` is what let #83 hide: the router had
# its own copies, so these tests covered a duplicate while the web app ran the
# original. Only the import moved — every assertion below is unchanged.
from skylight_local.services.chores import (
    classify, completion_by_category, promote_late_chores,
    routine_block_for_hour,
)

UTC = dt.timezone.utc
HOUSEHOLD_TZ = ZoneInfo("America/New_York")   # the `household` fixture's timezone


def _today() -> dt.date:
    """Today *in the household's zone* — that's the day the device draws.

    Tests that care about the day boundary itself pass an explicit `now` to
    `promote_late_chores` rather than leaning on the wall clock.
    """
    return dt.datetime.now(UTC).astimezone(HOUSEHOLD_TZ).date()


async def _category(client, hdr, label="Alex"):
    r = await client.post("/hq/categories", headers=hdr, json={"label": label})
    assert r.status_code == 200, r.text
    return int(r.json()["data"]["id"])


def _attrs(payload):
    return {c["attributes"]["summary"]: c["attributes"] for c in payload["data"]}


# --------------------------------------------------------------------------- #
# the four classes
# --------------------------------------------------------------------------- #

async def test_four_classes_round_trip(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today()

    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Timed", "category_id": cid,
        "start": today.isoformat(), "start_time": "13:00"})
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Allday", "category_id": cid, "start": today.isoformat()})
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Anytime", "category_id": cid})

    body = (await client.get("/hq/chores", headers=hdr)).json()
    got = _attrs(body)
    assert got["Timed"]["chore_class"] == "timed"
    assert got["Timed"]["start_time"] == "13:00"
    assert got["Timed"]["start"] == today.isoformat()
    assert got["Allday"]["chore_class"] == "allday"
    assert got["Allday"]["start_time"] is None
    assert got["Anytime"]["chore_class"] == "anytime"
    assert got["Anytime"]["start"] is None
    assert not any(a["is_late"] for a in got.values())


async def test_anytime_persists_outside_any_window(client, bound):
    """An anytime chore has no date, so no window can exclude it."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    await client.post("/hq/chores", headers=hdr,
                      json={"summary": "Anytime", "category_id": cid})
    far = (_today() + dt.timedelta(days=400)).isoformat()
    body = (await client.get(f"/hq/chores?after={far}&before={far}", headers=hdr)).json()
    assert [c["attributes"]["summary"] for c in body["data"]] == ["Anytime"]


async def test_late_is_derived_not_stored(client, bound):
    """`late` is a fourth *class*, but there is no `late` value in the DB."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    yesterday = _today() - dt.timedelta(days=1)
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Overdue", "category_id": cid, "start": yesterday.isoformat()})

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(Chore))).scalars().one()
        assert row.kind == "allday"          # stored class is still allday
        assert row.is_late is False          # not yet promoted

    attrs = _attrs((await client.get("/hq/chores", headers=hdr)).json())["Overdue"]
    assert attrs["is_late"] is True
    assert attrs["chore_class"] == "late"


async def test_classify_unit():
    today = dt.date(2026, 8, 7)
    timed = Chore(summary="t", start=dt.datetime(2026, 8, 7, tzinfo=UTC),
                  start_time="09:00", status="pending")
    allday = Chore(summary="a", start=dt.datetime(2026, 8, 7, tzinfo=UTC),
                   status="pending")
    anytime = Chore(summary="n", start=None, status="pending")
    overdue = Chore(summary="l", start=dt.datetime(2026, 8, 1, tzinfo=UTC),
                    status="pending")
    done = Chore(summary="d", start=dt.datetime(2026, 8, 1, tzinfo=UTC),
                 status="completed")

    assert classify(timed, today=today) == "timed"
    assert classify(allday, today=today) == "allday"
    assert classify(anytime, today=today) == "anytime"
    assert classify(overdue, today=today) == "late"
    # completed-and-in-the-past is history, not a late chore
    assert classify(done, today=today) == "allday"


# --------------------------------------------------------------------------- #
# rollover
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("start_time,expected", [(None, "allday"), ("07:30", "timed")])
async def test_promote_rolls_incomplete_chores_onto_today(app, household, start_time,
                                                          expected):
    now = dt.datetime(2026, 8, 7, 15, 0, tzinfo=UTC)
    async with dbmod.sessionmaker()() as s:
        s.add(Chore(household_id=household.id, category_id=1, summary="Trash",
                    start=dt.datetime(2026, 8, 3, tzinfo=UTC), start_time=start_time,
                    kind=expected))
        await s.commit()

        assert await promote_late_chores(s, household.id, now) == 1
        row = (await s.execute(select(Chore))).scalars().one()
        assert row.start.date() == dt.date(2026, 8, 7)
        assert row.is_late is True
        # a late timed chore keeps its clock, and its *stored* class is untouched
        assert row.start_time == start_time
        assert row.kind == expected
        # ...but what the device sees is `late`, even though it now sits on today
        assert classify(row, today=dt.date(2026, 8, 7)) == "late"
        # clear the breadcrumb and the underlying class shows through again
        row.is_late = False
        assert classify(row, today=dt.date(2026, 8, 7)) == expected

        # idempotent
        assert await promote_late_chores(s, household.id, now) == 0


async def test_promote_leaves_completed_and_future_alone(app, household):
    now = dt.datetime(2026, 8, 7, 15, 0, tzinfo=UTC)
    async with dbmod.sessionmaker()() as s:
        s.add_all([
            Chore(household_id=household.id, category_id=1, summary="Done",
                  start=dt.datetime(2026, 8, 3, tzinfo=UTC), status="completed"),
            Chore(household_id=household.id, category_id=1, summary="Future",
                  start=dt.datetime(2026, 8, 20, tzinfo=UTC)),
            Chore(household_id=household.id, category_id=1, summary="Anytime"),
        ])
        await s.commit()
        assert await promote_late_chores(s, household.id, now) == 0


async def test_promote_never_moves_a_recurring_master(app, household):
    """Moving DTSTART would silently rewrite the whole series."""
    now = dt.datetime(2026, 8, 7, 15, 0, tzinfo=UTC)
    async with dbmod.sessionmaker()() as s:
        s.add(Chore(household_id=household.id, category_id=1, summary="Daily",
                    start=dt.datetime(2026, 8, 1, tzinfo=UTC), recurring=True,
                    recurrence_set="RRULE:FREQ=DAILY;INTERVAL=1"))
        await s.commit()
        assert await promote_late_chores(s, household.id, now) == 0
        row = (await s.execute(select(Chore))).scalars().one()
        assert row.start.date() == dt.date(2026, 8, 1)


async def test_promote_is_scoped_to_one_household(app, household):
    now = dt.datetime(2026, 8, 7, 15, 0, tzinfo=UTC)
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Next door")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        s.add(Chore(household_id=other.id, category_id=1, summary="Theirs",
                    start=dt.datetime(2026, 8, 3, tzinfo=UTC)))
        await s.commit()
        assert await promote_late_chores(s, household.id, now) == 0


async def test_rollover_happens_on_read(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    old = (_today() - dt.timedelta(days=5)).isoformat()
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Stale", "category_id": cid, "start": old})

    attrs = _attrs((await client.get("/hq/chores", headers=hdr)).json())["Stale"]
    assert attrs["start"] == _today().isoformat()
    assert attrs["is_late"] is True


async def test_include_late_false_hides_them_but_still_rolls_them(client, bound):
    """The flag is a display filter; rollover happens either way."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Stale", "category_id": cid,
        "start": (_today() - dt.timedelta(days=2)).isoformat()})
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Fresh", "category_id": cid, "start": _today().isoformat()})

    body = (await client.get("/hq/chores?include_late=false", headers=hdr)).json()
    assert sorted(_attrs(body)) == ["Fresh"]
    assert sorted(_attrs((await client.get("/hq/chores", headers=hdr)).json())) == [
        "Fresh", "Stale"]

    async with dbmod.sessionmaker()() as s:
        rows = {c.summary: (c.is_late, c.start.date()) for c
                in (await s.execute(select(Chore))).scalars()}
    assert rows == {"Stale": (True, _today()), "Fresh": (False, _today())}


async def test_re_dating_a_late_chore_clears_the_flag(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    chore = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Stale", "category_id": cid,
        "start": (_today() - dt.timedelta(days=2)).isoformat()})).json()["data"]
    assert _attrs((await client.get("/hq/chores", headers=hdr)).json()
                  )["Stale"]["is_late"] is True

    r = await client.patch(f"/hq/chores/{chore['id']}", headers=hdr, json={
        "start": (_today() + dt.timedelta(days=1)).isoformat()})
    assert r.json()["data"]["attributes"]["is_late"] is False
    assert r.json()["data"]["attributes"]["chore_class"] == "allday"


# --------------------------------------------------------------------------- #
# per-day completion fraction
# --------------------------------------------------------------------------- #

async def test_completion_fraction_in_meta(client, bound):
    _n, _t, hdr = bound
    a = await _category(client, hdr, "Alex")
    b = await _category(client, hdr, "Bo")
    today = _today().isoformat()

    ids = []
    for i in range(3):
        r = await client.post("/hq/chores", headers=hdr, json={
            "summary": f"A{i}", "category_id": a, "start": today})
        ids.append(r.json()["data"]["id"])
    await client.post("/hq/chores", headers=hdr,
                      json={"summary": "B0", "category_id": b, "start": today})

    await client.patch(f"/hq/chores/{ids[0]}", headers=hdr, json={"status": "completed"})

    meta = (await client.get("/hq/chores", headers=hdr)).json()["meta"]["chore_completion"]
    assert meta["by_category"][str(a)] == {"completed": 1, "total": 3}
    assert meta["by_category"][str(b)] == {"completed": 0, "total": 1}
    assert meta["date"] == today


async def test_a_late_chore_still_counts_toward_the_days_goal(client, bound):
    """The point of rolling it forward: it lands in today's denominator."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today()
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Today", "category_id": cid, "start": today.isoformat()})
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Yesterday", "category_id": cid,
        "start": (today - dt.timedelta(days=3)).isoformat()})

    body = (await client.get("/hq/chores", headers=hdr)).json()
    assert _attrs(body)["Yesterday"]["is_late"] is True
    assert body["meta"]["chore_completion"]["by_category"][str(cid)] == {
        "completed": 0, "total": 2}


async def test_goal_denominator_excludes_other_days_and_up_for_grabs():
    """Unit-level: only today's plate counts."""
    tz = HOUSEHOLD_TZ
    today = dt.date(2026, 8, 7)

    due = Chore(category_id=1, summary="due", status="pending",
                start=dt.datetime(2026, 8, 7, tzinfo=UTC))
    done = Chore(category_id=1, summary="done", status="completed",
                 start=dt.datetime(2026, 8, 7, tzinfo=UTC),
                 completed_at=dt.datetime(2026, 8, 7, 18, tzinfo=UTC))
    tomorrow = Chore(category_id=1, summary="tomorrow", status="pending",
                     start=dt.datetime(2026, 8, 8, tzinfo=UTC))
    grabs = Chore(category_id=1, summary="grabs", status="pending", up_for_grabs=True,
                  start=dt.datetime(2026, 8, 7, tzinfo=UTC))
    open_anytime = Chore(category_id=1, summary="anytime", status="pending")
    old_anytime = Chore(category_id=1, summary="old", status="completed",
                        completed_at=dt.datetime(2026, 7, 1, tzinfo=UTC))

    pairs = [(due, today), (done, today), (tomorrow, dt.date(2026, 8, 8)),
             (grabs, today), (open_anytime, None), (old_anytime, None)]
    assert completion_by_category(pairs, today, tz) == {
        "1": {"completed": 1, "total": 3}}   # due + done + open anytime


# --------------------------------------------------------------------------- #
# recurrence
# --------------------------------------------------------------------------- #

async def test_recurring_expands_into_occurrences(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today()
    r = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Dishes", "category_id": cid, "start": today.isoformat(),
        "start_time": "13:00", "recurring": True,
        "recurrence_set": ["RRULE:FREQ=DAILY;INTERVAL=1"],
        "recurring_until": (today + dt.timedelta(days=3)).isoformat()})
    master = r.json()["data"]["id"]

    data = (await client.get("/hq/chores", headers=hdr)).json()["data"]
    assert len(data) == 4
    assert data[0]["id"] == master                       # the master owns day one
    assert data[1]["id"] == f"{master}-{(today + dt.timedelta(days=1)).isoformat()}"
    assert all(c["attributes"]["series"] == master for c in data)
    assert all(c["attributes"]["chore_class"] == "timed" for c in data)


async def test_completing_one_occurrence_materialises_only_that_day(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today()
    r = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Dishes", "category_id": cid, "start": today.isoformat(),
        "recurring": True, "recurrence_set": ["RRULE:FREQ=DAILY;INTERVAL=1"],
        "recurring_until": (today + dt.timedelta(days=2)).isoformat(),
        "reward_points": 5})
    master = r.json()["data"]["id"]
    tomorrow = (today + dt.timedelta(days=1)).isoformat()

    r = await client.patch(f"/hq/chores/{master}-{tomorrow}", headers=hdr,
                           json={"status": "completed"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["series"] == master

    data = (await client.get("/hq/chores", headers=hdr)).json()["data"]
    by_day = {c["attributes"]["start"]: c["attributes"]["status"] for c in data}
    assert by_day[today.isoformat()] == "pending"
    assert by_day[tomorrow] == "completed"
    assert len(data) == 3               # still three days, not four


@pytest.mark.parametrize("rule,expected", [
    # the chores capture's own spelling: bare, date-only UNTIL
    ("RRULE:FREQ=DAILY;INTERVAL=1;UNTIL=20260829", 5),
    # the meals capture's spelling: UTC UNTIL. dateutil rejects this against a
    # naive DTSTART unless ignoretz=True -- this is the regression.
    ("RRULE:FREQ=DAILY;UNTIL=20260829T000000Z", 5),
    # no RRULE: prefix
    ("FREQ=DAILY;INTERVAL=1;UNTIL=20260829", 5),
    # BYDAY, both UNTIL spellings
    ("RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;UNTIL=20260829", 3),
    ("RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;UNTIL=20260829T000000Z", 3),
    # COUNT instead of UNTIL
    ("RRULE:FREQ=DAILY;COUNT=4", 4),
])
def test_rrule_accepts_both_until_spellings(rule, expected):
    """
    Regression: a UTC `UNTIL` used to raise, and `_expand` swallowed it into
    `[]` -- so the chore silently vanished off the chart instead of erroring.

    Both spellings occur in the captures (chores has the bare form, meals has
    the UTC form), so both have to parse. Anchored on a Monday so BYDAY counts
    are stable.
    """
    from skylight_local.services.chores import rule_for

    monday = dt.date(2026, 8, 3)
    occurrences = rule_for(rule, monday).between(
        dt.datetime(2026, 8, 3), dt.datetime(2026, 8, 7, 23, 59), inc=True)
    assert len(occurrences) == expected


async def test_recurring_chore_with_utc_until_actually_expands(client, bound):
    """The end-to-end version of the above: it must reach the wire, not vanish."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today()
    until = today + dt.timedelta(days=2)
    r = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Dishes", "category_id": cid, "start": today.isoformat(),
        "recurring": True,
        "recurrence_set": [f"RRULE:FREQ=DAILY;UNTIL={until:%Y%m%d}T000000Z"]})
    assert r.status_code == 200, r.text

    data = (await client.get("/hq/chores", headers=hdr)).json()["data"]
    assert [c["attributes"]["start"] for c in data] == [
        today.isoformat(),
        (today + dt.timedelta(days=1)).isoformat(),
        until.isoformat(),
    ]


async def test_unparseable_recurrence_set_is_rejected_at_write_time(client, bound):
    """Better a 422 than a chore that quietly never appears."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    r = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Nope", "category_id": cid, "start": _today().isoformat(),
        "recurring": True, "recurrence_set": ["RRULE:FREQ=NEVERLY;BANANA=1"]})
    assert r.status_code == 422, r.text
    assert (await client.get("/hq/chores", headers=hdr)).json()["data"] == []


async def test_deleting_one_occurrence_keeps_the_series(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today()
    master = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Dishes", "category_id": cid, "start": today.isoformat(),
        "recurring": True, "recurrence_set": ["RRULE:FREQ=DAILY;INTERVAL=1"],
        "recurring_until": (today + dt.timedelta(days=2)).isoformat()})
    ).json()["data"]["id"]
    tomorrow = (today + dt.timedelta(days=1)).isoformat()

    assert (await client.delete(f"/hq/chores/{master}-{tomorrow}",
                                headers=hdr)).status_code == 200
    data = (await client.get("/hq/chores", headers=hdr)).json()["data"]
    assert [c["attributes"]["start"] for c in data] == [
        today.isoformat(), (today + dt.timedelta(days=2)).isoformat()]


# --------------------------------------------------------------------------- #
# create_multiple / group
# --------------------------------------------------------------------------- #

async def test_create_multiple_makes_n_rows_sharing_a_group(client, bound):
    _n, _t, hdr = bound
    ids = [await _category(client, hdr, n) for n in ("Alex", "Bo", "Cy")]
    r = await client.post("/hq/chores/create_multiple", headers=hdr, json={
        "summary": "Set the table", "category_ids": ids,
        "start": _today().isoformat()})
    assert r.status_code == 200, r.text
    data = r.json()["data"]

    assert len(data) == 3
    assert {int(c["relationships"]["category"]["data"]["id"]) for c in data} == set(ids)
    groups = {c["attributes"]["group"] for c in data}
    assert len(groups) == 1
    assert groups == {r.json()["meta"]["group"]}
    # each profile ticks off their own row, so the ids differ
    assert len({c["id"] for c in data}) == 3


async def test_completing_one_of_a_group_leaves_the_others(client, bound):
    _n, _t, hdr = bound
    ids = [await _category(client, hdr, n) for n in ("Alex", "Bo")]
    data = (await client.post("/hq/chores/create_multiple", headers=hdr, json={
        "summary": "Set the table", "category_ids": ids,
        "start": _today().isoformat()})).json()["data"]

    await client.patch(f"/hq/chores/{data[0]['id']}", headers=hdr,
                       json={"status": "completed"})
    got = (await client.get("/hq/chores", headers=hdr)).json()
    statuses = sorted(c["attributes"]["status"] for c in got["data"])
    assert statuses == ["completed", "pending"]
    assert got["meta"]["chore_completion"]["by_category"] == {
        str(ids[0]): {"completed": 1, "total": 1},
        str(ids[1]): {"completed": 0, "total": 1},
    }


async def test_delete_scope_group_removes_the_whole_assignment(client, bound):
    _n, _t, hdr = bound
    ids = [await _category(client, hdr, n) for n in ("Alex", "Bo")]
    data = (await client.post("/hq/chores/create_multiple", headers=hdr, json={
        "summary": "Set the table", "category_ids": ids})).json()["data"]

    r = await client.request("DELETE", f"/hq/chores/{data[0]['id']}", headers=hdr,
                             json={"scope": "group"})
    assert r.status_code == 200
    assert (await client.get("/hq/chores", headers=hdr)).json()["data"] == []


# --------------------------------------------------------------------------- #
# stars
# --------------------------------------------------------------------------- #

async def test_completion_awards_stars_to_the_ledger(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    chore = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Vacuum", "category_id": cid, "start": _today().isoformat(),
        "reward_points": 7})).json()["data"]
    assert chore["attributes"]["reward_points"] == 7

    r = await client.patch(f"/hq/chores/{chore['id']}", headers=hdr,
                           json={"status": "completed"})
    assert r.json()["data"]["attributes"]["completed_at"] is not None
    assert r.json()["data"]["attributes"]["completed_on"] is not None

    async with dbmod.sessionmaker()() as s:
        points = (await s.execute(select(RewardPoint))).scalars().all()
    assert [(p.delta, p.category_id, p.chore_id) for p in points] == [
        (7, cid, int(chore["id"]))]


async def test_completing_twice_awards_once(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    chore = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Vacuum", "category_id": cid, "reward_points": 7})).json()["data"]
    for _ in range(2):
        await client.patch(f"/hq/chores/{chore['id']}", headers=hdr,
                           json={"status": "completed"})
    async with dbmod.sessionmaker()() as s:
        assert len((await s.execute(select(RewardPoint))).scalars().all()) == 1


async def test_uncompleting_writes_a_compensating_row(client, bound):
    """The ledger is auditable, so reversal is a negative row, not a delete."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    chore = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Vacuum", "category_id": cid, "reward_points": 7})).json()["data"]
    await client.patch(f"/hq/chores/{chore['id']}", headers=hdr,
                       json={"completed": True})
    r = await client.patch(f"/hq/chores/{chore['id']}", headers=hdr,
                           json={"completed": False})
    assert r.json()["data"]["attributes"]["completed_at"] is None

    async with dbmod.sessionmaker()() as s:
        deltas = [p.delta for p in (await s.execute(select(RewardPoint))).scalars()]
    assert deltas == [7, -7]
    assert sum(deltas) == 0


async def test_deleting_a_chore_keeps_its_points(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    chore = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Vacuum", "category_id": cid, "reward_points": 4})).json()["data"]
    await client.patch(f"/hq/chores/{chore['id']}", headers=hdr,
                       json={"status": "completed"})
    assert (await client.delete(f"/hq/chores/{chore['id']}",
                                headers=hdr)).status_code == 200

    async with dbmod.sessionmaker()() as s:
        points = (await s.execute(select(RewardPoint))).scalars().all()
    assert [(p.delta, p.chore_id) for p in points] == [(4, None)]


# --------------------------------------------------------------------------- #
# up for grabs
# --------------------------------------------------------------------------- #

async def test_up_for_grabs_is_opt_in_and_off_the_goal(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today().isoformat()
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Mine", "category_id": cid, "start": today})
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Anyone?", "category_id": cid, "start": today,
        "up_for_grabs": True})

    body = (await client.get("/hq/chores", headers=hdr)).json()
    assert sorted(_attrs(body)) == ["Mine"]
    assert body["meta"]["chore_completion"]["by_category"][str(cid)]["total"] == 1

    body = (await client.get("/hq/chores?include_up_for_grabs=true", headers=hdr)).json()
    assert sorted(_attrs(body)) == ["Anyone?", "Mine"]
    # still not counted against anybody's day
    assert body["meta"]["chore_completion"]["by_category"][str(cid)]["total"] == 1


# --------------------------------------------------------------------------- #
# conditional GET
# --------------------------------------------------------------------------- #

async def test_etag_round_trip_gives_304(client, bound):
    """21 of 24 captured `GET /hq/chores` calls are answered 304."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Vacuum", "category_id": cid, "start": _today().isoformat()})

    first = await client.get("/hq/chores", headers=hdr)
    assert first.status_code == 200
    tag = first.headers["etag"]
    assert tag.startswith('"')

    again = await client.get("/hq/chores", headers={**hdr, "If-None-Match": tag})
    assert again.status_code == 304
    assert again.headers["etag"] == tag
    assert again.content == b""


async def test_etag_changes_when_a_chore_changes(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    chore = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Vacuum", "category_id": cid,
        "start": _today().isoformat()})).json()["data"]
    tag = (await client.get("/hq/chores", headers=hdr)).headers["etag"]

    await client.patch(f"/hq/chores/{chore['id']}", headers=hdr,
                       json={"status": "completed"})
    fresh = await client.get("/hq/chores", headers={**hdr, "If-None-Match": tag})
    assert fresh.status_code == 200
    assert fresh.headers["etag"] != tag


async def test_etag_is_per_query_not_per_household(client, bound):
    """Different windows are different documents, so they can't share a tag."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "Later", "category_id": cid,
        "start": (_today() + dt.timedelta(days=10)).isoformat()})

    wide = (await client.get("/hq/chores", headers=hdr)).headers["etag"]
    narrow = await client.get(
        f"/hq/chores?before={_today().isoformat()}",
        headers={**hdr, "If-None-Match": wide})
    assert narrow.status_code == 200
    assert narrow.headers["etag"] != wide


async def test_rollover_runs_before_the_etag_check(client, bound):
    """
    A conditional request must still roll chores forward.

    A panel that polls all night carrying yesterday's tag would otherwise never
    roll anything onto the new day. (Rolling always changes the document, so the
    response here is a 200 -- the point is that the roll happened at all on a
    request the client expected to be cheap.)
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    tag = (await client.get("/hq/chores", headers=hdr)).headers["etag"]

    # Slip a stale chore in behind the client's back, then replay its old tag.
    async with dbmod.sessionmaker()() as s:
        s.add(Chore(household_id=1, category_id=cid, summary="Stale",
                    start=dt.datetime(2026, 1, 1, tzinfo=UTC)))
        await s.commit()

    r = await client.get("/hq/chores", headers={**hdr, "If-None-Match": tag})
    assert r.status_code == 200          # content changed, so not a 304
    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(Chore))).scalars().one()
    assert (row.is_late, row.start.date()) == (True, _today())


async def test_wildcard_if_none_match(client, bound):
    _n, _t, hdr = bound
    r = await client.get("/hq/chores", headers={**hdr, "If-None-Match": "*"})
    assert r.status_code == 304


# --------------------------------------------------------------------------- #
# search
# --------------------------------------------------------------------------- #

async def test_search(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    for summary, desc in (("Walk the dog", None), ("Feed cat", "the dog food is out"),
                          ("Homework", None)):
        await client.post("/hq/chores", headers=hdr, json={
            "summary": summary, "category_id": cid, "description": desc})

    body = (await client.get("/hq/chores/search?q=dog", headers=hdr)).json()
    assert sorted(_attrs(body)) == ["Feed cat", "Walk the dog"]
    assert body["meta"]["total"] == 2

    assert (await client.get("/hq/chores/search?q=", headers=hdr)).json()["data"] == []


async def test_search_is_household_scoped(client, bound, household):
    _n, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Next door")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        s.add(Chore(household_id=other.id, category_id=1, summary="Their dog"))
        await s.commit()
    body = (await client.get("/hq/chores/search?q=dog", headers=hdr)).json()
    assert body["data"] == []


# --------------------------------------------------------------------------- #
# validation, auth, ownership
# --------------------------------------------------------------------------- #

async def test_destroy_multiple(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    ids = [(await client.post("/hq/chores", headers=hdr, json={
        "summary": f"C{i}", "category_id": cid})).json()["data"]["id"] for i in range(3)]

    r = await client.post("/hq/chores/destroy_multiple", headers=hdr,
                          json={"ids": ids[:2]})
    assert r.status_code == 200
    assert r.json()["meta"]["destroyed"] == 2
    body = (await client.get("/hq/chores", headers=hdr)).json()
    assert sorted(_attrs(body)) == ["C2"]


async def test_summary_is_required(client, bound):
    """
    A category is *not* — see the Up For Grabs tests below. This used to assert
    that a chore without one was a 422, which is the bug #158 was about: it made
    the device's own "failed to create tasks" the correct behaviour.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    assert (await client.post("/hq/chores", headers=hdr,
                              json={"summary": "  ", "category_id": cid})
            ).status_code == 422
    assert (await client.post("/hq/chores/create_multiple", headers=hdr,
                              json={"summary": "  ", "category_ids": [cid]})
            ).status_code == 422
    # ...and an empty `category_ids` is **not** an error here either (#238).
    # This line used to assert 422, which is the same fossil the docstring
    # above describes: #158 corrected `/hq/chores` and left this one pinning
    # the old behaviour, so the panel could not add a chore for nobody.
    assert (await client.post("/hq/chores/create_multiple", headers=hdr,
                              json={"summary": "x", "category_ids": []})
            ).status_code == 200


@pytest.mark.parametrize("method,path", [
    ("get", "/hq/chores"),
    ("get", "/hq/chores/search?q=x"),
    ("post", "/hq/chores"),
    ("post", "/hq/chores/create_multiple"),
    ("patch", "/hq/chores/1"),
    ("delete", "/hq/chores/1"),
    ("post", "/hq/chores/destroy_multiple"),
])
async def test_auth_required(client, bound, method, path):
    r = await client.request(method.upper(), path, json={})
    assert r.status_code == 401, r.text


async def test_other_households_chore_is_404(client, bound, household):
    _n, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Next door")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        theirs = Chore(household_id=other.id, category_id=1, summary="Theirs")
        s.add(theirs)
        await s.commit()
        await s.refresh(theirs)
        foreign = theirs.id

    assert (await client.patch(f"/hq/chores/{foreign}", headers=hdr,
                               json={"summary": "mine now"})).status_code == 404
    assert (await client.delete(f"/hq/chores/{foreign}", headers=hdr)).status_code == 404
    assert (await client.patch("/hq/chores/999999", headers=hdr,
                               json={"summary": "x"})).status_code == 404
    # and it never leaks into our list
    assert (await client.get("/hq/chores", headers=hdr)).json()["data"] == []


async def test_cannot_assign_to_another_households_category(client, bound):
    _n, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Next door")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        cat = Category(household_id=other.id, label="Theirs")
        s.add(cat)
        await s.commit()
        await s.refresh(cat)
        foreign = cat.id

    assert (await client.post("/hq/chores", headers=hdr, json={
        "summary": "x", "category_id": foreign})).status_code == 404
    assert (await client.post("/hq/chores/create_multiple", headers=hdr, json={
        "summary": "x", "category_ids": [foreign]})).status_code == 404


async def test_wire_shape_matches_the_capture(client, bound):
    """Attribute names come from the live `GET /hq/chores` capture."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    await client.post("/hq/chores", headers=hdr, json={
        "summary": "A simple task", "description": "Finish a task",
        "category_id": cid, "start": _today().isoformat(), "start_time": "13:00"})
    chore = (await client.get("/hq/chores", headers=hdr)).json()["data"][0]

    assert chore["type"] == "chore"
    assert isinstance(chore["id"], str)
    captured = {"id", "group", "series", "summary", "description", "status", "start",
                "recurring_until", "recurrence_set", "completed_on", "completed_at",
                "reward_points", "emoji_icon", "routine", "position", "timer_seconds",
                "renewal_unit", "renewal_interval", "origin", "start_time",
                "up_for_grabs", "recurring"}
    assert captured <= set(chore["attributes"])
    assert set(chore["relationships"]) == {
        "category", "completed_category", "linked_task_group", "habit_tracker"}
    assert chore["relationships"]["category"]["data"] == {
        "id": str(cid), "type": "category"}


# --------------------------------------------------------------------------- #
# ticking off from the panel — `PUT /hq/chores/{series}/completions` (#79)
# --------------------------------------------------------------------------- #

async def test_panel_completion_body_from_the_device(client, bound):
    """
    The exact body the frame sends, taken from the deployed instance's log.

    Every one of these was a 422 in production: the device spells the status
    `complete`, and we only accepted `completed`. The web app kept working
    throughout because it sends our spelling — which is what made this look like
    a device fault rather than ours.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today()
    chore = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Kids Laundry", "category_id": cid,
        "start": today.isoformat()})).json()["data"]["id"]

    r = await client.put(f"/hq/chores/{chore}/completions", headers=hdr, json={
        "status": "complete", "completed_on": today.isoformat()})

    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["status"] == "completed"


async def test_panel_can_untick(client, bound):
    """`incomplete` is the same spelling problem in the other direction."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today()
    chore = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Dishes", "category_id": cid,
        "start": today.isoformat()})).json()["data"]["id"]

    await client.put(f"/hq/chores/{chore}/completions", headers=hdr,
                     json={"status": "complete"})
    r = await client.put(f"/hq/chores/{chore}/completions", headers=hdr,
                         json={"status": "incomplete"})

    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["status"] == "pending"


async def test_a_genuinely_unknown_status_is_still_rejected(client, bound):
    """Accepting the device's spellings is not the same as accepting anything."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    chore = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Dishes", "category_id": cid})).json()["data"]["id"]

    r = await client.put(f"/hq/chores/{chore}/completions", headers=hdr,
                         json={"status": "compleeted"})
    assert r.status_code == 422


async def test_instance_date_picks_the_occurrence_not_the_day_it_was_ticked(
        client, bound):
    """
    Ticking Tuesday's chore off on Wednesday, which is what the calendar is for.

    The body carries both dates and they mean different things: `instance_date`
    is which occurrence, `completed_on` is when the tap happened. Reading the
    second one completes the wrong day and leaves the real one to roll forward
    as late — invisible while you only ever tick things off on their own day.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today()
    yesterday = today - dt.timedelta(days=1)

    master = (await client.post("/hq/chores", headers=hdr, json={
        "summary": "Feed the cat", "category_id": cid,
        "start": yesterday.isoformat(), "recurring": True,
        "recurrence_set": ["RRULE:FREQ=DAILY;INTERVAL=1"],
        "recurring_until": (today + dt.timedelta(days=2)).isoformat(),
    })).json()["data"]["id"]

    r = await client.put(f"/hq/chores/{master}/completions", headers=hdr, json={
        "status": "complete",
        "instance_date": yesterday.isoformat(),   # the occurrence being ticked
        "completed_on": today.isoformat(),        # when the tap happened
    })
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        done = (await s.execute(
            select(Chore).where(Chore.status == "completed"))).scalars().all()
    assert [c.start.date() for c in done] == [yesterday]


# ---- Up For Grabs is the absence of an owner (#158) -------------------------
#
# It used to be a flag *beside* a mandatory owner, which meant the state could
# not be created at all: the device omits the category when nobody is taking a
# task, and the create refused with "category_id is required." — surfacing on
# the panel as "failed to create tasks".

async def test_a_task_with_no_owner_is_created_up_for_grabs(client, bound):
    """The device's own create, and the exact request that used to 400."""
    _n, _t, hdr = bound
    r = await client.post("/hq/chores", headers=hdr, json={"summary": "Anyone?"})
    assert r.status_code == 200, r.text

    attrs = r.json()["data"]["attributes"]
    assert attrs["up_for_grabs"] is True
    assert r.json()["data"]["relationships"]["category"]["data"] is None


async def test_an_empty_category_is_no_owner_not_an_error(client, bound):
    """
    Form bodies send the key with an empty value. The update path already read
    that as "no profile named"; the create refused it.
    """
    _n, _t, hdr = bound
    r = await client.post("/hq/chores", headers=hdr,
                          json={"summary": "Anyone?", "category_id": ""})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["up_for_grabs"] is True


async def test_asking_for_up_for_grabs_gives_up_the_owner(client, bound):
    """
    The contradiction this issue was about: flagged *and* assigned. The service
    already refused to count such a chore as anybody's work, so it showed under
    a name on the device while being nobody's. One fact, one representation.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    r = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Anyone?", "category_id": cid, "up_for_grabs": True})

    assert r.status_code == 200, r.text
    assert r.json()["data"]["relationships"]["category"]["data"] is None
    assert r.json()["data"]["attributes"]["up_for_grabs"] is True


async def test_claiming_a_task_takes_it_off_the_board(client, bound):
    """Somebody takes it: the owner arrives and the flag goes, together."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    made = (await client.post("/hq/chores", headers=hdr,
                              json={"summary": "Anyone?"})).json()

    r = await client.patch(f"/hq/chores/{made['data']['id']}", headers=hdr,
                           json={"category_id": cid})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["up_for_grabs"] is False
    assert r.json()["data"]["relationships"]["category"]["data"]["id"] == str(cid)


async def test_putting_a_task_back_on_the_board_releases_it(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    made = (await client.post("/hq/chores", headers=hdr,
                              json={"summary": "Mine", "category_id": cid})).json()

    r = await client.patch(f"/hq/chores/{made['data']['id']}", headers=hdr,
                           json={"up_for_grabs": True})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["relationships"]["category"]["data"] is None


async def test_renaming_an_owned_task_does_not_release_it(client, bound):
    """
    The guard on the invariant. `apply_fields` is shared by every write, so
    recomputing ownership on a write that never mentioned it would quietly
    unassign a chore on a rename.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    made = (await client.post("/hq/chores", headers=hdr,
                              json={"summary": "Mine", "category_id": cid})).json()

    r = await client.patch(f"/hq/chores/{made['data']['id']}", headers=hdr,
                           json={"summary": "Still mine"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["up_for_grabs"] is False
    assert r.json()["data"]["relationships"]["category"]["data"]["id"] == str(cid)


# --------------------------------------------------------------------------- #
# a routine the device names only by its hour (#215)
# --------------------------------------------------------------------------- #

def test_an_hour_picks_its_block_nearest_wins():
    """
    The client files a chore into a period by comparing hours, so 07:00 is a
    morning routine to the device and must be one here.
    """
    assert routine_block_for_hour(6) == "morning"
    assert routine_block_for_hour(7) == "morning"
    assert routine_block_for_hour(14) == "afternoon"
    assert routine_block_for_hour(20) == "evening"
    assert routine_block_for_hour(23) == "evening"


async def test_editing_a_chore_into_a_routine_on_the_device(client, bound):
    """
    The reported bug: "Hooked on Phonics" stayed a chore.

    The frame says "morning routine" by putting BYHOUR=6 in the rule and
    nothing else. Stored verbatim that hour is invisible — `classify()` reads
    `start_time` and the serialiser sends `routine_block`, and neither looks
    inside the rule — so the edit appeared to do nothing at all.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    today = _today()
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Hooked on Phonics", "category_id": cid,
        "start": today.isoformat()})
    chore_id = made.json()["data"]["id"]

    # The shape the frame actually sent, taken off the row it produced in
    # production: the rule carries the hour, and nothing names the block.
    r = await client.patch(f"/hq/chores/{chore_id}", headers=hdr, json={
        "recurring": True,
        "recurrence_set": "RRULE:FREQ=DAILY;INTERVAL=1;BYHOUR=6"})
    assert r.status_code == 200, r.text

    got = _attrs((await client.get("/hq/chores", headers=hdr)).json())
    a = got["Hooked on Phonics"]
    assert a["routine"] is True, "the device gets no other signal"
    assert a["start_time"] == "06:00", "which period it lands in is the hour"

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(
            select(Chore).where(Chore.summary == "Hooked on Phonics"))
        ).scalars().first()
    assert "BYHOUR" not in (row.recurrence_set or ""), \
        "the hour lives in start_time now; two copies can disagree (#158)"
    assert row.recurring is True


async def test_an_explicit_block_beats_the_rule(client, bound):
    """An author naming the block outranks anything inferred from BYHOUR."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Explicit", "category_id": cid,
        "start": _today().isoformat()})
    await client.patch(f"/hq/chores/{made.json()['data']['id']}", headers=hdr,
                       json={"routine_block": "evening",
                             "recurrence_set": "RRULE:FREQ=DAILY;BYHOUR=6"})
    got = _attrs((await client.get("/hq/chores", headers=hdr)).json())
    assert got["Explicit"]["routine"] is True
    assert got["Explicit"]["start_time"] == "20:00"


async def test_an_explicit_time_is_not_overridden(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Timed too", "category_id": cid,
        "start": _today().isoformat()})
    await client.patch(f"/hq/chores/{made.json()['data']['id']}", headers=hdr,
                       json={"start_time": "09:30",
                             "recurrence_set": "RRULE:FREQ=DAILY;BYHOUR=6"})
    got = _attrs((await client.get("/hq/chores", headers=hdr)).json())
    assert got["Timed too"]["start_time"] == "09:30"
    assert got["Timed too"]["routine"] is False


async def test_two_hours_are_not_one_block(client, bound):
    """
    Guessing between them would file the chore under a period the device
    disagrees with, so the rule is left exactly as sent.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Twice", "category_id": cid, "start": _today().isoformat()})
    await client.patch(f"/hq/chores/{made.json()['data']['id']}", headers=hdr,
                       json={"recurrence_set": "RRULE:FREQ=DAILY;BYHOUR=6,14"})
    got = _attrs((await client.get("/hq/chores", headers=hdr)).json())
    assert got["Twice"]["routine"] is False

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(
            select(Chore).where(Chore.summary == "Twice"))).scalars().first()
    assert "BYHOUR=6,14" in row.recurrence_set


async def test_a_rule_without_an_hour_is_untouched(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Plain", "category_id": cid, "start": _today().isoformat()})
    await client.patch(f"/hq/chores/{made.json()['data']['id']}", headers=hdr,
                       json={"recurrence_set": "RRULE:FREQ=WEEKLY;BYDAY=MO"})
    got = _attrs((await client.get("/hq/chores", headers=hdr)).json())
    assert got["Plain"]["routine"] is False
    assert got["Plain"]["start_time"] is None


# --------------------------------------------------------------------------- #
# claiming an Up For Grabs chore by ticking it (#217)
# --------------------------------------------------------------------------- #

async def test_ticking_an_up_for_grabs_chore_claims_it(client, bound):
    """
    The reported bug: "Empty the Dishwasher" could not be completed.

    An unowned chore with a star value took `reward_points.category_id`
    (NOT NULL) an owner of None and 500'd, so the panel said "Chore status
    could not be changed!" — for every starred chore in the column, not one.
    """
    _n, _t, hdr = bound
    riley = await _category(client, hdr, "Riley")
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Empty the Dishwasher", "up_for_grabs": True,
        "reward_points": 1, "start": _today().isoformat()})
    cid = made.json()["data"]["id"]

    # The body the panel actually sent, off the failing production request.
    r = await client.put(f"/hq/chores/{cid}/completions", headers=hdr, json={
        "status": "complete", "category_id": riley,
        "completed_on": _today().isoformat(),
        "instance_date": _today().isoformat(), "instance_time": "06:00"})
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(Chore).where(
            Chore.summary == "Empty the Dishwasher"))).scalars().first()
        points = (await s.execute(select(RewardPoint))).scalars().all()
    assert row.status == "completed"
    assert row.category_id == riley, "ticking it is how you claim it"
    assert row.up_for_grabs is False, "owned and up-for-grabs cannot both hold"
    assert [(p.category_id, p.delta) for p in points] == [(riley, 1)], \
        "the point goes to whoever claimed it"


async def test_completing_someone_elses_chore_does_not_reassign_it(client, bound):
    """Recording that it got done is not the same as taking it over."""
    _n, _t, hdr = bound
    alex = await _category(client, hdr, "Alex")
    riley = await _category(client, hdr, "Riley")
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Alex's job", "category_id": alex, "reward_points": 3,
        "start": _today().isoformat()})

    r = await client.put(f"/hq/chores/{made.json()['data']['id']}/completions",
                         headers=hdr, json={"status": "complete",
                                            "category_id": riley})
    assert r.status_code == 200

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(Chore).where(
            Chore.summary == "Alex's job"))).scalars().first()
        points = (await s.execute(select(RewardPoint))).scalars().all()
    assert row.category_id == alex
    assert [(p.category_id, p.delta) for p in points] == [(alex, 3)]


async def test_an_unclaimed_tick_still_lands(client, bound):
    """
    No claimant and no owner: the tick must still work. Losing a point nobody
    can be credited with beats refusing to mark the chore done.
    """
    _n, _t, hdr = bound
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Nobody's", "up_for_grabs": True, "reward_points": 5,
        "start": _today().isoformat()})

    r = await client.put(f"/hq/chores/{made.json()['data']['id']}/completions",
                         headers=hdr, json={"status": "complete"})
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(Chore).where(
            Chore.summary == "Nobody's"))).scalars().first()
        assert (await s.execute(select(RewardPoint))).scalars().all() == []
    assert row.status == "completed"


# --------------------------------------------------------------------------- #
# a claimed occurrence still belongs to its master (#219)
# --------------------------------------------------------------------------- #

async def _tick(client, hdr, wire_id, category_id=None):
    body = {"status": "complete", "instance_date": _today().isoformat()}
    if category_id is not None:
        body["category_id"] = category_id
    r = await client.put(f"/hq/chores/{wire_id}/completions", headers=hdr, json=body)
    assert r.status_code == 200, r.text
    return r


async def test_claiming_a_recurring_chore_removes_it_from_the_list(client, bound):
    """
    The reported bug: the dishwasher was ticked, took the star, and stayed on
    the panel anyway.

    Claiming moves the override to whoever claimed it. While the owner was part
    of the override's identity the master no longer recognised it, so it went
    on generating a *pending* occurrence for the same day beside the completed
    one — the chore was done and would not go away.
    """
    _n, _t, hdr = bound
    riley = await _category(client, hdr, "Riley")
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Empty the Dishwasher", "up_for_grabs": True,
        "reward_points": 1, "start": _today().isoformat(),
        "recurring": True, "recurrence_set": "RRULE:FREQ=DAILY"})
    await _tick(client, hdr, made.json()["data"]["id"], riley)

    # As the panel asks for it: the Up For Grabs column is the whole point, and
    # the default list hides those rows -- which is what let an earlier version
    # of this test pass against the bug.
    listed = (await client.get("/hq/chores?include_up_for_grabs=true",
                               headers=hdr)).json()["data"]
    got = [c for c in listed
           if c["attributes"]["summary"] == "Empty the Dishwasher"
           and c["attributes"]["start"] == _today().isoformat()]
    assert len(got) == 1, f"the day is shown twice: {got}"
    assert got[0]["attributes"]["status"] == "completed"


async def test_ticking_twice_does_not_make_a_second_row(client, bound):
    """
    Each tap materialises the occurrence. Looking it up by owner missed the one
    already there — so tapping again (which is what you do when nothing seems
    to happen) quietly wrote another row for the same day.
    """
    _n, _t, hdr = bound
    riley = await _category(client, hdr, "Riley")
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Twice tapped", "up_for_grabs": True, "reward_points": 1,
        "start": _today().isoformat(),
        "recurring": True, "recurrence_set": "RRULE:FREQ=DAILY"})
    wire = made.json()["data"]["id"]
    await _tick(client, hdr, wire, riley)
    await _tick(client, hdr, wire, riley)

    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(Chore).where(
            Chore.summary == "Twice tapped", Chore.recurring.is_(False)))
        ).scalars().all()
        points = (await s.execute(select(RewardPoint))).scalars().all()
    assert len(rows) == 1, f"one occurrence per day, got {len(rows)}"
    assert len(points) == 1, "and it must not be paid for twice"


async def test_each_profile_keeps_its_own_occurrence(client, bound):
    """
    The guard on dropping the owner from the key: `create_multiple` fans one
    chore across profiles, and one of them ticking it must not tick everyone's.
    That is safe because `create_many` gives each row its own `series` and
    shares only the `group` — this test is what says so.
    """
    _n, _t, hdr = bound
    alex = await _category(client, hdr, "Alex")
    riley = await _category(client, hdr, "Riley")
    r = await client.post("/hq/chores/create_multiple", headers=hdr, json={
        "summary": "Make Bed", "category_ids": [alex, riley],
        "reward_points": 1, "start": _today().isoformat(),
        "recurring": True, "recurrence_set": "RRULE:FREQ=DAILY"})
    assert r.status_code == 200, r.text
    mine = r.json()["data"][0]["id"]

    await _tick(client, hdr, mine)

    def owner(c):
        rel = (c.get("relationships") or {}).get("category") or {}
        return ((rel.get("data") or {}) or {}).get("id")

    got = {owner(c): c["attributes"]["status"]
           for c in (await client.get("/hq/chores", headers=hdr)).json()["data"]
           if c["attributes"]["summary"] == "Make Bed"
           and c["attributes"]["start"] == _today().isoformat()}
    assert len(got) == 2, f"both profiles still listed: {got}"
    assert sorted(got.values()) == ["completed", "pending"], \
        "only the profile that ticked it is done"


# --------------------------------------------------------------------------- #
# adding a chore nobody owns, from the panel (#238)
# --------------------------------------------------------------------------- #

async def test_create_multiple_with_nobody_makes_one_unowned_chore(client, bound):
    """
    Reported live: "I'm trying to add a chore on the frame and getting an
    error." The panel posts `create_multiple` whether or not a profile is
    picked, and with none picked the server answered 422 "category_ids is
    required" — so adding a household chore, the ordinary case, failed outright.

    Nobody named is not a malformed request. It is Up For Grabs (#158).
    """
    _n, _t, hdr = bound
    r = await client.post("/hq/chores/create_multiple", headers=hdr,
                          json={"summary": "Clean water fountain",
                                "reward_points": 1})
    assert r.status_code == 200, r.text
    rows = r.json()["data"]
    assert len(rows) == 1, "nobody is one chore, not none and not several"

    async with dbmod.sessionmaker()() as s:
        chore = (await s.execute(select(Chore).where(
            Chore.summary == "Clean water fountain"))).scalars().one()
    assert chore.category_id is None
    assert chore.up_for_grabs is True, "the flag and the null must agree (#158)"
    assert chore.star_value == 1
    # `group`/`series` non-null or the client's serialiser drops the row (#83).
    assert chore.group and chore.series


async def test_an_explicit_up_for_grabs_create_multiple_works(client, bound):
    """The web app ticks a box; the panel just names nobody. Both are the same
    fact, and `unassigned()` is what makes them one."""
    _n, _t, hdr = bound
    r = await client.post("/hq/chores/create_multiple", headers=hdr,
                          json={"summary": "Sweep porch", "up_for_grabs": True,
                                "category_ids": []})
    assert r.status_code == 200, r.text
    async with dbmod.sessionmaker()() as s:
        chore = (await s.execute(select(Chore).where(
            Chore.summary == "Sweep porch"))).scalars().one()
    assert chore.category_id is None and chore.up_for_grabs is True


async def test_a_named_profile_that_does_not_resolve_still_fails(client, bound):
    """
    The guard still has a job. A write that *names* somebody and arrives with
    nothing usable is a broken request, and quietly turning it into a chore
    nobody owns would hide it.
    """
    _n, _t, hdr = bound
    r = await client.post("/hq/chores/create_multiple", headers=hdr,
                          json={"summary": "Ghost", "category_id": ""})
    # Blank is "absent" by `unassigned`'s own rule, so this is Up For Grabs...
    assert r.status_code == 200, r.text
    # ...but a category that names a real-looking id we cannot own must not be.
    r = await client.post("/hq/chores/create_multiple", headers=hdr,
                          json={"summary": "Ghost 2", "category_ids": [9999]})
    assert r.status_code == 404


async def test_assigning_to_several_profiles_still_fans_out(client, bound):
    """The path this endpoint exists for must be untouched."""
    _n, _t, hdr = bound
    a = await _category(client, hdr, "Alex")
    b = await _category(client, hdr, "Riley")
    r = await client.post("/hq/chores/create_multiple", headers=hdr,
                          json={"summary": "Make Bed", "category_ids": [a, b]})
    assert r.status_code == 200, r.text
    rows = r.json()["data"]
    assert len(rows) == 2
    groups = {c["attributes"]["group"] for c in rows}
    assert len(groups) == 1, "one assignment, edited and deleted as one thing"
