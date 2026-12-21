"""
Chore behaviours the real client depends on.

Both were found by pointing a live device at this API on 2026-08-07; the whole
suite passed while tasks were unusable. #180 and #185 were found the same way
and are the same shape: a row the client cannot file anywhere is dropped
silently, so the API looks correct and the screen is empty.
"""
import datetime as dt


async def _profile(client, hdr, label="Casey"):
    r = await client.post("/hq/categories", headers=hdr, data={"label": label})
    return r.json()["data"]["id"]


async def test_chores_side_load_their_categories(client, bound):
    """
    Without the category in `included` the client cannot resolve
    relationships.category and shows every task as Up For Grabs.
    """
    _n, _t, hdr = bound
    cid = await _profile(client, hdr)
    await client.post("/hq/chores", headers=hdr,
                      data={"summary": "Dishes", "category_id": cid})

    r = await client.get("/hq/chores", headers=hdr)
    assert r.status_code == 200
    body = r.json()
    inc = body.get("included") or []
    assert [i for i in inc if i["type"] == "category"], "categories must be side-loaded"
    assert body["data"][0]["relationships"]["category"]["data"]["id"] == str(cid)


async def test_reassign_with_empty_category_id_does_not_422(client, bound):
    """
    Form bodies send `category_id` with an empty value, which coerces to None.
    That must not 422 — it made reassignment impossible.
    """
    _n, _t, hdr = bound
    a = await _profile(client, hdr, "A")
    made = await client.post("/hq/chores", headers=hdr,
                             data={"summary": "Bins", "category_id": a})
    chore_id = made.json()["data"]["id"]

    r = await client.patch(f"/hq/chores/{chore_id}", headers=hdr,
                           data={"summary": "Bins out", "category_id": ""})
    assert r.status_code == 200, f"empty category_id must not 422: {r.text[:200]}"
    assert r.json()["data"]["relationships"]["category"]["data"]["id"] == str(a)


async def test_reassign_to_another_profile(client, bound):
    _n, _t, hdr = bound
    a = await _profile(client, hdr, "A")
    b = await _profile(client, hdr, "B")
    made = await client.post("/hq/chores", headers=hdr,
                             data={"summary": "Move me", "category_id": a})
    chore_id = made.json()["data"]["id"]

    r = await client.patch(f"/hq/chores/{chore_id}", headers=hdr,
                           data={"category_id": b})
    assert r.status_code == 200
    assert r.json()["data"]["relationships"]["category"]["data"]["id"] == str(b)


async def test_a_routine_chore_carries_its_hour(client, bound):
    """
    #185. Routines are keyed by hour, not by name.

    `RoutineTimePeriodDataModel` is `Morning(6), Afternoon(14), Evening(20)` and
    the client files a chore into a period by comparing hours. A chore with a
    block name and no `start_time` goes out flagged as a routine that belongs to
    no period, and the client drops it — stored, served 200, rendered nowhere.
    """
    _n, _t, hdr = bound
    today = dt.date.today().isoformat()
    made = await client.post("/hq/chores", headers=hdr,
                             data={"summary": "Empty the dishwasher",
                                   "routine_block": "morning",
                                   "start": today})
    assert made.status_code in (200, 201), made.text
    a = made.json()["data"]["attributes"]
    assert a["routine"] is True
    assert a["start_time"] == "06:00", \
        "a routine without an hour cannot be placed in a period"
    # And the class has to agree with the time it was just given: `classify`
    # reads `start_time`, which is why the hour is set on the column rather
    # than derived on the way out.
    assert a["chore_class"] == "timed"


async def test_an_explicit_routine_time_is_respected(client, bound):
    """Deriving the hour must not overwrite one somebody chose."""
    _n, _t, hdr = bound
    made = await client.post("/hq/chores", headers=hdr,
                             data={"summary": "Late dishes",
                                   "routine_block": "evening",
                                   "start_time": "21:30"})
    assert made.json()["data"]["attributes"]["start_time"] == "21:30"
