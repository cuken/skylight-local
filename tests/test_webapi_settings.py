"""
The household, telemetry and refresh endpoints behind the Settings screen (#68).

The timezone case is the one that matters. `promote_late_chores`, `today_in`
and the countdown expander all derive "today" from the household's zone, so a
wrong value does not look wrong — it silently rolls chores onto the wrong day.
That is what #38 was, and until now the only way to correct it was editing the
database by hand.
"""
from __future__ import annotations

import datetime as dt
import json

from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.models import Frame, Household, StatusReport


# ---------------------------------------------------------------------------
# PATCH /household
# ---------------------------------------------------------------------------

async def test_the_household_can_be_renamed_and_moved(client, web):
    r = await client.patch("/api/v1/household", headers=web, json={
        "name": "  The Smiths  ", "timezone": "Europe/London"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "The Smiths"          # trimmed
    assert body["timezone"] == "Europe/London"

    # And it stuck, rather than only being echoed back.
    assert (await client.get("/api/v1/household",
                             headers=web)).json()["timezone"] == "Europe/London"


async def test_an_unknown_timezone_is_refused(client, web):
    """
    Validated on write, against the zone database. Stored as typed, the failure
    surfaces later inside whichever request next expands a chore — a long way
    from the person who mistyped it.
    """
    before = (await client.get("/api/v1/household", headers=web)).json()["timezone"]

    r = await client.patch("/api/v1/household", headers=web,
                           json={"timezone": "America/New_Yrok"})
    assert r.status_code == 422
    assert r.json()["error"]["field"] == "timezone"

    after = (await client.get("/api/v1/household", headers=web)).json()["timezone"]
    assert after == before


async def test_a_blank_name_is_refused(client, web):
    r = await client.patch("/api/v1/household", headers=web, json={"name": "   "})
    assert r.status_code == 422
    assert r.json()["error"]["field"] == "name"


async def test_the_disney_toggles_round_trip(client, web):
    """`household_config` serves these to the device read-only; this sets them."""
    r = await client.patch("/api/v1/household", headers=web, json={
        "disney_profile_pictures": True, "disney_screensaver": True})
    assert r.status_code == 200, r.text
    assert r.json()["disney_profile_pictures"] is True
    assert r.json()["disney_screensaver"] is True


async def test_patch_answers_with_the_same_shape_as_get(client, web):
    """One builder behind both, so a create/read pair cannot drift (#83, #87)."""
    got = (await client.get("/api/v1/household", headers=web)).json()
    patched = (await client.patch("/api/v1/household", headers=web,
                                  json={"name": "Home"})).json()
    assert set(got) == set(patched)
    assert "counts" in patched and "frames" in patched and "capabilities" in patched


async def test_an_untouched_field_is_left_alone(client, web):
    await client.patch("/api/v1/household", headers=web,
                       json={"timezone": "Europe/London"})
    await client.patch("/api/v1/household", headers=web, json={"name": "Only Name"})
    body = (await client.get("/api/v1/household", headers=web)).json()
    assert body["name"] == "Only Name"
    assert body["timezone"] == "Europe/London"


# ---------------------------------------------------------------------------
# GET /status_reports
# ---------------------------------------------------------------------------

async def _report(household_id: int, frame_id, payload: dict) -> None:
    async with dbmod.sessionmaker()() as s:
        s.add(StatusReport(frame_id=frame_id, serial_number="SN1",
                           payload=json.dumps(payload)))
        await s.commit()


async def _first_frame_id(household_id: int) -> int:
    async with dbmod.sessionmaker()() as s:
        return (await s.execute(
            select(Frame.id).where(Frame.household_id == household_id)
        )).scalars().first()


async def test_telemetry_comes_back_newest_first(client, web, bound, household):
    frame_id = await _first_frame_id(household.id)
    for n in range(3):
        await _report(household.id, frame_id, {"uptime": n, "disk_free": 100 - n})

    r = await client.get("/api/v1/status_reports", headers=web)
    assert r.status_code == 200, r.text
    reports = r.json()["reports"]
    assert [x["payload"]["uptime"] for x in reports] == [2, 1, 0]
    assert reports[0]["payload"]["disk_free"] == 98


async def test_telemetry_paginates(client, web, bound, household):
    frame_id = await _first_frame_id(household.id)
    for n in range(5):
        await _report(household.id, frame_id, {"uptime": n})

    page = (await client.get("/api/v1/status_reports?limit=2", headers=web)).json()
    assert len(page["reports"]) == 2
    assert page["next_cursor"] is not None

    nxt = (await client.get(
        f"/api/v1/status_reports?limit=2&cursor={page['next_cursor']}",
        headers=web)).json()
    assert [x["payload"]["uptime"] for x in nxt["reports"]] == [2, 1]

    last = (await client.get(
        f"/api/v1/status_reports?limit=10&cursor={nxt['next_cursor']}",
        headers=web)).json()
    assert last["next_cursor"] is None


async def test_a_report_that_is_not_json_does_not_break_the_page(client, web,
                                                                 bound, household):
    """The payload is the device's shape, not ours. One bad row is not an outage."""
    frame_id = await _first_frame_id(household.id)
    async with dbmod.sessionmaker()() as s:
        s.add(StatusReport(frame_id=frame_id, payload="not json at all"))
        await s.commit()

    r = await client.get("/api/v1/status_reports", headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["reports"][0]["payload"] == {}


async def test_an_unbound_report_is_not_shown(client, web, bound, household):
    """
    `status_reports` has no `household_id`; the scope is this household's own
    frames. A device that reports by serial before it is bound has a null
    `frame_id`, which belongs to nobody — excluded rather than shown to
    everyone.
    """
    frame_id = await _first_frame_id(household.id)
    await _report(household.id, frame_id, {"uptime": 1})
    async with dbmod.sessionmaker()() as s:
        s.add(StatusReport(frame_id=None, serial_number="UNBOUND",
                           payload=json.dumps({"uptime": 99})))
        await s.commit()

    body = (await client.get("/api/v1/status_reports", headers=web)).json()
    assert [x["payload"]["uptime"] for x in body["reports"]] == [1]


async def test_an_unknown_device_is_a_404(client, web, bound, household):
    r = await client.get("/api/v1/status_reports?frame_id=9999", headers=web)
    assert r.status_code == 404


async def test_no_frames_means_no_reports_rather_than_everything(client, web):
    """
    The empty-`frames` path. Without the guard the `IN ()` would be dropped and
    the query would return every report in the table.
    """
    body = (await client.get("/api/v1/status_reports", headers=web)).json()
    assert body == {"reports": [], "next_cursor": None}


# ---------------------------------------------------------------------------
# the refresh diagnostic
# ---------------------------------------------------------------------------

async def test_refresh_health_reports_the_transport(client, web):
    r = await client.get("/api/v1/admin/refresh", headers=web)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "transport" in body
    # The field this endpoint exists for: a stale `last_success` is the only
    # symptom a dead transport has ever produced (#65).
    assert "last_success" in body


async def test_firing_a_refresh_says_whether_it_went(client, web, monkeypatch):
    from skylight_local import refresh

    sent = []

    async def fake_now(status=refresh.CALENDAR):
        sent.append(status)
        return True

    monkeypatch.setattr(refresh, "refresh_now", fake_now)
    r = await client.post("/api/v1/admin/refresh", headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["delivered"] is True
    assert sent == [refresh.CALENDAR]


async def test_an_unconfigured_transport_reports_not_delivered(client, web,
                                                               monkeypatch):
    from skylight_local import refresh
    monkeypatch.setattr(refresh, "refresh_now", lambda status=None: _false())
    r = await client.post("/api/v1/admin/refresh", headers=web)
    assert r.json()["delivered"] is False


async def _false() -> bool:
    return False


# ---------------------------------------------------------------------------
# device settings
# ---------------------------------------------------------------------------

async def test_the_settable_frame_fields_round_trip(client, web, bound, household):
    """
    `FrameUpdate` is the real gate, not the `_SETTABLE` check in the handler:
    Pydantic drops anything not declared on the model, so a field missing from
    it was silently ignored however it was sent (#68).
    """
    frame_id = await _first_frame_id(household.id)
    r = await client.patch(f"/api/v1/frames/{frame_id}", headers=web, json={
        "nightlight": True, "nightlight_brightness": 40,
        "show_caption": False, "side_by_side": True,
        "sleep_sound_volume": 30, "start_sound": True,
        "slideshow_speed": 25, "schedule_view_days": 7,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["nightlight"] is True
    assert body["nightlight_brightness"] == 40
    assert body["show_caption"] is False
    assert body["side_by_side"] is True
    assert body["sleep_sound_volume"] == 30
    assert body["start_sound"] is True
    assert body["slideshow_speed"] == 25
    assert body["schedule_view_days"] == 7


async def test_the_frame_reads_back_everything_it_accepts(client, web, bound,
                                                          household):
    """A write surface with no matching read is half an API."""
    from skylight_local.webapi.frames import FrameOut, FrameUpdate

    frame_id = await _first_frame_id(household.id)
    body = (await client.get("/api/v1/frames", headers=web)).json()[0]

    settable = set(FrameUpdate.model_fields) - {"name", "timezone", "category_id"}
    missing = settable - set(body)
    assert not missing, f"accepted on PATCH but never returned: {sorted(missing)}"
    assert set(FrameOut.model_fields) <= set(body) | {"apps"}


async def test_an_album_from_another_household_is_refused(client, web, bound,
                                                          household):
    from skylight_local.models import Album, Household as HH

    frame_id = await _first_frame_id(household.id)
    async with dbmod.sessionmaker()() as s:
        other = HH(name="Next door")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        album = Album(household_id=other.id, title="Theirs", position=0)
        s.add(album)
        await s.commit()
        await s.refresh(album)
        foreign = album.id

    r = await client.patch(f"/api/v1/frames/{frame_id}", headers=web,
                           json={"current_album_id": foreign})
    assert r.status_code in (403, 404)


# ---------------------------------------------------------------------------
# device reward permissions (#114)
# ---------------------------------------------------------------------------

async def test_the_reward_flags_default_to_the_deployment_setting(client, web):
    """
    Null in the column means "whatever this deployment is configured for", so
    an install that never touches these behaves exactly as it did when they
    were environment variables only. Nothing to migrate.
    """
    from skylight_local.config import settings

    body = (await client.get("/api/v1/household", headers=web)).json()
    assert body["device_can_edit_rewards"] == settings.device_can_edit_rewards
    assert body["device_can_adjust_points"] == settings.device_can_adjust_points


async def test_granting_the_panel_reward_rights(client, web, bound):
    """
    The panel is refused until the household grants it, and then it is not —
    without a redeploy, which was the whole point (#114).
    """
    _n, _t, hdr = bound
    reward = {"name": "An hour of TV", "point_value": 5}

    assert (await client.post("/hq/rewards", headers=hdr,
                              json=reward)).status_code == 403

    r = await client.patch("/api/v1/household", headers=web,
                           json={"device_can_edit_rewards": True})
    assert r.status_code == 200, r.text
    assert r.json()["device_can_edit_rewards"] is True

    assert (await client.post("/hq/rewards", headers=hdr,
                              json=reward)).status_code == 200


async def test_adjusting_points_is_a_separate_grant(client, web, bound):
    """
    Authoring a reward is low-stakes; minting or destroying stars outright is
    not, so the two flags stay independent — granting one must not grant the
    other.
    """
    _n, _t, hdr = bound
    await client.patch("/api/v1/household", headers=web,
                       json={"device_can_edit_rewards": True})

    r = await client.post("/hq/reward_points/adjust", headers=hdr,
                          json={"category_id": 1, "delta": 50})
    assert r.status_code == 403

    await client.patch("/api/v1/household", headers=web,
                       json={"device_can_adjust_points": True})
    r = await client.post("/hq/reward_points/adjust", headers=hdr,
                          json={"category_id": 1, "delta": 50})
    assert r.status_code != 403


async def test_revoking_takes_effect_immediately(client, web, bound):
    _n, _t, hdr = bound
    await client.patch("/api/v1/household", headers=web,
                       json={"device_can_edit_rewards": True})
    assert (await client.post("/hq/rewards", headers=hdr,
                              json={"name": "X", "point_value": 1})).status_code == 200

    await client.patch("/api/v1/household", headers=web,
                       json={"device_can_edit_rewards": False})
    assert (await client.post("/hq/rewards", headers=hdr,
                              json={"name": "Y", "point_value": 1})).status_code == 403
