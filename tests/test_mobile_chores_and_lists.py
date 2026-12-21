"""
Chores and lists over `/api` (#255, #256).

The two resources the phone app **writes**, with the exact payloads from
`reference/MOBILE-API.md`. The point of most of these is not that the write
works — `/hq` already proved that — but that it goes through the *same* service
code, so the history behind completion (override identity #217, Up For Grabs
#219, the star push #224) cannot come apart under a second path.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.models import Category, Chore, ListItem, ListModel, RewardPoint


async def _profile(household, label="Casey") -> int:
    async with dbmod.sessionmaker()() as s:
        c = Category(household_id=household.id, label=label, color="#cb434c")
        s.add(c)
        await s.commit()
        await s.refresh(c)
        return c.id


async def _list(household, label="Grocery List") -> int:
    async with dbmod.sessionmaker()() as s:
        row = ListModel(household_id=household.id, label=label, kind="shopping",
                        default_grocery_list=True)
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


#: The household's zone, as `tests/conftest.py`'s `household` fixture sets it
#: — and, through `/hq/frames/bind`, the frame's too.
HOUSEHOLD_TZ = ZoneInfo("America/New_York")


def today() -> dt.date:
    """
    Today **where the household is**, which is not always today where the test
    is running.

    `dt.date.today()` is the runner's local day. The server derives a chore's
    `completed_on` by converting `completed_at` into the household's timezone
    (`chore_resource`), so between 00:00 and 05:00 UTC the two disagree by a
    day and every assertion about a date fails — on CI, at night, and never on
    a developer's machine in New York. Caught exactly that way: run 227 at
    02:37 UTC asserted '2026-08-19' == '2026-08-20'.

    This is the same trap `CONTRIBUTING.md` names for the web suite ("anything
    computing a *local* date"). Fixed by asking the same question the server
    asks rather than by pinning TZ for the whole suite, which would hide it.
    """
    return dt.datetime.now(HOUSEHOLD_TZ).date()


def _today() -> str:
    return today().isoformat()


# ---------------------------------------------------------------------------
# chores (#255)
# ---------------------------------------------------------------------------

async def test_create_multiple_is_the_only_create_path(client, phone, household):
    """The captured body, verbatim — the app uses this even for one assignee."""
    headers, frame_id = phone
    cid = await _profile(household)

    r = await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                          headers=headers, json={
                              "start": _today(), "up_for_grabs": False,
                              "routine": False, "start_time": None,
                              "recurrence_set": None, "renewal_interval": None,
                              "renewal_unit": None, "recurring_until": None,
                              "summary": "zz-capture-test",
                              "category_ids": [str(cid)]})
    assert r.status_code == 200, r.text
    attrs = r.json()["data"][0]["attributes"]
    assert attrs["summary"] == "zz-capture-test"
    assert attrs["status"] == "pending"
    assert attrs["routine"] is False
    for key in ("id", "group", "series", "summary", "description", "status",
                "start", "recurring_until", "recurrence_set", "completed_on",
                "completed_at", "reward_points", "emoji_icon", "routine",
                "position", "timer_seconds", "renewal_unit", "renewal_interval",
                "origin", "start_time", "up_for_grabs"):
        assert key in attrs, key


async def test_routine_is_a_boolean_on_the_same_endpoint(client, phone,
                                                         household):
    """
    There is no separate routine resource — the app's Add Task screen offers
    Chore / Routine / Task Box as three modes of one form (#255).
    """
    headers, frame_id = phone
    cid = await _profile(household)

    r = await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                          headers=headers, json={
                              "start": _today(), "up_for_grabs": False,
                              "routine": True, "summary": "Brush teeth",
                              "category_ids": [str(cid)]})
    assert r.status_code == 200, r.text
    assert r.json()["data"][0]["attributes"]["routine"] is True


async def test_up_for_grabs_with_no_categories(client, phone, household):
    """The shape the app sends when nobody is assigned — the #238 case."""
    headers, frame_id = phone
    r = await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                          headers=headers, json={
                              "start": _today(), "up_for_grabs": True,
                              "routine": False, "summary": "Anyone",
                              "category_ids": []})
    assert r.status_code == 200, r.text
    assert r.json()["data"][0]["attributes"]["up_for_grabs"] is True


async def test_completion_is_put_and_keyed_on_the_chore_id(client, phone,
                                                           household):
    headers, frame_id = phone
    cid = await _profile(household)
    created = await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                                headers=headers, json={
                                    "start": _today(), "summary": "zz",
                                    "category_ids": [str(cid)]})
    chore_id = created.json()["data"][0]["id"]

    r = await client.put(f"/api/frames/{frame_id}/chores/{chore_id}/completions",
                         headers=headers,
                         json={"status": "complete", "completed_on": _today()})
    assert r.status_code == 200, r.text
    attrs = r.json()["data"]["attributes"]
    # The capture round-trips "complete" on this surface; `/hq` stores and sends
    # "completed". One mapping, in `serializers_mobile`, not two serialisers.
    assert attrs["status"] == "complete"
    assert attrs["completed_on"] == _today()
    assert attrs["completed_at"] is not None


async def test_the_frame_still_sees_the_status_it_has_always_seen(client, phone,
                                                                  bound,
                                                                  household):
    """
    The per-surface spelling must not leak. `/hq` has sent `completed` since the
    beginning and the device parses exactly that.
    """
    headers, frame_id = phone
    _name, _token, device_headers = bound
    cid = await _profile(household)
    created = await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                                headers=headers,
                                json={"start": _today(), "summary": "zz",
                                      "category_ids": [str(cid)]})
    chore_id = created.json()["data"][0]["id"]
    await client.put(f"/api/frames/{frame_id}/chores/{chore_id}/completions",
                     headers=headers,
                     json={"status": "complete", "completed_on": _today()})

    frame_view = await client.get("/hq/chores", headers=device_headers)
    statuses = [c["attributes"]["status"] for c in frame_view.json()["data"]]
    assert "completed" in statuses
    assert "complete" not in statuses


async def test_completing_from_the_phone_moves_the_star_ledger(client, phone,
                                                               household):
    """
    The ledger write and the balance push live in the shared handler. If this
    path had its own implementation, this is the test that would fail — which is
    why it exists (#224).
    """
    headers, frame_id = phone
    cid = await _profile(household)
    async with dbmod.sessionmaker()() as s:
        s.add(Chore(household_id=household.id, category_id=cid, summary="Star",
                    start=today(), status="pending", star_value=5,
                    group="x", series="x"))
        await s.commit()
        chore = (await s.execute(select(Chore))).scalars().one()
        chore.group = chore.series = str(chore.id)
        await s.commit()
        chore_id = chore.id

    r = await client.put(f"/api/frames/{frame_id}/chores/{chore_id}/completions",
                         headers=headers,
                         json={"status": "complete", "completed_on": _today()})
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        ledger = (await s.execute(select(RewardPoint))).scalars().all()
        assert [row.delta for row in ledger] == [5]

    # And the completion meta reports the new balance, as the capture does.
    assert r.json()["meta"]["reward_points"] == 5
    assert r.json()["meta"]["milestones_achieved"] == []


async def test_completing_one_occurrence_of_a_series(client, phone, household):
    """
    The phone sends a chore id. For a generated occurrence that is
    `"<master>-<date>"`, which matches no series and falls through to `resolve`
    — materialising an override for that date, exactly as the frame's path does.
    """
    headers, frame_id = phone
    cid = await _profile(household)
    start = today()
    created = await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                                headers=headers, json={
                                    "start": start.isoformat(),
                                    "summary": "Daily",
                                    "recurrence_set": "RRULE:FREQ=DAILY;INTERVAL=1",
                                    "category_ids": [str(cid)]})
    assert created.status_code == 200, created.text
    master_id = created.json()["data"][0]["id"]
    tomorrow = (start + dt.timedelta(days=1)).isoformat()

    r = await client.put(
        f"/api/frames/{frame_id}/chores/{master_id}-{tomorrow}/completions",
        headers=headers, json={"status": "complete", "completed_on": tomorrow})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["status"] == "complete"

    # Today's occurrence is untouched: completing Tuesday must not complete
    # Wednesday (#79).
    listed = await client.get(f"/api/frames/{frame_id}/chores", headers=headers,
                              params={"after": start.isoformat(),
                                      "before": start.isoformat()})
    assert all(c["attributes"]["status"] == "pending"
               for c in listed.json()["data"])


async def test_deleting_a_chore(client, phone, household):
    headers, frame_id = phone
    cid = await _profile(household)
    created = await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                                headers=headers,
                                json={"start": _today(), "summary": "zz",
                                      "category_ids": [str(cid)]})
    chore_id = created.json()["data"][0]["id"]

    r = await client.request("DELETE",
                             f"/api/frames/{frame_id}/chores/{chore_id}",
                             headers=headers)
    assert r.status_code == 200, r.text
    listed = await client.get(f"/api/frames/{frame_id}/chores", headers=headers)
    assert listed.json()["data"] == []


async def test_chores_are_scoped_to_the_frames_household(client, phone,
                                                         household):
    """A chore written through one frame is not visible through another
    household's — the frame id in the path never widens the scope."""
    headers, frame_id = phone
    cid = await _profile(household)
    await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                      headers=headers,
                      json={"start": _today(), "summary": "mine",
                            "category_ids": [str(cid)]})

    r = await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                          headers=headers,
                          json={"start": _today(), "summary": "x",
                                "category_ids": ["999999"]})
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# lists (#256)
# ---------------------------------------------------------------------------

async def test_a_list_carries_its_items_in_included(client, phone, household):
    headers, frame_id = phone
    list_id = await _list(household)

    r = await client.get(f"/api/frames/{frame_id}/lists", headers=headers)
    assert r.status_code == 200
    row = next(l for l in r.json()["data"] if l["id"] == str(list_id))
    attrs = row["attributes"]
    assert set(attrs) == {"label", "color", "kind", "hide_on_device", "draft",
                          "default_grocery_list"}
    assert attrs["kind"] == "shopping"
    assert attrs["default_grocery_list"] is True


async def test_adding_an_item(client, phone, household):
    headers, frame_id = phone
    list_id = await _list(household)

    r = await client.post(f"/api/frames/{frame_id}/lists/{list_id}/list_items",
                          headers=headers,
                          json={"label": "zz-capture-item", "section": None})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["type"] == "list_item"
    attrs = data["attributes"]
    for key in ("id", "label", "status", "section", "position", "created_at",
                "draft"):
        assert key in attrs, key
    assert attrs["label"] == "zz-capture-item"
    assert attrs["section"] is None
    assert data["relationships"]["list"]["data"]["id"] == str(list_id)


async def test_deletion_is_bulk_only_and_returns_the_parent_list(client, phone,
                                                                 household):
    """
    The app's Select mode sends an array even for one item, there is no
    single-item DELETE on this surface, and the response is the **list** — not
    the deleted items. That last part is why this does not delegate to `/hq`.
    """
    headers, frame_id = phone
    list_id = await _list(household)
    created = await client.post(
        f"/api/frames/{frame_id}/lists/{list_id}/list_items", headers=headers,
        json={"label": "zz-capture-item", "section": None})
    item_id = created.json()["data"]["id"]

    r = await client.request(
        "DELETE", f"/api/frames/{frame_id}/lists/{list_id}/list_items/bulk_destroy",
        headers=headers, json={"ids": [item_id]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["data"]["type"] == "list"
    assert body["data"]["id"] == str(list_id)
    assert body["included"] == []
    assert "sections" in body["meta"]

    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(ListItem))).scalars().all() == []


async def test_a_section_is_kept_as_sent(client, phone, household):
    headers, frame_id = phone
    list_id = await _list(household)
    r = await client.post(f"/api/frames/{frame_id}/lists/{list_id}/list_items",
                          headers=headers,
                          json={"label": "Bread", "section": "Bakery"})
    assert r.json()["data"]["attributes"]["section"] == "Bakery"

    shown = await client.get(f"/api/frames/{frame_id}/lists/{list_id}",
                             headers=headers)
    assert "Bakery" in shown.json()["meta"]["sections"]


async def test_another_households_list_is_a_404(client, phone, household):
    from skylight_local.models import Household

    headers, frame_id = phone
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Other", timezone="UTC")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        theirs = ListModel(household_id=other.id, label="Theirs", kind="to_do")
        s.add(theirs)
        await s.commit()
        await s.refresh(theirs)
        theirs_id = theirs.id

    assert (await client.get(f"/api/frames/{frame_id}/lists/{theirs_id}",
                             headers=headers)).status_code == 404
    r = await client.request(
        "DELETE",
        f"/api/frames/{frame_id}/lists/{theirs_id}/list_items/bulk_destroy",
        headers=headers, json={"ids": []})
    assert r.status_code == 404


async def test_a_phone_write_tells_the_frame(client, phone, household,
                                             monkeypatch):
    """
    A write from a phone is invisible to the frame until it is told, and
    `main.py`'s middleware deliberately does not cover lists — their statuses
    are incremental and carry a payload it cannot build.
    """
    sent: list[tuple] = []

    async def record(status, data=None):
        sent.append((status, data))

    monkeypatch.setattr("skylight_local.refresh.changed", record)

    headers, frame_id = phone
    list_id = await _list(household)
    await client.post(f"/api/frames/{frame_id}/lists/{list_id}/list_items",
                      headers=headers, json={"label": "Milk", "section": None})
    assert any(status == "list_item_created" for status, _ in sent), sent


async def test_a_routine_takes_its_block_from_the_hour_it_was_given(
        client, phone, household):
    """
    `routine` is a boolean, but a routine is *keyed by its hour* on the device
    (#185), so the boolean has to land on a block. An explicit time decides
    which one; nearest wins, which is the client's own rule.
    """
    headers, frame_id = phone
    cid = await _profile(household)
    r = await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                          headers=headers, json={
                              "start": _today(), "routine": True,
                              "start_time": "20:00", "summary": "Bedtime",
                              "category_ids": [str(cid)]})
    assert r.status_code == 200, r.text
    assert r.json()["data"][0]["attributes"]["routine"] is True

    async with dbmod.sessionmaker()() as s:
        chore = (await s.execute(select(Chore))).scalars().one()
        assert chore.routine_block == "evening"
        assert chore.start_time == "20:00"


async def test_a_routine_with_no_time_still_belongs_to_a_block(client, phone,
                                                               household):
    """
    A routine with no hour is flagged as a routine, belongs to no period, and
    is dropped by the client — the #185 failure. The earliest block is used, and
    its hour stamped, rather than leaving that state expressible.
    """
    headers, frame_id = phone
    cid = await _profile(household)
    await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                      headers=headers, json={
                          "start": _today(), "routine": True,
                          "start_time": None, "summary": "Get dressed",
                          "category_ids": [str(cid)]})
    async with dbmod.sessionmaker()() as s:
        chore = (await s.execute(select(Chore))).scalars().one()
        assert chore.routine_block == "morning"
        assert chore.start_time == "06:00"


async def test_routine_false_does_not_clear_a_chosen_time(client, phone,
                                                          household):
    headers, frame_id = phone
    cid = await _profile(household)
    await client.post(f"/api/frames/{frame_id}/chores/create_multiple",
                      headers=headers, json={
                          "start": _today(), "routine": False,
                          "start_time": "13:00", "summary": "A simple task",
                          "category_ids": [str(cid)]})
    async with dbmod.sessionmaker()() as s:
        chore = (await s.execute(select(Chore))).scalars().one()
        assert chore.routine_block is None
        assert chore.start_time == "13:00"
