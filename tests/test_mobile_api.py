"""
The phone app's `/api` surface — addressing, account, frames, reads
(#251, #252, #253, #257).

Shapes are asserted against `reference/MOBILE-API.md`, which is a capture of the
real service driven through all nine sections of app 2.18.0. Where a field is
*not* asserted here it is because the capture did not record it.
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import (Category, Frame, Household, TaskBoxItem,
                                   new_token, SourceCalendar)


# ---------------------------------------------------------------------------
# addressing (#251)
# ---------------------------------------------------------------------------

async def test_every_read_needs_a_token(client, bound):
    name, _token, _hdr = bound
    async with dbmod.sessionmaker()() as s:
        frame_id = (await s.execute(select(Frame.id))).scalars().first()
    for path in (f"/api/frames/{frame_id}/chores", "/api/user", "/api/frames"):
        assert (await client.get(path)).status_code == 401, path


async def test_a_frame_token_buys_nothing_here(client, bound, household):
    """
    A device credential must not authenticate a person. `auth.py` and
    `mobileauth.py` are kept apart precisely so this cannot happen by accident.
    """
    _name, _token, device_headers = bound
    r = await client.get("/api/frames", headers=device_headers)
    assert r.status_code == 401


async def test_another_households_frame_is_a_404(client, phone):
    headers, _frame_id = phone
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Somebody Else", timezone="UTC")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        theirs = Frame(name="not-yours", household_id=other.id, token=new_token())
        s.add(theirs)
        await s.commit()
        await s.refresh(theirs)
        theirs_id = theirs.id

    # 404, not 403 — the same rule both existing surfaces follow.
    assert (await client.get(f"/api/frames/{theirs_id}",
                             headers=headers)).status_code == 404
    assert (await client.get(f"/api/frames/{theirs_id}/chores",
                             headers=headers)).status_code == 404


@pytest.mark.parametrize("path", [
    "/api/user", "/api/plus_access", "/api/frames", "/api/frames/calendar",
    "{f}", "{f}/devices", "{f}/chores", "{f}/categories", "{f}/lists",
    "{f}/rewards", "{f}/reward_points", "{f}/calendar_events",
    "{f}/source_calendars", "{f}/messages", "{f}/albums",
    "{f}/meals/categories", "{f}/meals/recipes", "{f}/meals/sittings",
    "{f}/task_box/items", "{f}/event_notification_settings",
    "{f}/task_notification_settings",
])
async def test_reads_answer_304_to_their_own_validator(client, phone, path):
    """
    The app sends validators and the real service answers 304 freely. Asserted
    across the whole read surface rather than on a sample, because the failure
    is invisible — a 200 where a 304 belongs looks perfectly fine.
    """
    headers, frame_id = phone
    url = path.format(f=f"/api/frames/{frame_id}")
    first = await client.get(url, headers=headers)
    assert first.status_code == 200, f"{url}: {first.text}"
    etag = first.headers.get("etag")
    assert etag, f"{url} sent no ETag"

    again = await client.get(url, headers={**headers, "If-None-Match": etag})
    assert again.status_code == 304, url
    assert again.headers["etag"] == etag


async def test_a_weak_validator_also_matches(client, phone):
    """RFC 9110 §13.1.2 — a cache that has revalidated once sends `W/"…"`."""
    headers, frame_id = phone
    first = await client.get(f"/api/frames/{frame_id}/chores", headers=headers)
    weak = "W/" + first.headers["etag"]
    again = await client.get(f"/api/frames/{frame_id}/chores",
                             headers={**headers, "If-None-Match": weak})
    assert again.status_code == 304


# ---------------------------------------------------------------------------
# account (#252)
# ---------------------------------------------------------------------------

async def test_the_user_endpoint_carries_what_the_app_gates_on(client, phone):
    headers, _frame_id = phone
    r = await client.get("/api/user", headers=headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["type"] == "user"
    attrs = data["attributes"]
    # `subscription_status` is the field that matters; "plus" is the unlock.
    assert attrs["subscription_status"] == "plus"
    assert attrs["email"] == "phone@example.com"
    # Every key the capture carried is present, so a client reading the shape
    # finds it whole rather than partly.
    for key in ("trial_days_remaining", "profile", "agreed_to_marketing",
                "phone", "trial_expires_at", "notification_preference",
                "created_at", "plus_billing_provider", "birthday",
                "was_plus_purchaser", "dunning_since", "dunning_since_date",
                "email", "email_mfa_enabled"):
        assert key in attrs, key
    # Billing is not reimplemented and says so, rather than claiming Stripe.
    assert attrs["plus_billing_provider"] is None


async def test_subscription_status_follows_the_same_switch_as_the_frame(client,
                                                                        phone):
    headers, _frame_id = phone
    previous = settings.plus_enabled
    settings.plus_enabled = False
    try:
        r = await client.get("/api/user", headers=headers)
        assert r.json()["data"]["attributes"]["subscription_status"] == "basic"
    finally:
        settings.plus_enabled = previous


async def test_plus_access_is_401_before_sign_in_and_200_after(client, phone):
    """
    401 before authentication is a **normal state**, not an error: the app calls
    this on a cold start before it holds a token. Neither answer may be a 500.
    """
    headers, _frame_id = phone
    anonymous = await client.get("/api/plus_access")
    assert anonymous.status_code == 401

    signed_in = await client.get("/api/plus_access", headers=headers)
    assert signed_in.status_code == 200

    # The shape matters as much as the status. The app reads
    # `data.subscriptions` and calls `.some()` on it, so anything that is not a
    # list there crashes the signed-in layout outright — "Cannot read property
    # 'some' of undefined", white screen, no error surfaced to the user.
    # Captured from upstream 2026-08-20; note this endpoint is *not* JSON:API
    # despite its neighbours being so.
    data = signed_in.json()["data"]
    assert isinstance(data["subscriptions"], list)
    assert isinstance(data["shares"], list)
    assert data["bundle_entitlement"] == {"available": False}
    assert data["self_serve_trial_eligibility"] == {"assistant": False}
    # Plus is on in this fixture, so the app should see exactly one entitlement.
    assert [s["attributes"]["plus_type"] for s in data["subscriptions"]] == ["cal_plus"]
    assert data["subscriptions"][0]["attributes"]["status"] == "active"
    # Nothing here can take a payment, so the app must not offer to manage it.
    assert data["subscriptions"][0]["attributes"]["manageable"] is False


async def test_the_user_is_the_linked_profile_when_one_is_linked(client, phone,
                                                                 household):
    headers, _frame_id = phone
    async with dbmod.sessionmaker()() as s:
        c = Category(household_id=household.id, label="Casey",
                     web_username="phone@example.com")
        s.add(c)
        await s.commit()
        await s.refresh(c)
        linked = c.id

    r = await client.get("/api/user", headers=headers)
    assert r.json()["data"]["attributes"]["profile"] == linked


# ---------------------------------------------------------------------------
# frames and devices (#253)
# ---------------------------------------------------------------------------

async def test_the_frame_collection_carries_devices_in_included(client, phone):
    headers, frame_id = phone
    r = await client.get("/api/frames", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert [f["id"] for f in body["data"]] == [str(frame_id)]
    assert body["data"][0]["type"] == "frame"
    assert [d["type"] for d in body["included"]] == ["device"]

    attrs = body["data"][0]["attributes"]
    for key in ("name", "open_to_public", "message_viewability", "apps",
                "timezone", "destroyed_at", "household_name", "locale",
                "brightness", "slideshow_speed", "slideshow_style", "sleeps_at",
                "wakes_at", "currently_sleeping", "sleep_mode_on",
                "start_sound", "show_caption", "show_heart", "blur_effect",
                "current_album_id", "side_by_side", "notification_email",
                "gift_status", "activated", "share_token", "activated_at",
                "mine", "plus", "trialing", "trial_expires_at",
                "user_created_at", "access", "gift_recipient_name",
                "feature_bundle"):
        assert key in attrs, key
    assert attrs["household_name"] == "Test House"
    assert attrs["mine"] is True


async def test_the_share_token_is_never_the_devices_credential(client, phone):
    """
    `share_token` is an invitation credential upstream. Ours would be the
    panel's Basic password, so it is null — listing frames must not hand the
    device's credential to every phone on the account.
    """
    headers, frame_id = phone
    async with dbmod.sessionmaker()() as s:
        frame = await s.get(Frame, frame_id)
        device_token = frame.token

    body = (await client.get("/api/frames", headers=headers)).json()
    assert body["data"][0]["attributes"]["share_token"] is None
    assert device_token not in (await client.get("/api/frames",
                                                 headers=headers)).text


async def test_the_type_filters_split_on_apps(client, phone):
    headers, frame_id = phone
    calendar = await client.get("/api/frames/calendar", headers=headers)
    assert [f["id"] for f in calendar.json()["data"]] == [str(frame_id)]

    # `[]` is what the capture returned for a calendar-only account.
    photo = await client.get("/api/frames/photo", headers=headers)
    assert photo.json()["data"] == []


async def test_a_literal_filter_is_not_read_as_a_frame_id(client, phone):
    """
    `/api/frames/calendar` must be matched before `/api/frames/{frame_id}`, or
    the word "calendar" reaches the parameterised route and 422s.
    """
    headers, _frame_id = phone
    assert (await client.get("/api/frames/calendar",
                             headers=headers)).status_code == 200


async def test_released_frames_are_off_the_list_but_still_readable(client, phone):
    headers, frame_id = phone
    async with dbmod.sessionmaker()() as s:
        frame = await s.get(Frame, frame_id)
        frame.released = True
        await s.commit()

    listed = await client.get("/api/frames", headers=headers)
    assert listed.json()["data"] == []

    # Still readable by id: `release` does not invalidate the token, so a client
    # still holding this id must not fall off a cliff.
    direct = await client.get(f"/api/frames/{frame_id}", headers=headers)
    assert direct.status_code == 200
    assert direct.json()["data"]["attributes"]["activated"] is False


async def test_devices_carry_the_panels_own_settings(client, phone):
    headers, frame_id = phone
    r = await client.get(f"/api/frames/{frame_id}/devices", headers=headers)
    assert r.status_code == 200
    attrs = r.json()["data"][0]["attributes"]
    for key in ("name", "timezone", "activated", "category_id", "role",
                "brightness", "slideshow_speed", "slideshow_style",
                "start_sound", "show_caption", "show_heart", "blur_effect",
                "current_album_id", "sleeps_at", "wakes_at",
                "currently_sleeping", "sleep_mode_on", "side_by_side",
                "sleep_mode", "sleep_sound", "sleep_sound_volume", "nightlight",
                "nightlight_brightness", "nightlight_color"):
        assert key in attrs, key


async def test_the_meta_keys_the_app_cannot_read_are_not_invented(client, phone):
    """
    The capture carries `meta.bulk_features`, `meta.trial_days_remaining` and
    `meta.ab_test_group`, and **none of those strings exists anywhere in the
    app's Hermes bundle** — searched raw, in both spellings. `bulk_features`'s
    shape was never captured either, only its key name, so reproducing it would
    have meant inventing wire format for a key nothing reads.
    """
    headers, frame_id = phone
    for url in ("/api/frames", f"/api/frames/{frame_id}"):
        meta = (await client.get(url, headers=headers)).json().get("meta", {})
        assert "bulk_features" not in meta
        assert "ab_test_group" not in meta


# ---------------------------------------------------------------------------
# the read remainder (#257)
# ---------------------------------------------------------------------------

async def test_categories_carry_the_avatar_the_app_draws(client, phone,
                                                         household):
    headers, frame_id = phone
    async with dbmod.sessionmaker()() as s:
        s.add(Category(household_id=household.id, label="Casey",
                       color="#cb434c"))
        await s.commit()

    r = await client.get(f"/api/frames/{frame_id}/categories", headers=headers)
    assert r.status_code == 200
    attrs = r.json()["data"][0]["attributes"]
    for key in ("id", "color", "label", "selected_for_chore_chart",
                "linked_to_profile", "profile_picture_urls"):
        assert key in attrs, key


async def test_one_category_can_be_read_on_its_own(client, phone, household):
    headers, frame_id = phone
    async with dbmod.sessionmaker()() as s:
        c = Category(household_id=household.id, label="Casey")
        s.add(c)
        await s.commit()
        await s.refresh(c)
        cid = c.id

    r = await client.get(f"/api/frames/{frame_id}/categories/{cid}",
                         headers=headers)
    assert r.status_code == 200
    assert r.json()["data"]["id"] == str(cid)
    assert (await client.get(f"/api/frames/{frame_id}/categories/999999",
                             headers=headers)).status_code == 404


async def test_notification_settings_are_their_own_resource(client, phone):
    """
    `/hq` answers these paths with the whole frame, because the device treats
    every frame sub-resource as a full device refresh. That contract must not
    leak onto the phone's notification screen.
    """
    headers, frame_id = phone
    r = await client.get(f"/api/frames/{frame_id}/event_notification_settings",
                         headers=headers)
    attrs = r.json()["data"]["attributes"]
    assert set(attrs) == {"early", "on_time", "early_minutes_before", "sound_on"}
    assert "brightness" not in attrs


async def test_messages_use_the_phones_shape_not_the_frames(client, phone,
                                                            household):
    from skylight_local.models import Message

    headers, frame_id = phone
    async with dbmod.sessionmaker()() as s:
        s.add(Message(household_id=household.id, asset_url="/media/a.jpg",
                      asset_type="photo", caption="hi"))
        await s.commit()

    r = await client.get(f"/api/frames/{frame_id}/messages", headers=headers)
    assert r.status_code == 200
    body = r.json()
    item = body["data"][0]
    assert item["type"] == "message"                 # not `message_state`
    attrs = item["attributes"]
    for key in ("id", "status", "asset_type", "created_at", "updated_at",
                "destroyed_at", "sender_id", "thumbnail_url", "asset_url"):
        assert key in attrs, key
    assert "album_ids" not in attrs                  # that is the frame's shape
    assert attrs["thumbnail_url"].endswith("?size=grid")
    # Fetchable from the origin this request arrived on, not from `asset_base`
    # — the phone may not resolve the frame's DNS override.
    assert attrs["asset_url"].startswith("http://test/")
    for key in ("has_next", "next_sync_token", "next_page_token",
                "current_page_token", "plus_gated_content"):
        assert key in body["meta"], key

    # `plus_gated_content` is an object on both the document and each item, and
    # the app reads it off both. It is plural at the document level and singular
    # per item — upstream's own inconsistency, reproduced because the app
    # depends on it. A boolean here, or a missing per-item `meta`, blanks the
    # Photos screen with "Cannot read property 'plus_gated_content' of
    # undefined" and nothing is shown to the user.
    assert body["meta"]["plus_gated_content"] == {"messages": False, "captions": False}
    assert item["meta"]["plus_gated_content"] == {"caption": False, "message": False}


async def test_the_task_box_reads_from_its_own_table(client, phone, household):
    headers, frame_id = phone
    empty = await client.get(f"/api/frames/{frame_id}/task_box/items",
                             headers=headers)
    assert empty.status_code == 200
    assert empty.json()["data"] == []

    async with dbmod.sessionmaker()() as s:
        s.add(TaskBoxItem(household_id=household.id, summary="Laundry"))
        await s.commit()

    r = await client.get(f"/api/frames/{frame_id}/task_box/items",
                         headers=headers)
    attrs = r.json()["data"][0]["attributes"]
    assert set(attrs) == {"id", "summary", "emoji_icon", "routine",
                          "reward_points"}
    assert attrs["summary"] == "Laundry"


async def test_calendar_events_keep_their_coordinates(client, phone, household):
    from skylight_local.models import CalendarEvent

    headers, frame_id = phone
    starts = dt.datetime(2026, 8, 24, 4, tzinfo=dt.timezone.utc)
    async with dbmod.sessionmaker()() as s:
        s.add(CalendarEvent(household_id=household.id, uid="u-1",
                            summary="Weekly Event 1", starts_at=starts,
                            ends_at=starts + dt.timedelta(hours=1),
                            timezone="America/New_York"))
        await s.commit()

    r = await client.get(f"/api/frames/{frame_id}/calendar_events",
                         params={"after": "2026-08-01T00:00:00Z",
                                 "before": "2026-09-01T00:00:00Z"},
                         headers=headers)
    assert r.status_code == 200
    attrs = r.json()["data"][0]["attributes"]
    for key in ("uid", "summary", "invited_emails", "status", "all_day",
                "timezone", "starts_at", "ends_at", "recurring",
                "recurring_config", "rrule", "master_event_id", "description",
                "location", "lat", "lng", "source", "kind"):
        assert key in attrs, key


async def test_source_calendars_carry_a_source_id(client, phone, household):
    """
    The app reads `source_id` and calls `.toLowerCase().includes("yahoo")` on it
    with no null check, so a source calendar without one crashes the signed-in
    calendar home: "Cannot read property 'toLowerCase' of undefined", a white
    screen with nothing shown.

    Never seen against upstream because the captured account had no source
    calendars, so the branch was never reached. Found 2026-08-20 by running the
    real app against a household that does have one.
    """
    headers, frame_id = phone
    async with dbmod.sessionmaker()() as s:
        s.add(SourceCalendar(household_id=household.id, provider="google",
                             email="someone@example.com"))
        await s.commit()

    r = await client.get(f"/api/frames/{frame_id}/source_calendars", headers=headers)
    assert r.status_code == 200
    rows = r.json()["data"]
    assert rows, "fixture should have produced a source calendar"
    for row in rows:
        assert isinstance(row["attributes"]["source_id"], str)
async def test_the_colour_picker_is_served(client, phone):
    """
    `GET /api/colors` is **not** a JSON:API document, unlike its neighbours:
    `data` is a flat list of `{name, hex}`. Captured from upstream 2026-08-21.

    A 501 here left the picker on "Add a Profile" empty and logged
    `[QueryCollection] Error observing query colors` on every visit.
    """
    headers, _frame_id = phone
    r = await client.get("/api/colors", headers=headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert len(data) == 20
    assert data[0] == {"name": "Deep River", "hex": "#00526D"}
    assert all(set(c) == {"name", "hex"} for c in data)
    assert all(c["hex"].startswith("#") for c in data)


async def test_the_avatar_picker_is_served(client, phone):
    """
    `GET /api/avatars` in the phone's shape, from the same catalogue and the
    same premium gating as the web API.

    The ids are upstream's own, which is what lets a document of ours stay
    comparable with a capture.
    """
    headers, _frame_id = phone
    r = await client.get("/api/avatars", headers=headers)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data, "the default set is always available"
    for row in data:
        assert row["type"] == "avatar"
        attrs = row["attributes"]
        assert set(attrs) == {"name", "image_url", "kind",
                              "display_position", "reward_animations"}
        assert isinstance(attrs["reward_animations"], list)
        assert attrs["image_url"].startswith("http")
    # The premium set is an add-on the frame toggles; it is withheld until then,
    # rather than offered and refused.
    assert all(row["attributes"]["kind"] == "default" for row in data)
