"""
Tasks on `/api/v1` — the write half that only the device had (#51).

The one that matters most here is `create_multiple`. Assigning a chore to three
people is three rows sharing a `group`; a web form that posted three independent
chores would look identical on screen and be wrong in the database, and the
client's serialiser drops a row whose `group`/`series` are null.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from skylight_local import db as dbmod
from skylight_local.models import Category, Chore
from skylight_local.services.chores import promote_late_chores

UTC = dt.timezone.utc
HOUSEHOLD_TZ = ZoneInfo("America/New_York")   # the `household` fixture's zone


async def profile(client, web, label="Casey"):
    r = await client.post("/api/v1/profiles", headers=web, json={"label": label})
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


async def chores_of(client, web, **params):
    r = await client.get("/api/v1/chores", headers=web, params=params)
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# group and series
# ---------------------------------------------------------------------------

async def test_create_multiple_shares_one_group(client, web):
    kids = [await profile(client, web, n) for n in ("Alex", "Sam", "Robin")]

    r = await client.post("/api/v1/chores/create_multiple", headers=web, json={
        "summary": "Dishes", "category_ids": kids, "star_value": 2})
    assert r.status_code == 201, r.text
    body = r.json()

    assert len(body["chores"]) == 3
    assert {c["category_id"] for c in body["chores"]} == set(kids)
    # One assignment: one group, three rows, each its own series.
    assert {c["group"] for c in body["chores"]} == {body["group"]}
    assert len({c["series"] for c in body["chores"]}) == 3


async def test_group_survives_a_round_trip_through_the_listing(client, web):
    """A UI that cannot see the group cannot preserve it."""
    kids = [await profile(client, web, n) for n in ("Alex", "Sam")]
    made = (await client.post("/api/v1/chores/create_multiple", headers=web,
                              json={"summary": "Recycling",
                                    "category_ids": kids})).json()

    listed = [c for c in (await chores_of(client, web))["chores"]
              if c["summary"] == "Recycling"]
    assert len(listed) == 2
    assert {c["group"] for c in listed} == {made["group"]}
    assert all(c["series"] for c in listed)


async def test_a_single_create_still_gets_its_own_group_and_series(client, web):
    """
    The null-group bug, guarded on this surface too.

    A row with nulls here is stored, served with a correct ETag, fetched by the
    device and then silently never rendered.
    """
    pid = await profile(client, web)
    made = (await client.post("/api/v1/chores", headers=web,
                              json={"summary": "Bins",
                                    "category_id": pid})).json()
    assert made["group"] == made["series"] == str(made["chore_id"])


async def test_destroy_multiple_by_group_takes_the_whole_assignment(client, web):
    kids = [await profile(client, web, n) for n in ("Alex", "Sam", "Robin")]
    made = (await client.post("/api/v1/chores/create_multiple", headers=web,
                              json={"summary": "Dishes",
                                    "category_ids": kids})).json()

    r = await client.post("/api/v1/chores/destroy_multiple", headers=web,
                          json={"group": made["group"]})
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == 3
    assert not [c for c in (await chores_of(client, web))["chores"]
                if c["summary"] == "Dishes"]


async def test_delete_scope_group_from_any_member(client, web):
    kids = [await profile(client, web, n) for n in ("Alex", "Sam")]
    made = (await client.post("/api/v1/chores/create_multiple", headers=web,
                              json={"summary": "Laundry",
                                    "category_ids": kids})).json()
    one = made["chores"][0]["chore_id"]

    r = await client.delete(f"/api/v1/chores/{one}", headers=web,
                            params={"scope": "group"})
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == 2


async def test_unknown_scope_is_422(client, web):
    pid = await profile(client, web)
    made = (await client.post("/api/v1/chores", headers=web,
                              json={"summary": "X", "category_id": pid})).json()
    r = await client.delete(f"/api/v1/chores/{made['chore_id']}", headers=web,
                            params={"scope": "sideways"})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# edit and delete
# ---------------------------------------------------------------------------

async def test_patch_edits_and_reassigns(client, web):
    alex, sam = await profile(client, web, "Alex"), await profile(client, web, "Sam")
    made = (await client.post("/api/v1/chores", headers=web,
                              json={"summary": "Bins",
                                    "category_id": alex})).json()

    r = await client.patch(f"/api/v1/chores/{made['chore_id']}", headers=web,
                           json={"summary": "Bins out", "category_id": sam,
                                 "star_value": 5})
    assert r.status_code == 200, r.text
    assert (r.json()["summary"], r.json()["category_id"],
            r.json()["star_value"]) == ("Bins out", sam, 5)


async def test_patch_status_writes_the_reward_ledger(client, web):
    """Completion is a ledger event — the same service path the panel uses."""
    pid = await profile(client, web)
    made = (await client.post("/api/v1/chores", headers=web,
                              json={"summary": "Sweep", "category_id": pid,
                                    "star_value": 3})).json()

    r = await client.patch(f"/api/v1/chores/{made['chore_id']}", headers=web,
                           json={"status": "completed"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"

    history = (await client.get(f"/api/v1/reward_points/{pid}/history",
                                headers=web)).json()
    assert history["balance"] == 3
    assert any(row["delta"] == 3 for row in history["entries"])


async def test_patch_unknown_profile_is_404(client, web):
    pid = await profile(client, web)
    made = (await client.post("/api/v1/chores", headers=web,
                              json={"summary": "X", "category_id": pid})).json()
    r = await client.patch(f"/api/v1/chores/{made['chore_id']}", headers=web,
                           json={"category_id": 9999})
    assert r.status_code == 404


async def test_delete_and_then_404(client, web):
    pid = await profile(client, web)
    made = (await client.post("/api/v1/chores", headers=web,
                              json={"summary": "Gone", "category_id": pid})).json()

    assert (await client.delete(f"/api/v1/chores/{made['chore_id']}",
                                headers=web)).status_code == 200
    assert (await client.patch(f"/api/v1/chores/{made['chore_id']}", headers=web,
                               json={"summary": "x"})).status_code == 404


async def test_deleting_one_occurrence_keeps_the_series(client, web, bound):
    """
    `<id>-<date>` skips that day rather than deleting the definition — the
    EXDATE effect. Created on `/hq` because recurrence is the device's vocabulary,
    then deleted from the browser, which is the cross-surface case.
    """
    name, _token, hdr = bound
    pid = await profile(client, web)
    today = dt.datetime.now(UTC).astimezone(HOUSEHOLD_TZ).date()

    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Feed the cat", "category_id": pid,
        "start": today.isoformat(), "recurring": True,
        "recurrence_set": "RRULE:FREQ=DAILY"})
    assert made.status_code == 200, made.text
    cid = int(made.json()["data"]["id"])

    tomorrow = today + dt.timedelta(days=1)
    r = await client.delete(f"/api/v1/chores/{cid}-{tomorrow.isoformat()}",
                            headers=web)
    assert r.status_code == 200, r.text

    window = await chores_of(client, web, after=today.isoformat(),
                             before=(today + dt.timedelta(days=3)).isoformat())
    days = {c["date"] for c in window["chores"] if c["summary"] == "Feed the cat"}
    assert tomorrow.isoformat() not in days
    assert today.isoformat() in days          # the series is intact


# ---------------------------------------------------------------------------
# filters
# ---------------------------------------------------------------------------

async def test_filters_narrow_without_changing_completion(client, web):
    """
    `completion` is the panel's "3/7" and must not follow the filter.

    Narrowing the view to one profile is a display choice; the fraction of the
    day that is done is a fact about the household.
    """
    alex, sam = await profile(client, web, "Alex"), await profile(client, web, "Sam")
    for pid, summary in ((alex, "Alex task"), (sam, "Sam task")):
        await client.post("/api/v1/chores", headers=web,
                          json={"summary": summary, "category_id": pid})

    everything = await chores_of(client, web)
    just_alex = await chores_of(client, web, category_id=alex)

    assert {c["summary"] for c in just_alex["chores"]} == {"Alex task"}
    assert just_alex["completion"] == everything["completion"]


async def test_status_and_up_for_grabs_filters(client, web):
    pid = await profile(client, web)
    done = (await client.post("/api/v1/chores", headers=web,
                              json={"summary": "Done", "category_id": pid})).json()
    await client.post("/api/v1/chores", headers=web,
                      json={"summary": "Open", "category_id": pid})
    await client.post("/api/v1/chores", headers=web,
                      json={"summary": "Anyone", "category_id": pid,
                            "up_for_grabs": True})
    await client.post(f"/api/v1/chores/{done['chore_id']}/status", headers=web,
                      json={"status": "completed"})

    completed = await chores_of(client, web, status="completed")
    assert {c["summary"] for c in completed["chores"]} == {"Done"}

    grabs = await chores_of(client, web, up_for_grabs=True)
    assert {c["summary"] for c in grabs["chores"]} == {"Anyone"}


async def test_unknown_status_filter_is_422(client, web):
    r = await client.get("/api/v1/chores", headers=web,
                         params={"status": "sideways"})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# rollover
# ---------------------------------------------------------------------------

async def test_rollover_across_a_dst_boundary(app, household):
    """
    Rollover is computed in the household's zone, not UTC.

    2 Nov 2025 is the US fall-back: 01:30 EDT and 01:30 EST are both real, and
    the UTC offset changes underneath the same wall-clock day. A chore dated the
    1st is late once it is the 2nd *locally* — which for the hours around the
    transition is not the same question as "is it late in UTC".
    """
    async with dbmod.sessionmaker()() as s:
        category = Category(household_id=household.id, label="Alex")
        s.add(category)
        await s.flush()
        s.add(Chore(household_id=household.id, category_id=category.id,
                    summary="Rake leaves", status="pending",
                    start=dt.datetime(2025, 11, 1, tzinfo=UTC)))
        await s.commit()

    # 02:30 EST on the 2nd — after the fall-back, so 06:30Z.
    after = dt.datetime(2025, 11, 2, 6, 30, tzinfo=UTC)
    async with dbmod.sessionmaker()() as s:
        assert await promote_late_chores(s, household.id, after) == 1
        row = (await s.get(Chore, 1))
        assert row.start.date() == dt.date(2025, 11, 2)
        assert row.is_late is True


async def test_rollover_does_not_fire_before_local_midnight(app, household):
    """03:00Z on the 2nd is still 23:00 on the 1st in New York."""
    async with dbmod.sessionmaker()() as s:
        category = Category(household_id=household.id, label="Alex")
        s.add(category)
        await s.flush()
        s.add(Chore(household_id=household.id, category_id=category.id,
                    summary="Still today", status="pending",
                    start=dt.datetime(2025, 11, 1, tzinfo=UTC)))
        await s.commit()

    before = dt.datetime(2025, 11, 2, 3, 0, tzinfo=UTC)
    async with dbmod.sessionmaker()() as s:
        assert await promote_late_chores(s, household.id, before) == 0


async def test_completed_anytime_chore_survives_a_local_evening(app, household):
    """
    The list and the header must date a completion the same way.

    `completion_by_category` converted `completed_at` into the household's zone;
    `collect` dated it in UTC. For a New York evening — 20:30 local is 00:30Z the
    *next* day — an `anytime` chore ticked off just now counted toward the "3/7"
    in the header and simultaneously dropped out of the list under it.
    """
    from skylight_local.services.chores import collect, completion_by_category

    evening = dt.datetime(2026, 8, 11, 20, 30, tzinfo=HOUSEHOLD_TZ)
    today = evening.date()                       # 11 Aug locally
    assert evening.astimezone(UTC).date() == dt.date(2026, 8, 12)   # 12th in UTC

    async with dbmod.sessionmaker()() as s:
        category = Category(household_id=household.id, label="Alex")
        s.add(category)
        await s.flush()
        s.add(Chore(household_id=household.id, category_id=category.id,
                    summary="Water the plants", kind="anytime",
                    status="completed", completed_at=evening.astimezone(UTC)))
        await s.commit()

    async with dbmod.sessionmaker()() as s:
        pairs = await collect(s, household.id, today, today, today,
                              include_late=True, include_up_for_grabs=True,
                              tz=HOUSEHOLD_TZ)
        assert [c.summary for c, _ in pairs] == ["Water the plants"]

        counted = completion_by_category(pairs, today, HOUSEHOLD_TZ)
        assert counted[str(category.id)] == {"completed": 1, "total": 1}


# ---------------------------------------------------------------------------
# recurrence (#71 needs it to build the UI on)
# ---------------------------------------------------------------------------

async def test_a_recurring_chore_can_be_created_and_expands(client, web):
    pid = await profile(client, web)
    today = dt.datetime.now(UTC).astimezone(HOUSEHOLD_TZ).date()

    made = await client.post("/api/v1/chores", headers=web, json={
        "summary": "Feed the cat", "category_id": pid,
        "date": today.isoformat(), "recurrence_set": "RRULE:FREQ=DAILY"})
    assert made.status_code == 201, made.text
    assert made.json()["recurring"] is True

    window = await chores_of(client, web, after=today.isoformat(),
                             before=(today + dt.timedelta(days=2)).isoformat())
    days = sorted(c["date"] for c in window["chores"]
                  if c["summary"] == "Feed the cat")
    assert days == [(today + dt.timedelta(days=n)).isoformat() for n in range(3)]


async def test_an_invalid_rule_is_rejected_at_write_time(client, web):
    """
    Expansion degrades to "no occurrences" on a bad rule, so an unchecked one
    makes the chore vanish from the chart instead of erroring.
    """
    pid = await profile(client, web)
    r = await client.post("/api/v1/chores", headers=web, json={
        "summary": "Broken", "category_id": pid,
        "recurrence_set": "RRULE:FREQ=NEVERDAY"})
    assert r.status_code == 422


async def test_clearing_the_rule_stops_it_repeating(client, web):
    pid = await profile(client, web)
    today = dt.datetime.now(UTC).astimezone(HOUSEHOLD_TZ).date()
    made = (await client.post("/api/v1/chores", headers=web, json={
        "summary": "Water plants", "category_id": pid,
        "date": today.isoformat(),
        "recurrence_set": "RRULE:FREQ=DAILY"})).json()

    r = await client.patch(f"/api/v1/chores/{made['chore_id']}", headers=web,
                           json={"recurrence_set": None})
    assert r.status_code == 200, r.text
    assert r.json()["recurring"] is False

    window = await chores_of(client, web, after=today.isoformat(),
                             before=(today + dt.timedelta(days=3)).isoformat())
    assert len([c for c in window["chores"]
                if c["summary"] == "Water plants"]) == 1


async def test_a_multi_profile_assignment_can_recur(client, web):
    kids = [await profile(client, web, n) for n in ("Alex", "Sam")]
    today = dt.datetime.now(UTC).astimezone(HOUSEHOLD_TZ).date()

    r = await client.post("/api/v1/chores/create_multiple", headers=web, json={
        "summary": "Dishes", "category_ids": kids, "date": today.isoformat(),
        "recurrence_set": "RRULE:FREQ=DAILY"})
    assert r.status_code == 201, r.text
    assert all(c["recurring"] for c in r.json()["chores"])
    assert {c["group"] for c in r.json()["chores"]} == {r.json()["group"]}
