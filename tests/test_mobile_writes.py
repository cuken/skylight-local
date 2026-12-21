"""
The phone app's write surface, and the reads the capture missed.

Shapes here come from `reference/MOBILE-API-WRITES.md` — measured by asking the
real service, not by watching the app. Where that distinction matters a test
says so.
"""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import (Category, Frame, Household, ListModel,
                                   Reward, TaskBoxItem, new_token)
from skylight_local.seed import seed_household

HOUSEHOLD_TZ = ZoneInfo("America/New_York")


def today() -> str:
    """Today where the household is — see `test_mobile_chores_and_lists`."""
    return dt.datetime.now(HOUSEHOLD_TZ).date().isoformat()


async def _profile(household) -> int:
    async with dbmod.sessionmaker()() as s:
        c = Category(household_id=household.id, label="Casey", color="#cb434c")
        s.add(c)
        await s.commit()
        await s.refresh(c)
        return c.id


async def _list(household) -> int:
    async with dbmod.sessionmaker()() as s:
        row = ListModel(household_id=household.id, label="Grocery", kind="shopping",
                        default_grocery_list=True)
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


# ---------------------------------------------------------------------------
# chores
# ---------------------------------------------------------------------------

async def test_a_chore_can_be_edited(client, phone, household):
    headers, f = phone
    cid = await _profile(household)
    created = await client.post(f"/api/frames/{f}/chores/create_multiple",
                                headers=headers,
                                json={"start": today(), "summary": "before",
                                      "category_ids": [str(cid)]})
    chore = created.json()["data"][0]["id"]

    for method in ("patch", "put"):
        r = await getattr(client, method)(
            f"/api/frames/{f}/chores/{chore}", headers=headers,
            json={"summary": f"after-{method}"})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["attributes"]["summary"] == f"after-{method}"


async def test_an_edit_carries_reward_points_but_not_milestones(client, phone,
                                                                household):
    """
    Measured: a plain edit's `meta` is `reward_points` alone, where the captured
    *completion* response carries `milestones_achieved` next to it. Reproduced
    rather than tidied into one shape.
    """
    headers, f = phone
    cid = await _profile(household)
    created = await client.post(f"/api/frames/{f}/chores/create_multiple",
                                headers=headers,
                                json={"start": today(), "summary": "x",
                                      "category_ids": [str(cid)]})
    chore = created.json()["data"][0]["id"]

    edit = await client.patch(f"/api/frames/{f}/chores/{chore}", headers=headers,
                              json={"summary": "y"})
    assert set(edit.json()["meta"]) == {"reward_points"}

    done = await client.put(f"/api/frames/{f}/chores/{chore}/completions",
                            headers=headers,
                            json={"status": "complete", "completed_on": today()})
    assert set(done.json()["meta"]) == {"reward_points", "milestones_achieved"}


async def test_chore_search_takes_search_query_not_q(client, phone, household):
    """
    `/hq` spells it `q`; this surface spells it `search_query`. The real service
    answers a bare call with `{"errors":{"search_query":["can't be blank"]}}`,
    which is how the name was established.
    """
    headers, f = phone
    cid = await _profile(household)
    await client.post(f"/api/frames/{f}/chores/create_multiple", headers=headers,
                      json={"start": today(), "summary": "findme",
                            "category_ids": [str(cid)]})

    hit = await client.get(f"/api/frames/{f}/chores/search?search_query=findme",
                           headers=headers)
    assert hit.status_code == 200
    assert [c["attributes"]["summary"] for c in hit.json()["data"]] == ["findme"]

    # `q` is not the parameter, so it finds nothing rather than everything.
    miss = await client.get(f"/api/frames/{f}/chores/search?q=findme",
                            headers=headers)
    assert miss.json()["data"] == []


# ---------------------------------------------------------------------------
# task box
# ---------------------------------------------------------------------------

async def test_the_task_box_can_be_written(client, phone, household):
    headers, f = phone
    r = await client.post(f"/api/frames/{f}/task_box/items", headers=headers,
                          json={"summary": "Walk the dog", "routine": False})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["type"] == "task_box_item"       # confirmed against the service
    assert data["attributes"]["summary"] == "Walk the dog"
    item = data["id"]

    listed = await client.get(f"/api/frames/{f}/task_box/items", headers=headers)
    assert "Walk the dog" in [i["attributes"]["summary"]
                              for i in listed.json()["data"]]

    # 204 with no body -- the only endpoint on this surface that answers so.
    gone = await client.delete(f"/api/frames/{f}/task_box/items/{item}",
                               headers=headers)
    assert gone.status_code == 204
    assert gone.content == b""

    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(TaskBoxItem).where(
            TaskBoxItem.summary == "Walk the dog"))).scalars().all()
        assert rows == []


async def test_a_task_box_item_needs_a_summary(client, phone):
    headers, f = phone
    r = await client.post(f"/api/frames/{f}/task_box/items", headers=headers,
                          json={"emoji_icon": "🧹"})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# list items — the two spellings of "done"
# ---------------------------------------------------------------------------

async def test_a_list_item_is_completed_not_complete(client, phone, household):
    """
    **The trap.** A chore is marked done with `"complete"` and a list item with
    `"completed"`, on the same API. The real service answers 500 to a list item
    sent `"complete"`; we answer 422, which is the same refusal without the
    crash — what must not happen is accepting it and silently doing nothing.
    """
    headers, f = phone
    lid = await _list(household)
    created = await client.post(f"/api/frames/{f}/lists/{lid}/list_items",
                                headers=headers, json={"label": "milk"})
    item = created.json()["data"]["id"]

    ok = await client.patch(f"/api/frames/{f}/lists/{lid}/list_items/{item}",
                            headers=headers, json={"status": "completed"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["attributes"]["status"] == "completed"

    bad = await client.patch(f"/api/frames/{f}/lists/{lid}/list_items/{item}",
                             headers=headers, json={"status": "complete"})
    assert bad.status_code == 422
    assert bad.status_code != 500


async def test_a_list_item_can_be_renamed_and_unchecked(client, phone, household):
    headers, f = phone
    lid = await _list(household)
    created = await client.post(f"/api/frames/{f}/lists/{lid}/list_items",
                                headers=headers, json={"label": "milk"})
    item = created.json()["data"]["id"]

    r = await client.put(f"/api/frames/{f}/lists/{lid}/list_items/{item}",
                         headers=headers, json={"label": "oat milk"})
    assert r.json()["data"]["attributes"]["label"] == "oat milk"

    await client.patch(f"/api/frames/{f}/lists/{lid}/list_items/{item}",
                       headers=headers, json={"status": "completed"})
    back = await client.patch(f"/api/frames/{f}/lists/{lid}/list_items/{item}",
                              headers=headers, json={"status": "pending"})
    assert back.json()["data"]["attributes"]["status"] == "pending"


async def test_single_item_delete_exists_and_returns_the_item(client, phone,
                                                              household):
    """
    `MOBILE-API.md` says deletion is bulk-only and no single-item DELETE
    exists. True of what the app sends; false of the service, which routes this
    and answers with the deleted item — where `/hq` answers with nothing.
    """
    headers, f = phone
    lid = await _list(household)
    created = await client.post(f"/api/frames/{f}/lists/{lid}/list_items",
                                headers=headers, json={"label": "eggs"})
    item = created.json()["data"]["id"]

    r = await client.delete(f"/api/frames/{f}/lists/{lid}/list_items/{item}",
                            headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["type"] == "list_item"
    assert r.json()["data"]["attributes"]["label"] == "eggs"

    shown = await client.get(f"/api/frames/{f}/lists/{lid}", headers=headers)
    assert shown.json()["included"] == []


async def test_a_list_itself_can_be_renamed(client, phone, household):
    headers, f = phone
    lid = await _list(household)
    r = await client.patch(f"/api/frames/{f}/lists/{lid}", headers=headers,
                           json={"label": "Weekly Shop"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["label"] == "Weekly Shop"


# ---------------------------------------------------------------------------
# resource types that differ by how you ask
# ---------------------------------------------------------------------------

async def test_a_profile_update_answers_category_detail(client, phone, household):
    headers, f = phone
    cid = await _profile(household)
    listed = await client.get(f"/api/frames/{f}/categories", headers=headers)
    assert listed.json()["data"][0]["type"] == "category"

    updated = await client.patch(f"/api/frames/{f}/categories/{cid}",
                                 headers=headers, json={"label": "Casey2"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["type"] == "category_detail"
    assert updated.json()["data"]["attributes"]["label"] == "Casey2"


async def test_a_frame_update_answers_approved_viewer_frame(client, phone):
    headers, f = phone
    listed = await client.get("/api/frames", headers=headers)
    assert listed.json()["data"][0]["type"] == "frame"

    updated = await client.patch(f"/api/frames/{f}", headers=headers,
                                 json={"brightness": 200})
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["type"] == "approved_viewer_frame"
    assert updated.json()["data"]["attributes"]["brightness"] == 200


async def test_the_hq_settings_spelling_is_not_offered(client, phone):
    """`PUT /api/frames/{f}/settings` has no route upstream, so it has none here."""
    headers, f = phone
    r = await client.put(f"/api/frames/{f}/settings", headers=headers,
                         json={"brightness": 100})
    assert r.status_code == 501


async def test_a_device_update_is_a_frame_update(client, phone):
    headers, f = phone
    r = await client.patch(f"/api/frames/{f}/devices/{f}", headers=headers,
                           json={"brightness": 210})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["type"] == "device"
    assert r.json()["data"]["attributes"]["brightness"] == 210

    async with dbmod.sessionmaker()() as s:
        assert (await s.get(Frame, f)).brightness == 210

    assert (await client.patch(f"/api/frames/{f}/devices/999999",
                               headers=headers, json={})).status_code == 404


# ---------------------------------------------------------------------------
# calendar
# ---------------------------------------------------------------------------

async def test_calendar_events_are_full_crud(client, phone, household):
    headers, f = phone
    cid = await _profile(household)
    created = await client.post(f"/api/frames/{f}/calendar_events", headers=headers,
                                json={"summary": "Dentist",
                                      "starts_at": "2026-08-26T15:00:00Z",
                                      "ends_at": "2026-08-26T16:00:00Z",
                                      "category_ids": [str(cid)]})
    assert created.status_code == 200, created.text
    event = created.json()["data"]["id"]

    edited = await client.patch(f"/api/frames/{f}/calendar_events/{event}",
                                headers=headers, json={"summary": "Dentist ✅"})
    assert edited.json()["data"]["attributes"]["summary"] == "Dentist ✅"

    assert (await client.delete(f"/api/frames/{f}/calendar_events/{event}",
                                headers=headers)).status_code == 200


async def test_calendar_search_takes_search_query(client, phone, household):
    headers, f = phone
    cid = await _profile(household)
    await client.post(f"/api/frames/{f}/calendar_events", headers=headers,
                      json={"summary": "Piano lesson",
                            "starts_at": "2026-08-26T15:00:00Z",
                            "ends_at": "2026-08-26T16:00:00Z",
                            "category_ids": [str(cid)]})

    hit = await client.get(f"/api/frames/{f}/calendar_events/search"
                           f"?search_query=piano", headers=headers)
    assert hit.status_code == 200, hit.text
    assert [e["attributes"]["summary"] for e in hit.json()["data"]] == ["Piano lesson"]
    assert hit.json()["meta"]["total"] == 1

    empty = await client.get(f"/api/frames/{f}/calendar_events/search",
                             headers=headers)
    assert empty.json()["data"] == []


async def test_countdowns_require_a_timezone(client, phone):
    """
    Reproduced deliberately: a countdown rendered in the wrong zone is off by a
    day at exactly the moment it matters, so a default would be worse than a
    refusal.
    """
    headers, f = phone
    bare = await client.get(f"/api/frames/{f}/calendar_events/countdowns",
                            headers=headers)
    assert bare.status_code == 422
    assert "Timezone is required." in bare.json()["detail"]["errors"]

    ok = await client.get(f"/api/frames/{f}/calendar_events/countdowns"
                          f"?timezone=America/New_York", headers=headers)
    assert ok.status_code == 200


# ---------------------------------------------------------------------------
# rewards
# ---------------------------------------------------------------------------

async def test_creating_a_reward_answers_201_and_needs_a_profile(client, phone,
                                                                 household):
    headers, f = phone
    cid = await _profile(household)

    # 201, where every other create on this surface answers 200.
    r = await client.post(f"/api/frames/{f}/rewards", headers=headers,
                          json={"name": "Movie night", "point_value": 10,
                                "category_ids": [str(cid)]})
    assert r.status_code == 201, r.text
    assert r.json()["data"]["attributes"]["name"] == "Movie night"

    missing = await client.post(f"/api/frames/{f}/rewards", headers=headers,
                                json={"name": "Orphan"})
    assert missing.status_code == 422
    assert "Category ids is required." in missing.json()["detail"]["errors"]


async def test_the_phone_may_author_rewards_even_when_the_panel_may_not(
        client, phone, household):
    """
    `device_can_edit_rewards` asks whether the **panel** may author rewards, and
    it is off by default precisely because upstream keeps authoring in the phone
    app (#114). Gating the phone on it would apply the restriction in the one
    place it was never meant to.
    """
    headers, f = phone
    cid = await _profile(household)
    assert settings.device_can_edit_rewards is False

    r = await client.post(f"/api/frames/{f}/rewards", headers=headers,
                          json={"name": "Ice cream", "point_value": 5,
                                "category_ids": [str(cid)]})
    assert r.status_code == 201, r.text


async def test_a_reward_can_be_edited_and_deleted(client, phone, household):
    headers, f = phone
    cid = await _profile(household)
    created = await client.post(f"/api/frames/{f}/rewards", headers=headers,
                                json={"name": "Sticker", "point_value": 1,
                                      "category_ids": [str(cid)]})
    rid = created.json()["data"]["id"]

    edited = await client.patch(f"/api/frames/{f}/rewards/{rid}", headers=headers,
                                json={"point_value": 3})
    assert edited.json()["data"]["attributes"]["point_value"] == 3

    assert (await client.delete(f"/api/frames/{f}/rewards/{rid}",
                                headers=headers)).status_code == 200
    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(Reward))).scalars().all() == []


# ---------------------------------------------------------------------------
# meals
# ---------------------------------------------------------------------------

async def test_a_sitting_is_created_and_deleted_by_instance(client, phone,
                                                            household):
    """
    `POST` answers with the refreshed **window** as a list, not the created
    object — a `/hq` decision that cost three rounds of debugging, and one the
    phone's API turns out to share. Deletion is by instance; there is no
    `DELETE …/sittings/{id}`.
    """
    headers, f = phone
    # The `household` fixture makes a bare household; seeding is what gives it
    # the meal categories a sitting must belong to.
    async with dbmod.sessionmaker()() as s:
        await seed_household(s, household.id)

    cats = await client.get(f"/api/frames/{f}/meals/categories", headers=headers)
    meal_category = cats.json()["data"][0]["id"]

    created = await client.post(f"/api/frames/{f}/meals/sittings", headers=headers,
                                json={"summary": "Pizza", "date": "2026-08-26",
                                      "meal_category_id": meal_category})
    assert created.status_code == 200, created.text
    assert isinstance(created.json()["data"], list)

    listed = await client.get(f"/api/frames/{f}/meals/sittings"
                              f"?date_min=2026-08-01&date_max=2026-09-30",
                              headers=headers)
    sitting = next(s for s in listed.json()["data"]
                   if s["attributes"]["summary"] == "Pizza")

    gone = await client.delete(
        f"/api/frames/{f}/meals/sittings/{sitting['id']}/instances/2026-08-26",
        headers=headers)
    assert gone.status_code == 200, gone.text


# ---------------------------------------------------------------------------
# the reads the capture missed
# ---------------------------------------------------------------------------

async def test_household_config_matches_the_frames(client, phone, bound):
    headers, f = phone
    name, _t, device_headers = bound
    phone_view = await client.get(f"/api/frames/{f}/household_config",
                                  headers=headers)
    frame_view = await client.get(f"/hq/frames/{name}/household_config",
                                  headers=device_headers)
    assert phone_view.status_code == 200
    assert phone_view.json() == frame_view.json()


async def test_plus_permissions_is_an_alias_for_user(client, phone):
    """
    The name suggests a permissions document. It is not one — the real service
    answers with the same `user` resource, which is exactly why a plausible
    `{"permissions": [...]}` would have been wrong.
    """
    headers, _f = phone
    perms = await client.get("/api/plus_permissions", headers=headers)
    user = await client.get("/api/user", headers=headers)
    assert perms.status_code == 200
    assert perms.json() == user.json()


@pytest.mark.parametrize("path,expected", [
    ("month_in_review", None),
    ("auto_creation_intents", []),
    ("webcal_accounts", []),
])
async def test_features_we_have_no_domain_for_answer_honestly(client, phone,
                                                              path, expected):
    """
    Empty is the *true* answer here, not a stub: none of these subsystems
    exists in skylight-local, and the real service answers the same way for an
    account with none. Serving it keeps the app's screens off the `/api` guard,
    where a 501 could read as a broken session.
    """
    headers, f = phone
    r = await client.get(f"/api/frames/{f}/{path}", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == expected


async def test_nudges_require_both_ends_of_the_window(client, phone):
    headers, f = phone
    assert (await client.get(f"/api/frames/{f}/nudges",
                             headers=headers)).status_code == 422
    assert (await client.get(f"/api/frames/{f}/nudges?after=2026-08-01",
                             headers=headers)).status_code == 422
    both = await client.get(
        f"/api/frames/{f}/nudges?after=2026-08-01&before=2026-09-30",
        headers=headers)
    assert both.status_code == 200
    assert both.json()["data"] == []


# ---------------------------------------------------------------------------
# isolation
# ---------------------------------------------------------------------------

async def test_writes_are_scoped_to_the_callers_household(client, phone):
    headers, _f = phone
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Other", timezone="UTC")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        theirs = Frame(name="theirs", household_id=other.id, token=new_token())
        s.add(theirs)
        await s.commit()
        await s.refresh(theirs)
        tf = theirs.id

    for call in (
        client.patch(f"/api/frames/{tf}", json={"brightness": 1}),
        client.post(f"/api/frames/{tf}/task_box/items", json={"summary": "x"}),
        client.post(f"/api/frames/{tf}/calendar_events", json={"summary": "x"}),
        client.post(f"/api/frames/{tf}/rewards", json={"name": "x"}),
    ):
        r = await call
        assert r.status_code == 401  # no credentials at all

    for call in (
        client.patch(f"/api/frames/{tf}", headers=headers, json={"brightness": 1}),
        client.post(f"/api/frames/{tf}/task_box/items", headers=headers,
                    json={"summary": "x"}),
        client.get(f"/api/frames/{tf}/household_config", headers=headers),
    ):
        r = await call
        assert r.status_code == 404, r.text


# ---------------------------------------------------------------------------
# apply_to — found by reading the app's own client, not by probing
# ---------------------------------------------------------------------------

async def test_delete_all_occurrences_honours_apply_to(client, phone, household):
    """
    The app posts `{apply_to, apply_to_profiles}` where `/hq` reads `scope`
    (`reference/MOBILE-API-CLIENT.md`). Untranslated, "delete every occurrence"
    deleted exactly one row and reported success — which is the worst shape a
    bug can take.
    """
    headers, f = phone
    cid = await _profile(household)
    created = await client.post(f"/api/frames/{f}/chores/create_multiple",
                                headers=headers,
                                json={"start": today(), "summary": "Daily",
                                      "recurrence_set": "RRULE:FREQ=DAILY;INTERVAL=1",
                                      "category_ids": [str(cid)]})
    chore = created.json()["data"][0]["id"]
    # Materialise a second row in the series by completing tomorrow.
    tomorrow = (dt.datetime.now(HOUSEHOLD_TZ).date() + dt.timedelta(days=1)).isoformat()
    await client.put(f"/api/frames/{f}/chores/{chore}-{tomorrow}/completions",
                     headers=headers,
                     json={"status": "complete", "completed_on": tomorrow})

    from skylight_local.models import Chore
    async with dbmod.sessionmaker()() as s:
        assert len((await s.execute(select(Chore))).scalars().all()) == 2

    r = await client.request("DELETE", f"/api/frames/{f}/chores/{chore}",
                             headers=headers,
                             json={"apply_to": "all", "apply_to_profiles": False})
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(Chore))).scalars().all() == []


async def test_apply_to_maps_onto_scope():
    """The translation table, stated once so it cannot drift silently."""
    from skylight_local.routers.mobile_resources import scope_from

    assert scope_from({}) is None                       # no opinion -> /hq default
    assert scope_from({"apply_to": "this"}) == "one"
    assert scope_from({"apply_to": "single"}) == "one"
    assert scope_from({"apply_to": "all"}) == "series"
    assert scope_from({"apply_to": "series"}) == "series"
    assert scope_from({"apply_to_profiles": True}) == "group"
    # Both axes at once has no word in `scope`; the series wins, and the
    # docstring says so rather than the behaviour being a surprise.
    assert scope_from({"apply_to": "all", "apply_to_profiles": True}) == "series"
