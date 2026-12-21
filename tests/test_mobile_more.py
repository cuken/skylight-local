"""
The rest of the phone surface — everything `reference/MOBILE-API-CLIENT.md`
turned up that the capture and the write probe had missed.

The most important test in here is the last one. It reads the client inventory
and asserts the coverage rule holds: **every read the app makes is served, and
every unserved pair is a write.** That is what stops the rule quietly eroding —
a read added later and left to the guard would fail it.
"""
from __future__ import annotations

import re
import pathlib

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.models import Album, Category, ListModel, Message
from skylight_local.seed import seed_household


async def _album(household, title="Holiday") -> int:
    async with dbmod.sessionmaker()() as s:
        row = Album(household_id=household.id, title=title, kind="custom")
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


async def _message(household, url="/media/a.jpg", albums="") -> int:
    async with dbmod.sessionmaker()() as s:
        row = Message(household_id=household.id, asset_url=url,
                      asset_type="photo", album_ids=albums)
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row.id


# ---------------------------------------------------------------------------
# albums
# ---------------------------------------------------------------------------

async def test_an_album_can_be_created_and_deleted(client, phone, household):
    headers, f = phone
    r = await client.post(f"/api/frames/{f}/albums", headers=headers,
                          json={"title": "Summer"})
    assert r.status_code == 200, r.text
    assert "Summer" in [a["attributes"]["title"] for a in r.json()["data"]]

    async with dbmod.sessionmaker()() as s:
        album = (await s.execute(select(Album).where(
            Album.title == "Summer"))).scalars().one()
        album_id = album.id

    gone = await client.delete(f"/api/frames/{f}/albums/{album_id}",
                               headers=headers)
    assert gone.status_code == 200
    assert "Summer" not in [a["attributes"]["title"] for a in gone.json()["data"]]


async def test_deleting_an_album_keeps_the_photos(client, phone, household):
    """
    Membership lives in `Message.album_ids`, so the id has to be lifted out of
    every asset — otherwise the photos point at an album that no longer exists
    and disappear from anything that filters by one.
    """
    headers, f = phone
    album_id = await _album(household)
    message_id = await _message(household, albums=str(album_id))

    await client.delete(f"/api/frames/{f}/albums/{album_id}", headers=headers)

    async with dbmod.sessionmaker()() as s:
        message = await s.get(Message, message_id)
        assert message is not None, "the photo must survive its album"
        assert str(album_id) not in (message.album_ids or "")


async def test_photos_move_in_and_out_of_albums(client, phone, household):
    headers, f = phone
    album_id = await _album(household)
    first = await _message(household, "/media/1.jpg")
    second = await _message(household, "/media/2.jpg")

    r = await client.post(f"/api/frames/{f}/albums/add_to", headers=headers,
                          json={"album_ids": [str(album_id)],
                                "message_ids": [first, second]})
    assert r.status_code == 200, r.text

    ids = await client.get(f"/api/frames/{f}/albums/{album_id}/messages/all_ids",
                           headers=headers)
    assert sorted(ids.json()["meta"]["ids"]) == sorted([str(first), str(second)])

    await client.post(f"/api/frames/{f}/albums/remove_from", headers=headers,
                      json={"album_ids": [str(album_id)], "message_ids": [first]})
    ids = await client.get(f"/api/frames/{f}/albums/{album_id}/messages/all_ids",
                           headers=headers)
    assert ids.json()["meta"]["ids"] == [str(second)]


# ---------------------------------------------------------------------------
# photos
# ---------------------------------------------------------------------------

async def test_a_photo_can_be_captioned_and_liked(client, phone, household):
    headers, f = phone
    message_id = await _message(household)

    captioned = await client.put(f"/api/frames/{f}/messages/{message_id}/caption",
                                 headers=headers, json={"caption": "Beach day"})
    assert captioned.status_code == 200, captioned.text

    liked = await client.post(f"/api/frames/{f}/messages/{message_id}/likes",
                              headers=headers)
    assert liked.status_code == 200
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(Message, message_id)).liked is True

    likes = await client.get(f"/api/frames/{f}/messages/{message_id}/all_likes",
                             headers=headers)
    # We hold a boolean, not a tally, so the count is knowable and the names
    # are not. Empty is truthful; attributing the like to the caller would not be.
    assert likes.json()["data"] == []
    assert likes.json()["meta"] == {"liked": True, "count": 1}

    await client.delete(f"/api/frames/{f}/messages/{message_id}/likes",
                        headers=headers)
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(Message, message_id)).liked is False


async def test_bulk_photo_delete_goes_through_the_guarded_path(client, phone,
                                                               household):
    """
    #112: one confused client wiped 23 of 25 photos through an unguarded
    delete. A bulk endpoint that skipped `mark_as_destroyed` would reopen it.
    """
    headers, f = phone
    first = await _message(household, "/media/1.jpg")
    second = await _message(household, "/media/2.jpg")

    r = await client.request("DELETE", f"/api/frames/{f}/messages/destroy_multiple",
                             headers=headers,
                             json={"message_ids": [first, second]})
    assert r.status_code == 200, r.text
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(Message, first)).destroyed is True
        assert (await s.get(Message, second)).destroyed is True


# ---------------------------------------------------------------------------
# lists, chores, meals — delegation
# ---------------------------------------------------------------------------

async def test_lists_can_be_created_and_deleted(client, phone, household):
    headers, f = phone
    made = await client.post(f"/api/frames/{f}/lists", headers=headers,
                             json={"label": "Camping", "kind": "to_do"})
    assert made.status_code == 200, made.text
    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(ListModel).where(
            ListModel.label == "Camping"))).scalars().one()
        list_id = row.id

    items = await client.get(f"/api/frames/{f}/lists/{list_id}/list_items",
                             headers=headers)
    assert items.status_code == 200
    assert items.json()["data"] == []

    gone = await client.delete(f"/api/frames/{f}/lists/{list_id}", headers=headers)
    assert gone.status_code == 200


async def test_chores_can_be_bulk_deleted_with_the_apps_verb(client, phone,
                                                             household):
    """The app sends DELETE where `/hq` takes POST. Both spellings coexist."""
    headers, f = phone
    async with dbmod.sessionmaker()() as s:
        c = Category(household_id=household.id, label="Casey")
        s.add(c)
        await s.commit()
        await s.refresh(c)
        cid = c.id

    import datetime as dt
    from zoneinfo import ZoneInfo
    today = dt.datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    made = await client.post(f"/api/frames/{f}/chores/create_multiple",
                             headers=headers,
                             json={"start": today, "summary": "zz",
                                   "category_ids": [str(cid)]})
    chore = made.json()["data"][0]["id"]

    r = await client.request("DELETE", f"/api/frames/{f}/chores/destroy_multiple",
                             headers=headers, json={"ids": [chore]})
    assert r.status_code == 200, r.text
    listed = await client.get(f"/api/frames/{f}/chores", headers=headers)
    assert listed.json()["data"] == []


async def test_recipes_round_trip(client, phone, household):
    headers, f = phone
    async with dbmod.sessionmaker()() as s:
        await seed_household(s, household.id)
    cats = await client.get(f"/api/frames/{f}/meals/categories", headers=headers)
    meal_category = cats.json()["data"][0]["id"]

    made = await client.post(f"/api/frames/{f}/meals/recipes", headers=headers,
                             json={"summary": "Soup", "description": "Boil it",
                                   "meal_category_id": meal_category})
    assert made.status_code == 200, made.text
    recipe = made.json()["data"]["id"]

    shown = await client.get(f"/api/frames/{f}/meals/recipes/{recipe}",
                             headers=headers)
    assert shown.json()["data"]["attributes"]["summary"] == "Soup"

    edited = await client.patch(f"/api/frames/{f}/meals/recipes/{recipe}",
                                headers=headers, json={"summary": "Stew"})
    assert edited.json()["data"]["attributes"]["summary"] == "Stew"


# ---------------------------------------------------------------------------
# stars
# ---------------------------------------------------------------------------

async def test_the_phone_can_adjust_stars_with_its_own_vocabulary(client, phone,
                                                                  household):
    """
    The app says `{category_ids, points}`; `/hq` says `{category_id, delta}`.
    And the panel's `device_can_adjust_points` gate does not apply to a client
    that knows who is holding it.
    """
    from skylight_local.config import settings
    from skylight_local.models import RewardPoint

    headers, f = phone
    async with dbmod.sessionmaker()() as s:
        c = Category(household_id=household.id, label="Casey")
        s.add(c)
        await s.commit()
        await s.refresh(c)
        cid = c.id

    assert settings.device_can_adjust_points is False
    r = await client.post(f"/api/frames/{f}/reward_points", headers=headers,
                          json={"category_ids": [str(cid)], "points": 7})
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        assert [row.delta for row in
                (await s.execute(select(RewardPoint))).scalars().all()] == [7]


# ---------------------------------------------------------------------------
# users
# ---------------------------------------------------------------------------

async def test_the_household_users_are_a_real_read(client, phone):
    headers, f = phone
    r = await client.get(f"/api/frames/{f}/users", headers=headers)
    assert r.status_code == 200
    rows = r.json()["data"]
    assert [u["attributes"]["email"] for u in rows] == ["phone@example.com"]
    assert rows[0]["attributes"]["mine"] is True


# ---------------------------------------------------------------------------
# the coverage rule
# ---------------------------------------------------------------------------

def _client_inventory() -> list[tuple[str, str]]:
    doc = pathlib.Path(__file__).resolve().parent.parent / "reference" / "MOBILE-API-CLIENT.md"
    pairs = []
    for line in doc.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s{2}(GET|POST|PUT|PATCH|DELETE)\s+(/\S*)", line)
        if m:
            pairs.append((m.group(1), "/api" + m.group(2)))
    return pairs


def _served(app) -> set[tuple[str, str]]:
    found = set()

    def walk(routes):
        for r in routes:
            if type(r).__name__ == "_IncludedRouter":
                walk(getattr(r.original_router, "routes", []) or [])
                continue
            path, methods = getattr(r, "path", None), getattr(r, "methods", None)
            if path and methods:
                for method in methods:
                    if method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                        found.add((method, re.sub(r"\{[^}]+\}", "{}", path)))
            walk(getattr(r, "routes", []) or [])

    walk(app.routes)
    return found


def test_every_read_the_app_makes_is_served(app):
    """
    The rule, held still.

    A read we do not serve hits the `/api` guard and answers 501, and an app
    that reads a 501 as a dead session is the failure mode this whole surface
    exists to avoid. Writes we have no domain for are a different matter and
    are *supposed* to 501 — see `mobile_more`'s docstring.
    """
    have = _served(app)
    unserved = [
        (verb, path) for verb, path in _client_inventory()
        if (verb, path) not in have
        and not (verb == "PUT" and ("PATCH", path) in have)
        and not (verb == "PATCH" and ("PUT", path) in have)
    ]
    reads = [f"{v} {p}" for v, p in unserved if v == "GET"]
    assert reads == [], f"unserved reads: {reads}"


def test_coverage_does_not_regress(app):
    """
    A floor, not a target. It exists so that deleting a route is a deliberate
    act rather than something that slips through with the tests still green.
    """
    have = _served(app)
    inventory = _client_inventory()
    assert len(inventory) == 134, "the client inventory changed; re-read the bundle"
    covered = sum(
        1 for verb, path in inventory
        if (verb, path) in have
        or (verb == "PUT" and ("PATCH", path) in have)
        or (verb == "PATCH" and ("PUT", path) in have)
    )
    assert covered >= 102, f"coverage fell to {covered}/134"


@pytest.mark.parametrize("method,path", [
    ("POST", "auto_creation_intents"),
    ("POST", "copy_to_frames"),
    ("POST", "transfer_to_new_user"),
    ("PUT", "purchase_metadata"),
])
async def test_writes_we_have_no_domain_for_fail_loudly(client, phone, method,
                                                        path):
    """
    501, not a polite 200. A write that accepted a body and did nothing would
    show the household success and let them discover later that the edit never
    happened — which is worse than the feature plainly not being here.
    """
    headers, f = phone
    r = await client.request(method, f"/api/frames/{f}/{path}", headers=headers,
                             json={})
    assert r.status_code == 501


# ---------------------------------------------------------------------------
# writes we could implement after reading the client
# ---------------------------------------------------------------------------

async def test_a_webcal_subscription_becomes_a_source_calendar(client, phone):
    """
    A `webcal_account` upstream is a `source_calendar` with `provider: webcal`
    here — same thing, one field renamed.
    """
    from skylight_local.models import SourceCalendar

    headers, f = phone
    r = await client.post(f"/api/frames/{f}/webcal_accounts", headers=headers,
                          json={"sync_url": "https://example.com/cal.ics"})
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(SourceCalendar))).scalars().one()
        assert row.provider == "webcal"
        assert row.url == "https://example.com/cal.ics"

    assert (await client.post(f"/api/frames/{f}/webcal_accounts", headers=headers,
                              json={})).status_code == 422


async def test_the_phone_can_mint_a_pairing_code(client, phone, household):
    """The same `ActivationCode` row `frames/bind` consumes and the CLI mints."""
    from skylight_local.models import ActivationCode

    headers, f = phone
    r = await client.post(f"/api/frames/{f}/activation_code", headers=headers)
    assert r.status_code == 200, r.text
    code = r.json()["data"]["attributes"]["code"]

    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(ActivationCode).where(
            ActivationCode.code == code))).scalars().one()
        assert row.household_id == household.id
        assert row.consumed_at is None

    # And it really pairs a frame, which is the whole point.
    bound = await client.post("/hq/frames/bind",
                              data={"code": code, "role": "calendar_or_photo_frame"})
    assert bound.status_code == 200, bound.text


async def test_the_phone_can_approve_a_device_grant(client, phone, household):
    """
    The human half of RFC 8628. #177 made approval mandatory because anything
    able to reach the server could otherwise mint itself a household-bound
    frame; the phone is a second place to say yes, not a way around it.
    """
    from skylight_local.models import DeviceAuthorization

    headers, f = phone
    started = await client.post("/oauth/authorize_device",
                                data={"client_id": "skylight", "scope": "everything"})
    device_code = started.json()["device_code"]
    user_code = started.json()["user_code"]

    pending = await client.post("/oauth/token", data={"device_code": device_code})
    assert pending.json()["error"] == "authorization_pending"

    ok = await client.post(f"/api/frames/{f}/devices/{f}/authorize",
                           headers=headers, json={"user_code": user_code})
    assert ok.status_code == 200, ok.text

    granted = await client.post("/oauth/token", data={"device_code": device_code})
    assert granted.status_code == 200
    assert granted.json()["access_token"]

    # Idempotent, because the app retries.
    again = await client.post(f"/api/frames/{f}/devices/{f}/authorize",
                              headers=headers, json={"user_code": user_code})
    assert again.status_code == 200

    unknown = await client.post(f"/api/frames/{f}/devices/{f}/authorize",
                                headers=headers, json={"user_code": "ZZZZ-ZZZZ"})
    assert unknown.status_code == 404


async def test_the_owner_profile_is_the_account_not_a_family_member(client, phone):
    """
    `categories` are the people on the chart; this is the person holding the
    phone, so it lands on `User`.
    """
    from skylight_local.models import User

    headers, f = phone
    r = await client.put(f"/api/frames/{f}/profile", headers=headers,
                         json={"name": "Jordan", "birthday": "1980-06-15"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["profile"] == {"name": "Jordan",
                                                         "birthday": "1980-06-15"}
    async with dbmod.sessionmaker()() as s:
        user = (await s.execute(select(User))).scalars().one()
        assert (user.name, user.birthday) == ("Jordan", "1980-06-15")


async def test_hiding_a_frame_delists_it_without_unbinding_it(client, phone):
    """
    On its own column, not on `released` — that flag means the opposite of what
    it looks like, and hiding through it would unbind a live device.
    """
    from skylight_local.models import Frame

    headers, f = phone
    assert (await client.post(f"/api/frames/{f}/hide",
                              headers=headers)).status_code == 200

    listed = await client.get("/api/frames", headers=headers)
    assert listed.json()["data"] == []

    # Still readable by id, and still bound.
    direct = await client.get(f"/api/frames/{f}", headers=headers)
    assert direct.status_code == 200
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(Frame, f)).released is False


async def test_a_calendar_can_be_coloured_as_a_profile(client, phone, household):
    """
    Upstream models this many-to-many; `SourceCalendar.category_id` holds one,
    so the first entry wins. A real narrowing, said out loud in `_first_category`.
    """
    from skylight_local.models import SourceCalendar

    headers, f = phone
    async with dbmod.sessionmaker()() as s:
        who = Category(household_id=household.id, label="Casey")
        cal = SourceCalendar(household_id=household.id, provider="webcal",
                             url="https://example.com/c.ics")
        s.add_all([who, cal])
        await s.commit()
        await s.refresh(who)
        await s.refresh(cal)
        who_id, cal_id = who.id, cal.id

    r = await client.put(
        f"/api/frames/{f}/source_calendars/{cal_id}/source_calendar_categorizations",
        headers=headers, json={"categorizations": [{"category_id": who_id}]})
    assert r.status_code == 200, r.text
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(SourceCalendar, cal_id)).category_id == who_id

    # And from the profile's side, which clears calendars it no longer names.
    cleared = await client.put(
        f"/api/frames/{f}/categories/{who_id}/source_calendar_categorizations",
        headers=headers, json={"categorizations": []})
    assert cleared.status_code == 200
    async with dbmod.sessionmaker()() as s:
        assert (await s.get(SourceCalendar, cal_id)).category_id is None
