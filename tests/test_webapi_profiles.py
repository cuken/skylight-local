"""
Profiles on `/api/v1`, and the delete-reassignment matrix that `/hq` got wrong.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import (CalendarEvent, Chore, EventCategory, Frame,
                                   Reward, RewardPoint, SourceCalendar)


async def make(client, web, label="Casey", color="#C05B4D"):
    r = await client.post("/api/v1/profiles", headers=web,
                          json={"label": label, "color": color})
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

async def test_crud_roundtrip(client, web):
    created = await make(client, web)
    assert created["label"] == "Casey"
    assert created["position"] == 0

    listed = (await client.get("/api/v1/profiles", headers=web)).json()
    assert [p["label"] for p in listed] == ["Casey"]

    r = await client.patch(f"/api/v1/profiles/{created['id']}", headers=web,
                           json={"label": "Casey B", "color": "#123abc"})
    assert r.json()["label"] == "Casey B"
    assert r.json()["color"] == "#123abc"

    r = await client.delete(f"/api/v1/profiles/{created['id']}", headers=web)
    assert r.status_code == 200
    assert (await client.get("/api/v1/profiles", headers=web)).json() == []


async def test_colour_must_be_six_digit_hex(client, web):
    for bad in ("red", "#fff", "#12345", "6E9BE0", "#12345g"):
        r = await client.post("/api/v1/profiles", headers=web,
                              json={"label": "X", "color": bad})
        assert r.status_code == 422, bad
        assert r.json()["error"]["field"] == "color"


async def test_blank_label_is_rejected(client, web):
    r = await client.post("/api/v1/profiles", headers=web, json={"label": "   "})
    assert r.status_code == 422
    assert r.json()["error"]["field"] == "label"


async def test_reorder_puts_unlisted_ids_after(client, web):
    a = await make(client, web, "A")
    b = await make(client, web, "B")
    c = await make(client, web, "C")

    r = await client.post("/api/v1/profiles/reorder", headers=web,
                          json={"ids": [c["id"], a["id"]]})
    assert [p["label"] for p in r.json()] == ["C", "A", "B"]


async def test_unknown_profile_is_404(client, web):
    assert (await client.get("/api/v1/profiles/9999", headers=web)).status_code == 404
    r = await client.patch("/api/v1/profiles/9999", headers=web, json={"label": "x"})
    assert r.status_code == 404


async def test_authentication_is_required(client, web):
    for call in (client.get("/api/v1/profiles"),
                 client.post("/api/v1/profiles", json={"label": "X"})):
        assert (await call).status_code == 401


# ---------------------------------------------------------------------------
# deletion — the bug this issue exists to fix
# ---------------------------------------------------------------------------

async def _attach_everything(profile_id: int, household_id: int = 1) -> None:
    """One dependent row in every table that references `categories.id`."""
    async with dbmod.sessionmaker()() as s:
        event = CalendarEvent(household_id=household_id, uid="u1", summary="E",
                              starts_at=dt.datetime.now(dt.timezone.utc))
        s.add(event)
        await s.flush()
        s.add_all([
            EventCategory(event_id=event.id, category_id=profile_id),
            Chore(household_id=household_id, category_id=profile_id, summary="C"),
            Reward(household_id=household_id, name="R", category_id=profile_id),
            RewardPoint(household_id=household_id, category_id=profile_id,
                        delta=5, reason="earned"),
            SourceCalendar(household_id=household_id, provider="ics",
                           url="https://x.invalid/f.ics", category_id=profile_id),
        ])
        await s.commit()


async def test_delete_refuses_while_anything_still_points_at_it(client, web):
    """
    `/hq` only ever checked events. Chores, rewards and ledger rows carry
    non-nullable `category_id`, so a bare delete made them unreadable.
    """
    doomed = await make(client, web, "Doomed")
    await _attach_everything(doomed["id"])

    r = await client.delete(f"/api/v1/profiles/{doomed['id']}", headers=web)
    assert r.status_code == 409
    body = r.json()["error"]
    assert body["code"] == "profile_in_use"
    for fragment in ("1 events", "1 chores", "1 rewards", "1 ledger entries",
                     "1 calendar sources"):
        assert fragment in body["message"], body["message"]


async def test_delete_with_reassignment_moves_every_referent(client, web):
    doomed = await make(client, web, "Doomed")
    heir = await make(client, web, "Heir")
    await _attach_everything(doomed["id"])

    r = await client.delete(
        f"/api/v1/profiles/{doomed['id']}?reassign_to={heir['id']}", headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["reassigned"]["ledger"] == 1

    async with dbmod.sessionmaker()() as s:
        for model in (EventCategory, Chore, Reward, RewardPoint, SourceCalendar):
            rows = (await s.execute(select(model))).scalars().all()
            assert rows, model.__name__
            assert all(r_.category_id == heir["id"] for r_ in rows), model.__name__


async def test_reassignment_does_not_violate_the_event_unique_constraint(client, web):
    """
    An event assigned to *both* profiles cannot have its link repointed —
    `event_categories` is unique on (event_id, category_id). Drop it instead.
    """
    doomed = await make(client, web, "Doomed")
    heir = await make(client, web, "Heir")

    async with dbmod.sessionmaker()() as s:
        event = CalendarEvent(household_id=1, uid="shared", summary="Shared",
                              starts_at=dt.datetime.now(dt.timezone.utc))
        s.add(event)
        await s.flush()
        s.add_all([EventCategory(event_id=event.id, category_id=doomed["id"]),
                   EventCategory(event_id=event.id, category_id=heir["id"])])
        await s.commit()

    r = await client.delete(
        f"/api/v1/profiles/{doomed['id']}?reassign_to={heir['id']}", headers=web)
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        links = (await s.execute(select(EventCategory))).scalars().all()
    assert [l.category_id for l in links] == [heir["id"]]


async def test_frame_default_profile_follows_the_reassignment(client, web, bound):
    """`Frame.category_id` has no foreign key, so nothing else protects it."""
    doomed = await make(client, web, "Doomed")
    heir = await make(client, web, "Heir")
    async with dbmod.sessionmaker()() as s:
        frame = (await s.execute(select(Frame))).scalars().first()
        frame.category_id = doomed["id"]
        await s.commit()

    r = await client.delete(
        f"/api/v1/profiles/{doomed['id']}?reassign_to={heir['id']}", headers=web)
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        frame = (await s.execute(select(Frame))).scalars().first()
    assert frame.category_id == heir["id"]


async def test_cannot_reassign_a_profile_to_itself(client, web):
    doomed = await make(client, web, "Doomed")
    await _attach_everything(doomed["id"])
    r = await client.delete(
        f"/api/v1/profiles/{doomed['id']}?reassign_to={doomed['id']}", headers=web)
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# avatars
# ---------------------------------------------------------------------------

PNG = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)


async def test_the_browser_gets_a_relative_avatar_url(client, web, tmp_path):
    """
    Relative, because the browser is on whatever host serves the app.

    Storing the absolute `asset_base` URL is what made avatars upload cleanly
    and then never render: `https://app.ourskylight.com/avatars/...` is
    Skylight's real API to everything except the DNS-overridden device.
    """
    settings.avatar_dir = str(tmp_path / "avatars")
    settings.asset_base = "https://app.ourskylight.com"
    profile = await make(client, web)

    r = await client.post(f"/api/v1/profiles/{profile['id']}/avatar", headers=web,
                          files={"file": ("me.png", PNG, "image/png")})
    assert r.status_code == 200, r.text
    url = r.json()["avatar_url"]
    assert url.startswith("/avatars/"), url

    served = await client.get(url)
    assert served.status_code == 200
    assert served.content == PNG

    # …and it survives a round trip through the list endpoint.
    listed = (await client.get("/api/v1/profiles", headers=web)).json()
    assert listed[0]["avatar_url"] == url


async def test_the_device_still_gets_an_absolute_avatar_url(client, web, bound,
                                                            tmp_path):
    """The frame has no host to resolve a relative path against."""
    settings.avatar_dir = str(tmp_path / "avatars")
    settings.asset_base = "https://app.ourskylight.com"
    profile = await make(client, web)
    await client.post(f"/api/v1/profiles/{profile['id']}/avatar", headers=web,
                      files={"file": ("me.png", PNG, "image/png")})

    _n, _t, hdr = bound
    data = (await client.get("/hq/categories", headers=hdr)).json()["data"]
    urls = data[0]["attributes"]["profile_picture_urls"]
    assert set(urls) == {"original", "xl", "large", "medium", "small"}
    assert all(u.startswith("https://app.ourskylight.com/avatars/")
               for u in urls.values()), urls


async def test_legacy_absolute_rows_are_normalised_on_read(client, web, tmp_path):
    """Rows written before avatars went relative must not break the browser."""
    settings.asset_base = "https://app.ourskylight.com"
    profile = await make(client, web)

    async with dbmod.sessionmaker()() as s:
        from skylight_local.models import Category
        row = await s.get(Category, profile["id"])
        row.avatar_url = "https://app.ourskylight.com/avatars/legacy.png"
        await s.commit()

    listed = (await client.get("/api/v1/profiles", headers=web)).json()
    assert listed[0]["avatar_url"] == "/avatars/legacy.png"


async def test_avatar_rejects_a_non_image_whatever_it_is_named(client, web, tmp_path):
    settings.avatar_dir = str(tmp_path / "avatars")
    profile = await make(client, web)
    r = await client.post(f"/api/v1/profiles/{profile['id']}/avatar", headers=web,
                          files={"file": ("evil.png", b"<script>alert(1)</script>",
                                          "image/png")})
    assert r.status_code == 415


async def test_avatar_rejects_an_oversized_file(client, web, tmp_path):
    settings.avatar_dir = str(tmp_path / "avatars")
    settings.max_avatar_bytes = 64
    try:
        profile = await make(client, web)
        r = await client.post(f"/api/v1/profiles/{profile['id']}/avatar",
                              headers=web,
                              files={"file": ("big.png", PNG + b"\x00" * 512,
                                              "image/png")})
    finally:
        settings.max_avatar_bytes = 4 * 1024 * 1024
    assert r.status_code == 413


async def test_a_missing_avatar_is_404(client, web, tmp_path):
    settings.avatar_dir = str(tmp_path / "avatars")
    assert (await client.get("/avatars/nope.png")).status_code == 404


async def test_avatar_path_traversal_is_refused(tmp_path):
    """
    Exercised against the handler directly.

    A traversal cannot arrive over HTTP — Starlette decodes `%2F` to `/` before
    routing, so `..%2F..%2Fetc%2Fpasswd` becomes a multi-segment path that never
    matches `/avatars/{name}`. The `relative_to` guard is still the thing that
    makes the handler safe on its own terms, so test it on its own terms.
    """
    import pytest
    from fastapi import HTTPException

    from skylight_local.routers.avatars import avatar

    root = tmp_path / "avatars"
    root.mkdir()
    (tmp_path / "secret.txt").write_bytes(b"not yours")
    settings.avatar_dir = str(root)

    with pytest.raises(HTTPException) as caught:
        await avatar("../secret.txt")
    assert caught.value.status_code == 404


# ---------------------------------------------------------------------------
# linking a profile to a web account
# ---------------------------------------------------------------------------

async def test_linking_a_profile_to_an_account(client, web):
    profile = await make(client, web, "Casey")

    r = await client.patch(f"/api/v1/profiles/{profile['id']}", headers=web,
                           json={"web_username": "Casey.Riley@Example.com"})
    assert r.status_code == 200, r.text
    # Normalised: a username is not case-sensitive, and the link is matched
    # against whatever the token says.
    assert r.json()["web_username"] == "casey.riley@example.com"


async def test_one_account_cannot_be_two_profiles(client, web):
    """Otherwise "which profile am I" depends on row order."""
    first = await make(client, web, "Casey")
    second = await make(client, web, "Someone else")

    await client.patch(f"/api/v1/profiles/{first['id']}", headers=web,
                       json={"web_username": "casey"})
    r = await client.patch(f"/api/v1/profiles/{second['id']}", headers=web,
                           json={"web_username": "casey"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "username_linked"
    assert "Casey" in r.json()["error"]["message"]


async def test_relinking_the_same_profile_is_not_a_clash(client, web):
    profile = await make(client, web, "Casey")
    for _ in range(2):
        r = await client.patch(f"/api/v1/profiles/{profile['id']}", headers=web,
                               json={"web_username": "casey"})
        assert r.status_code == 200, r.text


async def test_an_empty_username_unlinks(client, web):
    """
    `exclude_none` would drop the field and make unlinking impossible, so the
    update path reads the link from the unfiltered body.
    """
    profile = await make(client, web, "Casey")
    await client.patch(f"/api/v1/profiles/{profile['id']}", headers=web,
                       json={"web_username": "casey"})

    r = await client.patch(f"/api/v1/profiles/{profile['id']}", headers=web,
                           json={"web_username": ""})
    assert r.status_code == 200, r.text
    assert r.json()["web_username"] is None


async def test_me_reports_the_linked_profile(client, web):
    """
    The static provider's subject is `static`, so linking that is how this is
    exercised without a realm.
    """
    profile = await make(client, web, "Casey")

    body = (await client.get("/api/v1/me", headers=web)).json()
    assert body["subject"] == "static"
    assert body["profile"] is None          # unlinked is ordinary, not an error

    await client.patch(f"/api/v1/profiles/{profile['id']}", headers=web,
                       json={"web_username": "static"})
    body = (await client.get("/api/v1/me", headers=web)).json()
    assert body["profile"]["label"] == "Casey"
    assert "manage_household" in body["capabilities"]


async def test_me_requires_authentication(client, web):
    assert (await client.get("/api/v1/me")).status_code == 401


# ---------------------------------------------------------------------------
# unassigning instead of reassigning (#191)
# ---------------------------------------------------------------------------

async def _attach_unassignable(profile_id: int, household_id: int = 1) -> None:
    """Everything except a ledger — the one thing that cannot belong to nobody."""
    async with dbmod.sessionmaker()() as s:
        event = CalendarEvent(household_id=household_id, uid="u2", summary="E",
                              starts_at=dt.datetime.now(dt.timezone.utc))
        s.add(event)
        await s.flush()
        s.add_all([
            EventCategory(event_id=event.id, category_id=profile_id),
            Chore(household_id=household_id, category_id=profile_id, summary="C"),
            Reward(household_id=household_id, name="R", category_id=profile_id),
            SourceCalendar(household_id=household_id, provider="ics",
                           url="https://y.invalid/f.ics", category_id=profile_id),
        ])
        await s.commit()


async def test_a_profile_can_be_deleted_without_giving_its_data_to_anyone(client, web):
    """
    #191. Reassignment is right for "Casey left, give her chores to Riley" and
    wrong for a bucket that was never a person: a Family profile's events are
    the household's, and moving them onto Jordan to be rid of the bucket makes the
    calendar wrong to make the profile list right.
    """
    doomed = await make(client, web, "Family")
    await _attach_unassignable(doomed["id"])

    r = await client.delete(f"/api/v1/profiles/{doomed['id']}?unassign=true",
                            headers=web)
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        # The join carries the assignment, so unassigning deletes the row —
        # the event itself survives.
        assert (await s.execute(select(EventCategory))).scalars().all() == []
        assert (await s.execute(select(CalendarEvent))).scalars().all()
        for model in (Chore, Reward, SourceCalendar):
            rows = (await s.execute(select(model))).scalars().all()
            assert rows, model.__name__
            assert all(r_.category_id is None for r_ in rows), model.__name__


async def test_an_unassigned_chore_is_up_for_grabs(client, web):
    """
    The flag has to follow the column (#180), or the chore goes out owned by
    nobody and up for grabs by nobody, and the frame renders it nowhere.
    """
    doomed = await make(client, web, "Family")
    await _attach_unassignable(doomed["id"])

    r = await client.delete(f"/api/v1/profiles/{doomed['id']}?unassign=true",
                            headers=web)
    assert r.status_code == 200, r.text

    async with dbmod.sessionmaker()() as s:
        chore = (await s.execute(select(Chore))).scalars().one()
    assert chore.category_id is None
    assert chore.up_for_grabs is True


async def test_star_history_still_refuses_to_belong_to_nobody(client, web):
    """
    `RewardPoint.category_id` is the one NOT NULL column here, and that is the
    guarantee the original refusal protected: dropping a ledger quietly
    rewrites somebody's balance. Unassigning must not be a way round it.
    """
    doomed = await make(client, web, "Doomed")
    await _attach_everything(doomed["id"])

    r = await client.delete(f"/api/v1/profiles/{doomed['id']}?unassign=true",
                            headers=web)
    assert r.status_code == 409, r.text
    body = r.json()["error"]
    assert body["code"] == "ledger_needs_an_owner"
    assert "ledger" in body["message"]

    # ...and nothing was destroyed on the way to refusing.
    async with dbmod.sessionmaker()() as s:
        assert (await s.execute(select(RewardPoint))).scalars().all()
        assert (await s.execute(select(EventCategory))).scalars().all()


async def test_the_409_says_both_ways_out(client, web):
    """A refusal that names only half the remedies hides the other half."""
    doomed = await make(client, web, "Doomed")
    await _attach_everything(doomed["id"])

    r = await client.delete(f"/api/v1/profiles/{doomed['id']}", headers=web)
    assert r.status_code == 409
    message = r.json()["error"]["message"]
    assert "reassign_to" in message and "unassign" in message, message


# ---------------------------------------------------------------------------
# the built-in avatar catalogue
# ---------------------------------------------------------------------------

async def _set_disney(on: bool) -> None:
    from skylight_local.models import Household
    async with dbmod.sessionmaker()() as s:
        household = (await s.execute(select(Household))).scalars().first()
        household.disney_profile_pictures = on
        await s.commit()


async def test_the_catalogue_hides_disney_until_the_household_enables_it(
        client, web):
    """
    Withheld rather than shown-and-refused. An option that cannot be picked is
    not a preview of a feature, it is a control that does nothing — and the
    switch lives on the frame, not here.
    """
    await _set_disney(False)
    listed = (await client.get("/api/v1/avatars", headers=web)).json()
    assert {a["kind"] for a in listed} == {"default"}
    assert len(listed) == 10

    await _set_disney(True)
    listed = (await client.get("/api/v1/avatars", headers=web)).json()
    assert len(listed) == 12
    names = {a["name"] for a in listed}
    # A name is matched by the device as the exact string — see
    # BuiltInAvatar.name. The premium placeholders join the stock set here.
    assert {"comet", "sprout", "raccoon"} <= names


async def test_every_avatar_offers_the_five_sizes_the_device_asks_for(client, web):
    await _set_disney(True)
    listed = (await client.get("/api/v1/avatars", headers=web)).json()
    for entry in listed:
        assert set(entry["urls"]) == {"original", "xl", "large", "medium", "small"}
        # Relative, like every other URL the browser is handed.
        assert all(u.startswith("/avatars/") for u in entry["urls"].values())
    comet = next(a for a in listed if a["name"] == "comet")
    assert comet["label"] == "Comet"
    assert comet["urls"]["small"] == "/avatars/disney_comet_48.png"


async def test_choosing_an_avatar_points_the_profile_at_it(client, web):
    await _set_disney(True)
    profile = await make(client, web)

    r = await client.put(f"/api/v1/profiles/{profile['id']}/avatar", headers=web,
                         json={"name": "comet"})
    assert r.status_code == 200, r.text
    assert r.json()["avatar_url"] == "/avatars/disney_comet.png"

    listed = (await client.get("/api/v1/profiles", headers=web)).json()
    assert listed[0]["avatar_url"] == "/avatars/disney_comet.png"


async def test_a_premium_avatar_is_refused_while_the_add_on_is_off(client, web):
    """
    Enforced here and not only in the picker: the picker is a browser, and this
    is what writes to the database.
    """
    await _set_disney(False)
    profile = await make(client, web)

    r = await client.put(f"/api/v1/profiles/{profile['id']}/avatar", headers=web,
                         json={"name": "comet"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "premium_disabled"
    assert "frame" in r.json()["error"]["message"]

    # …while a stock one is fine with the add-on off.
    r = await client.put(f"/api/v1/profiles/{profile['id']}/avatar", headers=web,
                         json={"name": "raccoon"})
    assert r.status_code == 200, r.text


async def test_an_unknown_avatar_is_a_404(client, web):
    profile = await make(client, web)
    r = await client.put(f"/api/v1/profiles/{profile['id']}/avatar", headers=web,
                         json={"name": "nonesuch"})
    assert r.status_code == 404


async def test_a_url_is_not_accepted_as_an_avatar_name(client, web):
    """
    Names only. Accepting a URL would let a profile point at any host on the
    internet, which is the thing serving these locally exists to avoid.
    """
    await _set_disney(True)
    profile = await make(client, web)
    r = await client.put(f"/api/v1/profiles/{profile['id']}/avatar", headers=web,
                         json={"name": "https://evil.example/comet.png"})
    assert r.status_code == 404


async def test_the_device_gets_a_real_file_per_size_for_a_catalogue_avatar(
        client, web, bound):
    """
    Upstream serves five renditions and so do we, because a 336px slot filled
    from a 48px thumbnail is exactly what the sizes exist to prevent. An
    *uploaded* picture is one file, so it keeps pointing every size at itself.
    """
    settings.asset_base = "https://app.ourskylight.com"
    await _set_disney(True)
    profile = await make(client, web)
    await client.put(f"/api/v1/profiles/{profile['id']}/avatar", headers=web,
                     json={"name": "comet"})

    _n, _t, hdr = bound
    data = (await client.get("/hq/categories", headers=hdr)).json()["data"]
    urls = next(c for c in data if c["id"] == str(profile["id"]))[
        "attributes"]["profile_picture_urls"]
    assert urls["original"] == "https://app.ourskylight.com/avatars/disney_comet.png"
    assert urls["xl"] == "https://app.ourskylight.com/avatars/disney_comet_336.png"
    assert urls["small"] == "https://app.ourskylight.com/avatars/disney_comet_48.png"
