"""Calendar events: JSON:API shape, RFC 5545 expansion, conditional GET."""
import base64
import datetime as dt


async def _category(client, hdr, label="Alex"):
    r = await client.post("/hq/categories", headers=hdr, json={"label": label})
    assert r.status_code == 200, r.text
    return int(r.json()["data"]["id"])


async def test_create_and_list_roundtrip(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Dentist",
        "starts_at": "2026-09-01T14:00:00Z",
        "ends_at": "2026-09-01T15:00:00Z",
        "timezone": "America/New_York",
        "invited_emails": ["a@example.com", "b@example.com"],
        "location": "Main St",
        "category_ids": [cid],
    })
    assert r.status_code == 200, r.text
    attrs = r.json()["data"]["attributes"]
    assert attrs["summary"] == "Dentist"
    assert attrs["invited_emails"] == ["a@example.com", "b@example.com"]
    assert attrs["timezone"] == "America/New_York"
    assert attrs["starts_at"] == "2026-09-01T14:00:00.000Z"
    assert attrs["recurring"] is False
    assert attrs["rrule"] is None
    assert attrs["status"] == "approved"          # capture value, not the model default
    assert attrs["uid"].startswith("from-app-")
    assert r.json()["data"]["relationships"]["categories"]["data"] == [
        {"id": str(cid), "type": "category"}]

    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-10-01T00:00:00Z"})
    assert r.status_code == 200
    body = r.json()
    assert [e["attributes"]["summary"] for e in body["data"]] == ["Dentist"]
    assert [c["id"] for c in body["included"]] == [str(cid)]
    assert body["data"][0]["type"] == "calendar_event"


async def test_all_day_and_invited_emails_round_trip(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "category_ids": [cid],
        "summary": "Birthday",
        "starts_at": "2026-09-04T00:00:00Z",
        "ends_at": "2026-09-05T00:00:00Z",
        "all_day": True,
        "timezone": "America/Chicago",
        "invited_emails": ["kid@example.com"],
    })
    eid = r.json()["data"]["id"]

    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-09-01T00:00:00Z",
                                 "before": "2026-09-30T00:00:00Z"})
    got = [e for e in r.json()["data"] if e["id"] == eid][0]["attributes"]
    assert got["all_day"] is True
    assert got["timezone"] == "America/Chicago"
    assert got["invited_emails"] == ["kid@example.com"]
    assert got["starts_at"] == "2026-09-04T00:00:00.000Z"
    assert got["ends_at"] == "2026-09-05T00:00:00.000Z"


async def test_accepts_the_clients_own_resource_shaped_body(client, bound):
    """
    `CalendarEvent {id?, attributes, relationships}` in api-schemas.json is the
    client's Add/Edit request serialiser, so the nested form has to work too.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "data": {
            "attributes": {
                "summary": "Nested",
                "starts_at": "2026-09-01T14:00:00Z",
                "ends_at": "2026-09-01T15:00:00Z",
                "kind": "standard",
                "source": "skylight",
            },
            "relationships": {"categories": {"data": [{"id": str(cid), "type": "category"}]}},
        }
    })
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["summary"] == "Nested"
    assert r.json()["data"]["relationships"]["categories"]["data"] == [
        {"id": str(cid), "type": "category"}]


async def test_auth_required(client, bound):
    r = await client.get("/hq/calendar_events")
    assert r.status_code == 401
    r = await client.post("/hq/calendar_events", json={"summary": "x",
                                                       "starts_at": "2026-09-01T00:00:00Z"})
    assert r.status_code == 401
    r = await client.patch("/hq/calendar_events/1", json={"summary": "x"})
    assert r.status_code == 401
    r = await client.delete("/hq/calendar_events/1")
    assert r.status_code == 401


async def test_summary_and_starts_at_required(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/calendar_events", headers=hdr,
                          json={"summary": "  ", "starts_at": "2026-09-01T00:00:00Z"})
    assert r.status_code == 422
    r = await client.post("/hq/calendar_events", headers=hdr, json={"summary": "No when"})
    assert r.status_code == 422


async def test_other_household_event_is_404(client, bound, household):
    """A second household's event is invisible, not merely forbidden."""
    _n, _t, hdr = bound
    from skylight_local import db as dbmod
    from skylight_local.models import ActivationCode, CalendarEvent, Household

    async with dbmod.sessionmaker()() as s:
        other = Household(name="Nextdoor", timezone="America/New_York")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        ev = CalendarEvent(household_id=other.id, uid="theirs", summary="Not yours",
                           starts_at=dt.datetime(2026, 9, 1, 12, tzinfo=dt.timezone.utc))
        s.add(ev)
        s.add(ActivationCode(code="654321", household_id=other.id))
        await s.commit()
        await s.refresh(ev)
        foreign_id = ev.id

    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-10-01T00:00:00Z"})
    assert r.json()["data"] == []

    assert (await client.patch(f"/hq/calendar_events/{foreign_id}", headers=hdr,
                               json={"summary": "mine now"})).status_code == 404
    assert (await client.delete(f"/hq/calendar_events/{foreign_id}",
                                headers=hdr)).status_code == 404
    assert (await client.put(f"/hq/calendar_events/{foreign_id}/categories", headers=hdr,
                             json={"category_ids": []})).status_code == 404

    # ...and the other household can't see ours either.
    r = await client.post("/hq/frames/bind",
                          data={"code": "654321", "role": "calendar_or_photo_frame"})
    token = r.json()["data"]["attributes"]["token"]
    hdr2 = {"Authorization": "Basic " + base64.b64encode(f"x:{token}".encode()).decode()}
    await client.post("/hq/calendar_events", headers=hdr,
                      json={"summary": "Ours", "starts_at": "2026-09-02T12:00:00Z"})
    r = await client.get("/hq/calendar_events", headers=hdr2,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-10-01T00:00:00Z"})
    assert [e["attributes"]["summary"] for e in r.json()["data"]] == ["Not yours"]


async def test_categories_from_another_household_rejected(client, bound):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    r = await client.post("/hq/calendar_events", headers=hdr,
                          json={"summary": "E", "starts_at": "2026-09-01T12:00:00Z",
                                "category_ids": [cid]})
    eid = r.json()["data"]["id"]
    r = await client.put(f"/hq/calendar_events/{eid}/categories", headers=hdr,
                         json={"category_ids": [99999]})
    assert r.status_code == 404


# ---- recurrence -------------------------------------------------------------

async def _weekly(client, hdr, count=None, until="20261121T235959Z"):
    rule = f"RRULE:FREQ=WEEKLY;INTERVAL=1;UNTIL={until};WKST=SU;BYDAY=MO"
    if count:
        rule = f"RRULE:FREQ=WEEKLY;INTERVAL=1;COUNT={count};WKST=SU;BYDAY=MO"
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "category_ids": [await _category(client, hdr, "Weekly")],
        "summary": "Weekly Event 1",
        "starts_at": "2026-08-03T13:00:00Z",
        "ends_at": "2026-08-03T14:00:00Z",
        "timezone": "America/New_York",
        "rrule": [rule],
    })
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def test_recurrence_expands_across_window(client, bound):
    _n, _t, hdr = bound
    master = await _weekly(client, hdr)
    assert master["attributes"]["recurring"] is True
    assert master["attributes"]["rrule"] == [
        "RRULE:FREQ=WEEKLY;INTERVAL=1;UNTIL=20261121T235959Z;WKST=SU;BYDAY=MO"]

    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-08-31T23:59:59Z"})
    data = r.json()["data"]
    starts = [e["attributes"]["starts_at"] for e in data]
    assert starts == ["2026-08-03T13:00:00.000Z", "2026-08-10T13:00:00.000Z",
                      "2026-08-17T13:00:00.000Z", "2026-08-24T13:00:00.000Z",
                      "2026-08-31T13:00:00.000Z"]
    # `<series id>-<epoch seconds>`, as captured live.
    mid = master["id"]
    assert data[0]["id"] == f"{mid}-1785762000"
    assert all(e["id"].startswith(f"{mid}-") for e in data)
    assert all(e["attributes"]["master_event_id"] is None for e in data)
    assert all(e["attributes"]["ends_at"].endswith("T14:00:00.000Z") for e in data)

    # A narrower window returns only what it covers.
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-09T00:00:00Z",
                                 "before": "2026-08-18T00:00:00Z"})
    assert [e["attributes"]["starts_at"] for e in r.json()["data"]] == [
        "2026-08-10T13:00:00.000Z", "2026-08-17T13:00:00.000Z"]


async def test_recurrence_keeps_local_time_across_dst(client, bound):
    """09:00 America/New_York stays 09:00 when the offset changes."""
    _n, _t, hdr = bound
    await client.post("/hq/calendar_events", headers=hdr, json={
        "category_ids": [await _category(client, hdr)],
        "summary": "Standup",
        "starts_at": "2026-10-26T13:00:00Z",     # 09:00 EDT
        "ends_at": "2026-10-26T13:30:00Z",
        "timezone": "America/New_York",
        "rrule": ["RRULE:FREQ=WEEKLY;INTERVAL=1;COUNT=4;BYDAY=MO"],
    })
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-10-01T00:00:00Z",
                                 "before": "2026-12-01T00:00:00Z"})
    assert [e["attributes"]["starts_at"] for e in r.json()["data"]] == [
        "2026-10-26T13:00:00.000Z",
        "2026-11-02T14:00:00.000Z",              # EST — same wall clock
        "2026-11-09T14:00:00.000Z",
        "2026-11-16T14:00:00.000Z",
    ]


async def test_single_instance_edit_leaves_siblings_alone(client, bound):
    _n, _t, hdr = bound
    master = await _weekly(client, hdr)
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-08-31T23:59:59Z"})
    second = r.json()["data"][1]["id"]

    r = await client.patch(f"/hq/calendar_events/{second}", headers=hdr,
                           json={"summary": "Moved", "starts_at": "2026-08-11T16:00:00Z",
                                 "ends_at": "2026-08-11T17:00:00Z"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["id"] == second            # id stays stable
    assert r.json()["data"]["attributes"]["master_event_id"] == master["id"]

    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-08-31T23:59:59Z"})
    data = r.json()["data"]
    assert [e["attributes"]["summary"] for e in data] == [
        "Weekly Event 1", "Moved", "Weekly Event 1", "Weekly Event 1", "Weekly Event 1"]
    assert [e["attributes"]["starts_at"] for e in data] == [
        "2026-08-03T13:00:00.000Z", "2026-08-11T16:00:00.000Z",
        "2026-08-17T13:00:00.000Z", "2026-08-24T13:00:00.000Z",
        "2026-08-31T13:00:00.000Z"]
    assert len({e["id"] for e in data}) == 5


async def test_edit_whole_series(client, bound):
    _n, _t, hdr = bound
    master = await _weekly(client, hdr)
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-08-31T23:59:59Z"})
    second = r.json()["data"][1]["id"]

    r = await client.patch(f"/hq/calendar_events/{second}", headers=hdr,
                           json={"summary": "Renamed", "apply_to": "all"})
    assert r.status_code == 200, r.text

    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-08-31T23:59:59Z"})
    data = r.json()["data"]
    assert {e["attributes"]["summary"] for e in data} == {"Renamed"}
    assert len(data) == 5                       # no override row was created
    assert all(e["id"].startswith(f"{master['id']}-") for e in data)


async def test_delete_single_instance_then_whole_series(client, bound):
    _n, _t, hdr = bound
    await _weekly(client, hdr)
    window = {"after": "2026-08-01T00:00:00Z", "before": "2026-08-31T23:59:59Z"}

    r = await client.get("/hq/calendar_events", headers=hdr, params=window)
    third = r.json()["data"][2]["id"]

    r = await client.request("DELETE", f"/hq/calendar_events/{third}", headers=hdr, json={})
    assert r.status_code == 200, r.text

    r = await client.get("/hq/calendar_events", headers=hdr, params=window)
    data = r.json()["data"]
    assert [e["attributes"]["starts_at"] for e in data] == [
        "2026-08-03T13:00:00.000Z", "2026-08-10T13:00:00.000Z",
        "2026-08-24T13:00:00.000Z", "2026-08-31T13:00:00.000Z"]
    # The exclusion is a proper EXDATE on the series, per RFC 5545.
    assert any(line.startswith("EXDATE:") for line in data[0]["attributes"]["rrule"])

    r = await client.request("DELETE", f"/hq/calendar_events/{data[0]['id']}",
                             headers=hdr, json={"apply_to": "all"})
    assert r.status_code == 200
    r = await client.get("/hq/calendar_events", headers=hdr, params=window)
    assert r.json()["data"] == []


async def test_delete_single_removes_the_edited_override_too(client, bound):
    _n, _t, hdr = bound
    await _weekly(client, hdr)
    window = {"after": "2026-08-01T00:00:00Z", "before": "2026-08-31T23:59:59Z"}
    second = (await client.get("/hq/calendar_events", headers=hdr,
                               params=window)).json()["data"][1]["id"]

    await client.patch(f"/hq/calendar_events/{second}", headers=hdr,
                       json={"summary": "Moved"})
    r = await client.request("DELETE", f"/hq/calendar_events/{second}", headers=hdr, json={})
    assert r.status_code == 200

    data = (await client.get("/hq/calendar_events", headers=hdr, params=window)).json()["data"]
    assert [e["attributes"]["summary"] for e in data] == ["Weekly Event 1"] * 4
    from skylight_local import db as dbmod
    from skylight_local.models import CalendarEvent
    from sqlalchemy import select
    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(CalendarEvent))).scalars().all()
    assert len(rows) == 1                                 # no orphaned override


async def test_delete_non_recurring_event(client, bound):
    _n, _t, hdr = bound
    eid = (await client.post("/hq/calendar_events", headers=hdr,
                             json={"summary": "One off",
                                   "category_ids": [await _category(client, hdr)],
                                   "starts_at": "2026-09-01T12:00:00Z"})
           ).json()["data"]["id"]
    assert (await client.delete(f"/hq/calendar_events/{eid}", headers=hdr)).status_code == 200
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-10-01T00:00:00Z"})
    assert r.json()["data"] == []


async def _instances(client, hdr, lo="2026-08-01T00:00:00Z",
                     hi="2026-10-31T23:59:59Z"):
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": lo, "before": hi})
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def test_apply_to_following_splits_the_series(client, bound):
    """
    "This and all future" is a split, not an override (#50).

    The original series is truncated just before the chosen occurrence and a new
    one starts at it carrying the edit, which is what a real calendar does. This
    used to be a 422.
    """
    _n, _t, hdr = bound
    await _weekly(client, hdr)
    before = await _instances(client, hdr)
    third = before[2]

    r = await client.patch(f"/hq/calendar_events/{third['id']}", headers=hdr,
                           json={"summary": "Renamed", "apply_to": "following"})
    assert r.status_code == 200, r.text

    after = await _instances(client, hdr)
    # Same dates as before the edit — a split must not add or drop occurrences.
    assert [d["attributes"]["starts_at"] for d in after] == \
           [d["attributes"]["starts_at"] for d in before]

    summaries = [d["attributes"]["summary"] for d in after]
    assert summaries[:2] == ["Weekly Event 1", "Weekly Event 1"]
    assert set(summaries[2:]) == {"Renamed"}


async def test_following_from_the_first_occurrence_is_the_whole_series(client, bound):
    """Nothing precedes it, so `following` and `all` coincide."""
    _n, _t, hdr = bound
    await _weekly(client, hdr)
    first = (await _instances(client, hdr))[0]

    r = await client.patch(f"/hq/calendar_events/{first['id']}", headers=hdr,
                           json={"summary": "All of them", "apply_to": "following"})
    assert r.status_code == 200, r.text

    after = await _instances(client, hdr)
    assert {d["attributes"]["summary"] for d in after} == {"All of them"}


async def test_following_preserves_a_count_rule(client, bound):
    """
    `COUNT` is re-counted across the split rather than rewritten as `UNTIL`.

    The two are mutually exclusive in RFC 5545, and swapping one for the other
    changes what the rule means the next time it is edited.
    """
    _n, _t, hdr = bound
    await _weekly(client, hdr, count=5)
    before = await _instances(client, hdr)
    assert len(before) == 5

    r = await client.patch(f"/hq/calendar_events/{before[2]['id']}", headers=hdr,
                           json={"summary": "Split", "apply_to": "following"})
    assert r.status_code == 200, r.text

    after = await _instances(client, hdr)
    assert len(after) == 5                       # 2 + 3, not 2 + 5
    assert [d["attributes"]["summary"] for d in after][2:] == ["Split"] * 3


async def test_deleting_following_truncates_rather_than_removing(client, bound):
    _n, _t, hdr = bound
    await _weekly(client, hdr)
    before = await _instances(client, hdr)
    third = before[2]

    r = await client.request("DELETE", f"/hq/calendar_events/{third['id']}",
                             headers=hdr, json={"apply_to": "following"})
    assert r.status_code == 200, r.text

    after = await _instances(client, hdr)
    assert [d["attributes"]["starts_at"] for d in after] == \
           [d["attributes"]["starts_at"] for d in before[:2]]


async def test_following_needs_an_instance_id(client, bound):
    """A bare series id does not say where to split."""
    _n, _t, hdr = bound
    master = await _weekly(client, hdr)
    r = await client.patch(f"/hq/calendar_events/{master['id']}", headers=hdr,
                           json={"summary": "x", "apply_to": "following"})
    assert r.status_code == 422


# ---- categories -------------------------------------------------------------

async def test_put_categories_sets_multi_profile_assignment(client, bound):
    _n, _t, hdr = bound
    a = await _category(client, hdr, "Alex")
    b = await _category(client, hdr, "Bo")
    eid = (await client.post("/hq/calendar_events", headers=hdr,
                             json={"summary": "Shared", "category_ids": [a],
                                   "starts_at": "2026-09-01T12:00:00Z"})
           ).json()["data"]["id"]

    r = await client.put(f"/hq/calendar_events/{eid}/categories", headers=hdr,
                         json={"category_ids": [a, b]})
    assert r.status_code == 200, r.text
    assert [c["id"] for c in r.json()["data"]["relationships"]["categories"]["data"]] == [
        str(a), str(b)]
    assert {c["id"] for c in r.json()["included"]} == {str(a), str(b)}

    # Replacement, not accumulation.
    r = await client.put(f"/hq/calendar_events/{eid}/categories", headers=hdr,
                         json={"category_ids": [b]})
    assert [c["id"] for c in r.json()["data"]["relationships"]["categories"]["data"]] == [
        str(b)]


async def test_single_instance_inherits_then_diverges_on_categories(client, bound):
    _n, _t, hdr = bound
    a = await _category(client, hdr, "Alex")
    b = await _category(client, hdr, "Bo")
    master = await _weekly(client, hdr)
    await client.put(f"/hq/calendar_events/{master['id']}/categories", headers=hdr,
                     json={"category_ids": [a]})
    window = {"after": "2026-08-01T00:00:00Z", "before": "2026-08-31T23:59:59Z"}
    second = (await client.get("/hq/calendar_events", headers=hdr,
                               params=window)).json()["data"][1]["id"]

    r = await client.put(f"/hq/calendar_events/{second}/categories", headers=hdr,
                         json={"category_ids": [b]})
    assert r.status_code == 200, r.text

    data = (await client.get("/hq/calendar_events", headers=hdr, params=window)).json()["data"]
    assigned = [[c["id"] for c in e["relationships"]["categories"]["data"]] for e in data]
    assert assigned == [[str(a)], [str(b)], [str(a)], [str(a)], [str(a)]]


# ---- conditional GET --------------------------------------------------------

async def test_etag_returns_304_when_unchanged(client, bound):
    _n, _t, hdr = bound
    await _weekly(client, hdr)
    window = {"after": "2026-08-01T00:00:00Z", "before": "2026-08-31T23:59:59Z"}

    r = await client.get("/hq/calendar_events", headers=hdr, params=window)
    assert r.status_code == 200
    etag = r.headers["etag"]
    assert etag

    r = await client.get("/hq/calendar_events", params=window,
                         headers={**hdr, "If-None-Match": etag})
    assert r.status_code == 304
    assert r.headers["etag"] == etag
    assert r.content == b""

    # A weak validator for the same entity is still a match.
    r = await client.get("/hq/calendar_events", params=window,
                         headers={**hdr, "If-None-Match": f"W/{etag}"})
    assert r.status_code == 304

    # Any change to the payload invalidates it.
    await client.post("/hq/calendar_events", headers=hdr,
                      json={"summary": "New", "starts_at": "2026-08-05T12:00:00Z",
                            "category_ids": [await _category(client, hdr, "New")]})
    r = await client.get("/hq/calendar_events", params=window,
                         headers={**hdr, "If-None-Match": etag})
    assert r.status_code == 200
    assert r.headers["etag"] != etag


async def test_etag_varies_with_window(client, bound):
    _n, _t, hdr = bound
    await _weekly(client, hdr)
    a = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-08-31T23:59:59Z"})
    b = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-08-12T00:00:00Z"})
    assert a.headers["etag"] != b.headers["etag"]
    r = await client.get("/hq/calendar_events",
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-08-12T00:00:00Z"},
                         headers={**hdr, "If-None-Match": a.headers["etag"]})
    assert r.status_code == 200


async def test_one_sided_window_still_expands(client, bound):
    _n, _t, hdr = bound
    await _weekly(client, hdr, count=3)
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z"})
    assert [e["attributes"]["starts_at"] for e in r.json()["data"]] == [
        "2026-08-03T13:00:00.000Z", "2026-08-10T13:00:00.000Z",
        "2026-08-17T13:00:00.000Z"]


async def test_bad_window_is_422(client, bound):
    _n, _t, hdr = bound
    r = await client.get("/hq/calendar_events", headers=hdr, params={"after": "not-a-date"})
    assert r.status_code == 422
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-09-01T00:00:00Z",
                                 "before": "2026-08-01T00:00:00Z"})
    assert r.status_code == 422


# ---- DST (#25) --------------------------------------------------------------
#
# All four of these span a transition. Before #25 the first one put a series of
# all-day events on the wrong *date* for half the year, which is close to
# invisible in a UI and impossible to report cleanly.

async def _series(client, hdr, **attrs):
    body = {"timezone": "America/New_York",
            "category_ids": [await _category(client, hdr, attrs.get("summary", "P"))],
            **attrs}
    r = await client.post("/hq/calendar_events", headers=hdr, json=body)
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


async def _starts(client, hdr, after, before):
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": after, "before": before})
    assert r.status_code == 200, r.text
    return [e["attributes"]["starts_at"] for e in r.json()["data"]]


async def test_all_day_series_holds_utc_midnight_across_a_dst_boundary(client, bound):
    """
    The #25 regression. A daily all-day series from August to December crosses
    autumn-back; every occurrence must stay at 00:00Z, because the device reads
    an all-day event by its UTC date and 01:00Z on the 30th is the 29th in New
    York.
    """
    _n, _t, hdr = bound
    await _series(client, hdr, summary="Advent", all_day=True,
                  starts_at="2026-08-07T00:00:00Z", ends_at="2026-08-08T00:00:00Z",
                  rrule=["RRULE:FREQ=DAILY;UNTIL=20261130"])

    starts = await _starts(client, hdr, "2026-08-01T00:00:00Z", "2026-12-01T00:00:00Z")
    assert len(starts) == 116
    assert starts[0] == "2026-08-07T00:00:00.000Z"
    assert starts[-1] == "2026-11-30T00:00:00.000Z"
    assert all(s.endswith("T00:00:00.000Z") for s in starts)
    # …and no date is skipped or doubled, which is how an off-by-an-hour bug
    # usually shows up once it crosses midnight.
    days = {s[:10] for s in starts}
    assert len(days) == len(starts)


async def test_timed_series_keeps_wall_clock_across_both_transitions(client, bound):
    """
    The complement: a timed event must NOT hold its UTC instant. 09:00 in New
    York is 13:00Z under EDT and 14:00Z under EST, and the wall clock is what
    the user set.
    """
    _n, _t, hdr = bound
    await _series(client, hdr, summary="Standup",
                  starts_at="2026-10-06T13:00:00Z",      # 09:00 EDT, a Tuesday
                  ends_at="2026-10-06T13:30:00Z",
                  rrule=["RRULE:FREQ=WEEKLY;BYDAY=TU;UNTIL=20270420"])

    starts = await _starts(client, hdr, "2026-10-01T00:00:00Z", "2027-04-30T00:00:00Z")
    assert starts[0] == "2026-10-06T13:00:00.000Z"        # EDT
    assert "2026-11-03T14:00:00.000Z" in starts           # after autumn-back: EST
    assert "2027-03-16T13:00:00.000Z" in starts           # after spring-forward: EDT
    # A bare `UNTIL=20270420` is *midnight* on the 20th, so the 09:00
    # occurrence that day falls outside it and the 13th is the last one.
    assert starts[-1] == "2027-04-13T13:00:00.000Z"


async def test_series_in_a_zone_without_dst_is_unchanged(client, bound):
    """Phoenix never shifts, so every occurrence keeps one offset."""
    _n, _t, hdr = bound
    await _series(client, hdr, summary="Sunrise", timezone="America/Phoenix",
                  starts_at="2026-10-06T16:00:00Z",       # 09:00 MST
                  ends_at="2026-10-06T17:00:00Z",
                  rrule=["RRULE:FREQ=WEEKLY;BYDAY=TU;UNTIL=20261215"])

    starts = await _starts(client, hdr, "2026-10-01T00:00:00Z", "2026-12-31T00:00:00Z")
    assert all(s.endswith("T16:00:00.000Z") for s in starts)


async def test_southern_hemisphere_transition_runs_the_other_way(client, bound):
    """
    Auckland goes *forward* in September, so the UTC instant moves the opposite
    way from New York's. Catches a fix that hard-codes the sign of the shift.
    """
    _n, _t, hdr = bound
    await _series(client, hdr, summary="Kai", timezone="Pacific/Auckland",
                  starts_at="2026-09-01T21:00:00Z",       # 09:00 NZST (UTC+12)
                  ends_at="2026-09-01T22:00:00Z",
                  rrule=["RRULE:FREQ=WEEKLY;BYDAY=TU;UNTIL=20261201"])

    starts = await _starts(client, hdr, "2026-08-01T00:00:00Z", "2026-12-31T00:00:00Z")
    # DTSTART lands on a Wednesday in Auckland, so BYDAY=TU first fires on
    # Tue 8 Sep — 09:00 NZST, which is 21:00Z the day before.
    assert starts[0] == "2026-09-07T21:00:00.000Z"        # NZST (UTC+12)
    # From 27 Sep it is NZDT (UTC+13), so 09:00 local becomes 20:00Z — the
    # offset moves the *opposite* way from New York's.
    assert "2026-09-28T20:00:00.000Z" in starts
    assert starts[-1] == "2026-11-23T20:00:00.000Z"       # UNTIL is midnight, as above
    assert starts == sorted(starts)


# ---- profiles are mandatory (#31) -------------------------------------------

async def test_create_without_a_profile_is_rejected(client, bound):
    """
    The device's own editor refuses to save an event with no profile, so an
    event without one is a row it can render but never modify — the user finds
    out only when they try to edit. Better to fail at the door.
    """
    _n, _t, hdr = bound
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Orphan", "starts_at": "2026-09-01T12:00:00Z"})
    assert r.status_code == 422
    assert "profile" in r.json()["detail"]["errors"][0]

    # …and nothing was left behind by the rejected write.
    r = await client.get("/hq/calendar_events", headers=hdr,
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-10-01T00:00:00Z"})
    assert r.json()["data"] == []


async def test_an_empty_category_list_is_rejected_too(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Orphan", "starts_at": "2026-09-01T12:00:00Z",
        "category_ids": []})
    assert r.status_code == 422


async def test_patch_may_not_strip_the_last_profile(client, bound):
    """Clearing the categories would recreate exactly the state we just banned."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    eid = (await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Keeps a profile", "starts_at": "2026-09-01T12:00:00Z",
        "category_ids": [cid]})).json()["data"]["id"]

    r = await client.patch(f"/hq/calendar_events/{eid}", headers=hdr,
                           json={"category_ids": []})
    assert r.status_code == 422

    # Omitting the key entirely still means "leave the profiles alone".
    r = await client.patch(f"/hq/calendar_events/{eid}", headers=hdr,
                           json={"summary": "Renamed"})
    assert r.status_code == 200
    assert r.json()["data"]["relationships"]["categories"]["data"] == [
        {"id": str(cid), "type": "category"}]


# ---------------------------------------------------------------------------
# geocode (#197)
# ---------------------------------------------------------------------------

async def test_geocode_answers_with_the_event(client, bound):
    """
    The client declares this returning `CalendarAddEventResponse` -- the same
    document `editCalendarEvent` returns -- and pulls a Float lat/lng out of it.

    We do not geocode, so it answers with the event as it stands. The point is
    that the answer is *well-formed*: this used to fall through to the 501
    catch-all, and a 501 surfaces in the app as a generic error with the real
    cause invisible, which is how #177 and #192 both presented.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    made = await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Dentist", "starts_at": "2026-09-01T14:00:00Z",
        "ends_at": "2026-09-01T15:00:00Z", "timezone": "America/New_York",
        "location": "Main St", "category_ids": [cid]})
    assert made.status_code == 200, made.text
    event_id = made.json()["data"]["id"]

    r = await client.post(f"/hq/calendar_events/{event_id}/geocode", headers=hdr)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["id"] == str(event_id)
    assert data["attributes"]["summary"] == "Dentist"
    assert data["attributes"]["location"] == "Main St"


async def test_geocode_works_on_a_recurring_occurrence(client, bound):
    """
    The live request was for `189-1786798800` — a generated occurrence, not a
    stored row. `resolve_event` handles the composite id, and this pins that
    down: the id the frame actually sends is the one that has to work.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    made = await client.post("/hq/calendar_events", headers=hdr, json={
        "summary": "Standup", "starts_at": "2026-09-01T14:00:00Z",
        "ends_at": "2026-09-01T14:15:00Z", "timezone": "America/New_York",
        "rrule": ["RRULE:FREQ=DAILY"], "category_ids": [cid]})
    assert made.status_code == 200, made.text
    master_id = made.json()["data"]["id"]

    listed = await client.get(
        "/hq/calendar_events?after=2026-09-01T00:00:00.000Z"
        "&before=2026-09-07T23:59:00.000Z", headers=hdr)
    occurrence = next(d["id"] for d in listed.json()["data"]
                      if "-" in str(d["id"]) and str(d["id"]) != str(master_id))

    r = await client.post(f"/hq/calendar_events/{occurrence}/geocode", headers=hdr)
    assert r.status_code == 200, r.text


async def test_geocode_on_a_missing_event_is_not_a_500(client, bound):
    _n, _t, hdr = bound
    r = await client.post("/hq/calendar_events/999999/geocode", headers=hdr)
    assert r.status_code == 404, r.text
