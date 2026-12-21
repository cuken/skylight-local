"""Calendar, tasks, lists and rewards on `/api/v1`."""
from __future__ import annotations

import datetime as dt


async def profile(client, web, label="Casey"):
    r = await client.post("/api/v1/profiles", headers=web, json={"label": label})
    return r.json()["id"]


# ---------------------------------------------------------------------------
# calendar
# ---------------------------------------------------------------------------

async def test_event_create_and_window_listing(client, web):
    pid = await profile(client, web)
    start = dt.datetime(2026, 8, 10, 14, 0, tzinfo=dt.timezone.utc)

    r = await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "Dentist", "starts_at": start.isoformat(),
        "ends_at": (start + dt.timedelta(hours=1)).isoformat(),
        "category_ids": [pid]})
    assert r.status_code == 201, r.text

    listed = (await client.get(
        "/api/v1/calendar_events?after=2026-08-01&before=2026-08-31",
        headers=web)).json()
    assert [e["summary"] for e in listed] == ["Dentist"]
    assert listed[0]["category_ids"] == [pid]

    # Outside the window it must not appear.
    assert (await client.get(
        "/api/v1/calendar_events?after=2026-09-01&before=2026-09-30",
        headers=web)).json() == []


async def test_recurring_series_expands_across_the_window(client, web):
    start = dt.datetime(2026, 8, 3, 9, 0, tzinfo=dt.timezone.utc)
    r = await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "Standup", "starts_at": start.isoformat(),
        "ends_at": (start + dt.timedelta(minutes=30)).isoformat(),
        "rrule": "RRULE:FREQ=WEEKLY;COUNT=4"})
    assert r.status_code == 201, r.text

    listed = (await client.get(
        "/api/v1/calendar_events?after=2026-08-01&before=2026-08-31",
        headers=web)).json()
    assert len(listed) == 4
    assert all(e["recurring"] for e in listed)
    # Ids are stable per occurrence, not duplicated.
    assert len({e["id"] for e in listed}) == 4


async def test_backwards_window_is_422(client, web):
    r = await client.get("/api/v1/calendar_events?after=2026-09-01&before=2026-08-01",
                         headers=web)
    assert r.status_code == 422
    assert r.json()["error"]["field"] == "before"


async def test_event_edit_replaces_rather_than_accumulates_profiles(client, web):
    a = await profile(client, web, "A")
    b = await profile(client, web, "B")
    start = dt.datetime(2026, 8, 10, 14, 0, tzinfo=dt.timezone.utc)
    created = (await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "Dentist", "starts_at": start.isoformat(),
        "category_ids": [a]})).json()

    r = await client.patch(f"/api/v1/calendar_events/{created['event_id']}",
                           headers=web,
                           json={"summary": "Orthodontist", "category_ids": [b]})
    assert r.status_code == 200, r.text
    assert r.json()["summary"] == "Orthodontist"
    assert r.json()["category_ids"] == [b]      # replaced, not [a, b]


async def test_event_edit_rejects_a_backwards_range(client, web):
    start = dt.datetime(2026, 8, 10, 14, 0, tzinfo=dt.timezone.utc)
    created = (await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "X", "starts_at": start.isoformat()})).json()
    r = await client.patch(f"/api/v1/calendar_events/{created['event_id']}",
                           headers=web,
                           json={"ends_at": (start - dt.timedelta(hours=1)).isoformat()})
    assert r.status_code == 422


async def test_deleting_a_series_takes_its_links(client, web):
    pid = await profile(client, web)
    start = dt.datetime(2026, 8, 10, 14, 0, tzinfo=dt.timezone.utc)
    created = (await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "Gone", "starts_at": start.isoformat(),
        "category_ids": [pid]})).json()

    r = await client.delete(f"/api/v1/calendar_events/{created['event_id']}",
                            headers=web)
    assert r.status_code == 200
    assert (await client.get(
        "/api/v1/calendar_events?after=2026-08-01&before=2026-08-31",
        headers=web)).json() == []


# ---------------------------------------------------------------------------
# chores
# ---------------------------------------------------------------------------

async def test_chore_create_complete_and_the_star_ledger(client, web):
    pid = await profile(client, web)
    today = dt.date.today().isoformat()

    created = (await client.post("/api/v1/chores", headers=web, json={
        "summary": "Dishes", "category_id": pid, "date": today,
        "star_value": 3})).json()
    assert created["status"] == "pending"

    body = (await client.get(f"/api/v1/chores?after={today}&before={today}",
                             headers=web)).json()
    assert [c["summary"] for c in body["chores"]] == ["Dishes"]
    assert "completion" in body

    r = await client.post(f"/api/v1/chores/{created['chore_id']}/status",
                          headers=web, json={"status": "completed"})
    assert r.status_code == 200
    assert r.json()["status"] == "completed"

    # Completing a chore with a star value writes a ledger row — that is what
    # makes the balance move, and it must be visible on the rewards surface.
    balances = (await client.get("/api/v1/reward_points", headers=web)).json()
    assert balances[0]["current_point_balance"] == 3

    # Undoing writes the compensating row rather than deleting history.
    await client.post(f"/api/v1/chores/{created['chore_id']}/status",
                      headers=web, json={"status": "pending"})
    history = (await client.get(f"/api/v1/reward_points/{pid}/history",
                                headers=web)).json()
    assert history["balance"] == 0
    assert len(history["entries"]) == 2


async def test_unknown_chore_status_is_422(client, web):
    pid = await profile(client, web)
    created = (await client.post("/api/v1/chores", headers=web, json={
        "summary": "X", "category_id": pid})).json()
    r = await client.post(f"/api/v1/chores/{created['chore_id']}/status",
                          headers=web, json={"status": "sideways"})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# lists
# ---------------------------------------------------------------------------

async def test_list_and_item_lifecycle(client, web):
    created = (await client.post("/api/v1/lists", headers=web,
                                 json={"label": "Hardware"})).json()
    item = (await client.post(f"/api/v1/lists/{created['id']}/items", headers=web,
                              json={"label": "Screws"})).json()

    body = (await client.get("/api/v1/lists", headers=web)).json()
    mine = next(l for l in body if l["id"] == created["id"])
    assert [i["label"] for i in mine["items"]] == ["Screws"]

    r = await client.patch(f"/api/v1/lists/items/{item['id']}", headers=web,
                           json={"status": "completed"})
    assert r.json()["status"] == "completed"

    assert (await client.delete(f"/api/v1/lists/items/{item['id']}",
                                headers=web)).status_code == 200
    assert (await client.delete(f"/api/v1/lists/{created['id']}",
                                headers=web)).status_code == 200


async def test_bad_list_kind_is_422(client, web):
    r = await client.post("/api/v1/lists", headers=web,
                          json={"label": "X", "kind": "sideways"})
    assert r.status_code == 422


async def test_other_households_list_is_404(client, web):
    assert (await client.delete("/api/v1/lists/9999", headers=web)).status_code == 404


# ---------------------------------------------------------------------------
# rewards
# ---------------------------------------------------------------------------

async def test_reward_authoring_works_here_even_though_the_device_may_not(
        client, web, bound):
    """
    The device flags stay off; the browser is the half that was missing.
    """
    _n, _t, hdr = bound
    assert (await client.post("/hq/rewards", headers=hdr,
                              json={"name": "TV"})).status_code == 403

    r = await client.post("/api/v1/rewards", headers=web,
                          json={"name": "Movie night", "point_value": 5})
    assert r.status_code == 201, r.text
    assert r.json()["name"] == "Movie night"


async def test_redeem_requires_enough_stars(client, web):
    pid = await profile(client, web)
    reward = (await client.post("/api/v1/rewards", headers=web, json={
        "name": "Ice cream", "point_value": 5, "category_id": pid})).json()

    r = await client.post(f"/api/v1/rewards/{reward['id']}/redeem", headers=web,
                          json={})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "insufficient_stars"

    await client.post("/api/v1/reward_points/adjust", headers=web,
                      json={"category_id": pid, "delta": 10, "reason": "chores"})
    r = await client.post(f"/api/v1/rewards/{reward['id']}/redeem", headers=web,
                          json={})
    assert r.status_code == 200, r.text
    assert r.json()["balance"] == 5


async def test_adjustment_may_not_go_negative(client, web):
    pid = await profile(client, web)
    r = await client.post("/api/v1/reward_points/adjust", headers=web,
                          json={"category_id": pid, "delta": -1})
    assert r.status_code == 409


async def test_ledger_history_pages_newest_first(client, web):
    pid = await profile(client, web)
    for n in range(5):
        await client.post("/api/v1/reward_points/adjust", headers=web,
                          json={"category_id": pid, "delta": 1, "reason": f"#{n}"})

    page = (await client.get(f"/api/v1/reward_points/{pid}/history?limit=2",
                             headers=web)).json()
    assert [e["reason"] for e in page["entries"]] == ["#4", "#3"]
    assert page["next_cursor"] is not None

    nxt = (await client.get(
        f"/api/v1/reward_points/{pid}/history?limit=2&cursor={page['next_cursor']}",
        headers=web)).json()
    assert [e["reason"] for e in nxt["entries"]] == ["#2", "#1"]


async def test_deleting_a_reward_keeps_the_ledger(client, web):
    pid = await profile(client, web)
    reward = (await client.post("/api/v1/rewards", headers=web, json={
        "name": "Gone", "point_value": 1, "category_id": pid})).json()
    await client.post("/api/v1/reward_points/adjust", headers=web,
                      json={"category_id": pid, "delta": 5})
    await client.post(f"/api/v1/rewards/{reward['id']}/redeem", headers=web, json={})

    await client.delete(f"/api/v1/rewards/{reward['id']}", headers=web)

    history = (await client.get(f"/api/v1/reward_points/{pid}/history",
                                headers=web)).json()
    assert history["balance"] == 4                     # unchanged by the delete
    assert any(e["reward_id"] is None and e["delta"] == -1
               for e in history["entries"])


async def test_a_web_created_chore_carries_group_and_series(client, web, bound):
    """
    Null `group`/`series` make the client silently drop the row.

    Regression test for a production bug: a chore created through `/api/v1`
    showed correctly in the web app and was served correctly on `/hq/chores`
    -- 200, fresh ETag, right window -- and still never appeared on the frame,
    because the client's serialiser will not accept a null here. A standalone
    chore's group and series are its own id, matching what `/hq` writes.
    """
    from sqlalchemy import select

    from skylight_local import db as dbmod
    from skylight_local.models import Chore

    pid = await profile(client, web)
    created = (await client.post("/api/v1/chores", headers=web, json={
        "summary": "Kids Laundry", "category_id": pid})).json()

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(
            select(Chore).where(Chore.id == created["chore_id"]))).scalar_one()
    assert row.group == str(row.id), "group must not be null"
    assert row.series == str(row.id), "series must not be null"

    # …and it must survive the round trip the device actually makes.
    _n, _t, hdr = bound
    served = (await client.get("/hq/chores", headers=hdr)).json()["data"]
    mine = [c for c in served if c["attributes"]["summary"] == "Kids Laundry"]
    assert mine, "chore missing from /hq/chores"
    assert mine[0]["attributes"]["group"] is not None
    assert mine[0]["attributes"]["series"] is not None


async def test_web_and_device_created_chores_are_shaped_alike(client, web, bound):
    """
    The two creation paths must not drift.

    They are separate implementations until chores move into a service, so this
    compares the fields the client reads rather than trusting that they match.
    """
    from sqlalchemy import select

    from skylight_local import db as dbmod
    from skylight_local.models import Chore

    pid = await profile(client, web)
    _n, _t, hdr = bound

    await client.post("/api/v1/chores", headers=web,
                      json={"summary": "via web", "category_id": pid})
    r = await client.post("/hq/chores", headers=hdr,
                          json={"summary": "via device", "category_id": pid})
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        rows = {c.summary: c for c in
                (await s.execute(select(Chore))).scalars().all()}

    web_made, device_made = rows["via web"], rows["via device"]
    for field in ("group", "series", "kind", "status", "recurring",
                  "up_for_grabs", "in_task_box"):
        a, b = getattr(web_made, field), getattr(device_made, field)
        if field in ("group", "series"):        # ids differ; nullness must not
            assert (a is None) == (b is None), field
        else:
            assert a == b, f"{field}: web={a!r} device={b!r}"


async def test_every_calendar_route_returns_the_same_shape(client, web):
    """
    #109: one event used to come back four different ways.

    The listing carried `countdown_enabled` and `source_calendar_id`, the single
    read alone carried `duration_seconds`, `PATCH` had neither and `POST`
    answered with seven fields — so a client that created an event could not
    render it the way the listing does, and one that patched an event silently
    lost two fields from its local copy.

    Asserting the key *set* rather than any one field, because what drifted was
    four builders of one payload. There is one `event_json` now.
    """
    start = dt.datetime(2026, 8, 12, 18, 0, tzinfo=dt.timezone.utc)
    created = (await client.post("/api/v1/calendar_events", headers=web, json={
        "summary": "Dinner", "starts_at": start.isoformat(),
        "ends_at": (start + dt.timedelta(hours=1)).isoformat()})).json()
    event_id = created["event_id"]

    listed = (await client.get(
        "/api/v1/calendar_events?after=2026-08-01&before=2026-08-31",
        headers=web)).json()[0]
    detail = (await client.get(f"/api/v1/calendar_events/{event_id}",
                               headers=web)).json()
    patched = (await client.patch(f"/api/v1/calendar_events/{event_id}",
                                  headers=web, json={"location": "Kitchen"})).json()

    assert set(created) == set(listed) == set(detail) == set(patched)
    # And the fields that were missing from three of the four are really there.
    for shape in (created, listed, detail, patched):
        assert "duration_seconds" in shape
        assert "countdown_enabled" in shape
        assert "source_calendar_id" in shape
    assert detail["duration_seconds"] == 3600
