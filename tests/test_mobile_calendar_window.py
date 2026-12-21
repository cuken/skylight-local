"""
The phone's calendar window, and the photo delete that left its file behind.

Both bugs were found the same way on 2026-08-21: the app was reporting missing
data, the server was answering 200, and nothing on either side said which of
them was wrong.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from skylight_local import db as dbmod
from skylight_local.config import settings
from skylight_local.models import (Album, CalendarEvent, MealCategory,
                                   Message, Sitting)
from skylight_local.routers.mobile_resources import _window_from_dates

NY = ZoneInfo("America/New_York")


# ---------------------------------------------------------------------------
# the window translation
# ---------------------------------------------------------------------------

def test_a_plain_date_is_read_in_the_phones_timezone():
    """
    `date_min=2026-08-16` with `timezone=America/New_York` is midnight *there*,
    not midnight UTC. Off by the offset is enough to move a midnight all-day
    event into the previous day.
    """
    after, before = _window_from_dates("2026-08-16", "2026-08-22", "America/New_York")
    # 2026-08-15 00:00 EDT, a day of slack before the range starts.
    assert after == "2026-08-15T04:00:00+00:00"
    assert before == "2026-08-24T04:00:00+00:00"


def test_the_last_day_of_the_range_is_inside_the_window():
    """`date_max` names a day the app is drawing, so its own day must be in."""
    _, before = _window_from_dates("2026-08-16", "2026-08-22", "America/New_York")
    assert dt.datetime.fromisoformat(before) > dt.datetime(
        2026, 8, 23, 3, 59, tzinfo=dt.timezone.utc)


def test_an_instant_is_not_truncated_to_its_date():
    """
    Reading the first ten characters would turn 12:00 into midnight and be
    wrong by half a day without ever failing.
    """
    after, _ = _window_from_dates("2026-08-16T12:00:00Z", None, "America/New_York")
    assert after == "2026-08-16T12:00:00Z"


def test_an_unknown_timezone_falls_back_rather_than_failing():
    after, _ = _window_from_dates("2026-08-16", None, "Not/AZone")
    assert after == "2026-08-15T00:00:00+00:00"


def test_no_dates_means_no_window():
    assert _window_from_dates(None, None, "America/New_York") == (None, None)


# ---------------------------------------------------------------------------
# the endpoint
# ---------------------------------------------------------------------------

async def _event(household, summary: str, starts: dt.datetime,
                 ends: dt.datetime | None) -> int:
    async with dbmod.sessionmaker()() as s:
        ev = CalendarEvent(household_id=household.id, summary=summary,
                           uid=f"{summary}@test", starts_at=starts,
                           ends_at=ends, all_day=ends is None)
        s.add(ev)
        await s.commit()
        await s.refresh(ev)
        return ev.id


async def test_the_phones_date_range_selects_events(client, phone, household):
    """
    The regression this file exists for.

    `date_min`/`date_max` were not parameters, so every request fell through to
    the default now-30d..now+400d window. The current month sits inside that,
    so the calendar looked right while any month outside it rendered empty --
    and nothing logged a thing, because the request was a 200 about the wrong
    dates.
    """
    headers, f = phone
    far = dt.datetime(2028, 3, 15, 14, 0, tzinfo=dt.timezone.utc)
    await _event(household, "Far Future Thing", far,
                 far + dt.timedelta(hours=1))

    r = await client.get(f"/api/frames/{f}/calendar_events",
                         headers=headers,
                         params={"date_min": "2028-03-01",
                                 "date_max": "2028-03-31",
                                 "timezone": "America/New_York"})
    assert r.status_code == 200
    assert "Far Future Thing" in {
        e["attributes"]["summary"] for e in r.json()["data"]}


async def test_an_all_day_event_on_the_first_day_survives(client, phone, household):
    """
    Stored at midnight UTC, with no `ends_at`, on the first day of the range.

    The window starts at midnight in the phone's zone -- 04:00 UTC -- and an
    event with no end is treated as instantaneous, so this one sat four hours
    before the window and disappeared. 58 of the household's 273 occurrences
    have a null `ends_at`.
    """
    headers, f = phone
    await _event(household, "Teacher Assignments Available",
                 dt.datetime(2028, 3, 1, 0, 0, tzinfo=dt.timezone.utc), None)

    r = await client.get(f"/api/frames/{f}/calendar_events",
                         headers=headers,
                         params={"date_min": "2028-03-01",
                                 "date_max": "2028-03-07",
                                 "timezone": "America/New_York"})
    assert "Teacher Assignments Available" in {
        e["attributes"]["summary"] for e in r.json()["data"]}


async def test_after_and_before_still_win(client, phone, household):
    """The frame's spelling is unchanged, and outranks the phone's."""
    headers, f = phone
    far = dt.datetime(2028, 3, 15, 14, 0, tzinfo=dt.timezone.utc)
    await _event(household, "Far Future Thing", far, far + dt.timedelta(hours=1))

    r = await client.get(f"/api/frames/{f}/calendar_events",
                         headers=headers,
                         params={"after": "2029-01-01T00:00:00Z",
                                 "before": "2029-02-01T00:00:00Z",
                                 "date_min": "2028-03-01",
                                 "date_max": "2028-03-31"})
    assert "Far Future Thing" not in {
        e["attributes"]["summary"] for e in r.json()["data"]}


# ---------------------------------------------------------------------------
# the photo delete
# ---------------------------------------------------------------------------

async def test_deleting_from_the_frame_moves_the_file_out_of_the_drop_folder(
        client, bound, household, tmp_path, monkeypatch):
    """
    A marked row with its file still in `media/` is a state nothing can see out
    of: filtered out of every response, skipped by `sync_media` as already
    known, and still listed in the folder. This household lost 23 of its 25
    pictures that way and nothing anywhere recorded it.
    """
    _, _, hdr = bound
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    photo = tmp_path / "IMG_0001.jpeg"
    photo.write_bytes(b"\xff\xd8\xff\xe0not-really-a-jpeg")

    # Ingest it the way a drop-folder scan would.
    r = await client.get("/hq/messages", headers=hdr)
    assert r.status_code == 200
    ids = [m["id"] for m in r.json()["data"]]
    assert ids, "the drop folder scan found nothing to delete"

    r = await client.post(f"/hq/messages/{ids[0]}/mark_as_destroyed",
                          headers=hdr)
    assert r.status_code == 200

    assert not photo.exists(), "the file is still in the drop folder"
    assert (tmp_path / ".trash" / "IMG_0001.jpeg").is_file(), \
        "the file was removed rather than moved aside, so there is no undo"


async def test_a_trashed_photo_is_not_re_ingested(client, bound, household,
                                                  tmp_path, monkeypatch):
    """`.trash/` is a directory, and `sync_media` only iterates files."""
    _, _, hdr = bound
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    (tmp_path / "IMG_0002.jpeg").write_bytes(b"\xff\xd8\xff\xe0x")

    r = await client.get("/hq/messages", headers=hdr)
    mid = r.json()["data"][0]["id"]
    await client.post(f"/hq/messages/{mid}/mark_as_destroyed", headers=hdr)

    again = await client.get("/hq/messages", headers=hdr)
    assert again.json()["data"] == []


async def test_destroying_twice_only_moves_the_file_once(
        client, bound, household, tmp_path, monkeypatch):
    """
    The device re-asserts its own deletions on later polls.

    Moving the file on every one of those turns deletion into something that
    happens repeatedly: put the photo back in the drop folder by hand and the
    next poll takes it away again. `destroyed = True` was already idempotent;
    the filesystem side has to be too.
    """
    _, _, hdr = bound
    monkeypatch.setattr(settings, "media_dir", str(tmp_path))
    (tmp_path / "IMG_0003.jpeg").write_bytes(b"\xff\xd8\xff\xe0x")

    mid = (await client.get("/hq/messages", headers=hdr)).json()["data"][0]["id"]
    await client.post(f"/hq/messages/{mid}/mark_as_destroyed", headers=hdr)
    assert (tmp_path / ".trash" / "IMG_0003.jpeg").is_file()

    # Someone puts it back, the way you would to undo a mistaken delete.
    (tmp_path / ".trash" / "IMG_0003.jpeg").rename(tmp_path / "IMG_0003.jpeg")

    r = await client.post(f"/hq/messages/{mid}/mark_as_destroyed", headers=hdr)
    assert r.status_code == 200
    assert (tmp_path / "IMG_0003.jpeg").is_file(), \
        "a repeat delete took the file away again"


# ---------------------------------------------------------------------------
# all-day events land on their own day
# ---------------------------------------------------------------------------

async def test_an_all_day_event_is_sent_as_local_midnight(client, phone, household):
    """
    The phone is captured receiving local time with an offset; the frame is
    captured receiving `Z`. For an all-day event that is a whole day, not a
    formatting nicety.

    Stored at midnight UTC, an all-day event handed to the phone as an instant
    begins at 8pm the previous evening in New York, so every birthday in this
    household drew on two days -- the one before it, and its own.
    """
    headers, f = phone
    await _event(household, "Grandpa's Birthday",
                 dt.datetime(2028, 5, 18, 0, 0, tzinfo=dt.timezone.utc), None)

    r = await client.get(f"/api/frames/{f}/calendar_events", headers=headers,
                         params={"date_min": "2028-05-01", "date_max": "2028-05-31",
                                 "timezone": "America/New_York"})
    ev = next(e for e in r.json()["data"]
              if e["attributes"]["summary"] == "Grandpa's Birthday")
    assert ev["attributes"]["starts_at"] == "2028-05-18T00:00:00.000-04:00"
    # An all-day event with no end is one day long, not open-ended (RFC 5545
    # defaults DTEND to DTSTART + 1 day for a DATE value). Left null, the phone
    # drew it across three days.
    assert ev["attributes"]["ends_at"] == "2028-05-19T00:00:00.000-04:00"


async def test_a_timed_event_keeps_its_instant(client, phone, household):
    """Same moment, written with the offset rather than as `Z`."""
    headers, f = phone
    await _event(household, "Day Shift",
                 dt.datetime(2028, 5, 18, 11, 0, tzinfo=dt.timezone.utc),
                 dt.datetime(2028, 5, 18, 23, 0, tzinfo=dt.timezone.utc))

    r = await client.get(f"/api/frames/{f}/calendar_events", headers=headers,
                         params={"date_min": "2028-05-01", "date_max": "2028-05-31",
                                 "timezone": "America/New_York"})
    ev = next(e for e in r.json()["data"]
              if e["attributes"]["summary"] == "Day Shift")
    assert ev["attributes"]["starts_at"] == "2028-05-18T07:00:00.000-04:00"
    assert ev["attributes"]["ends_at"] == "2028-05-18T19:00:00.000-04:00"


async def test_the_frame_still_gets_Z(client, bound, household):
    """
    The frame's capture carries `Z`, and that payload is not ours to change on
    the way past. This is the test that keeps the phone's fix from reaching it.
    """
    _, _, hdr = bound
    await _event(household, "Grandpa's Birthday",
                 dt.datetime(2028, 5, 18, 0, 0, tzinfo=dt.timezone.utc), None)

    r = await client.get("/hq/calendar_events"
                         "?after=2028-05-01T00:00:00Z&before=2028-05-31T00:00:00Z",
                         headers=hdr)
    ev = next(e for e in r.json()["data"]
              if e["attributes"]["summary"] == "Grandpa's Birthday")
    assert ev["attributes"]["starts_at"] == "2028-05-18T00:00:00.000Z"
    assert ev["attributes"]["ends_at"] is None


# ---------------------------------------------------------------------------
# the Activity screen
# ---------------------------------------------------------------------------

async def test_activity_answers_empty_rather_than_501(client, phone):
    """
    Opening Activity calls two endpoints that had no route here.

    The app hands both to `handleGeneralApiResponse`, which turns any non-2xx
    into a tagged failure, so a 501 shows the screen an error where the honest
    answer is that this server keeps no activity feed.
    """
    headers, _ = phone
    for path in ("/api/activities", "/api/month_in_reviews"):
        r = await client.get(path, headers=headers)
        assert r.status_code == 200, f"{path} -> {r.status_code}"
        assert r.json()["data"] == []


async def test_activity_needs_a_signed_in_user(client):
    """Empty is not the same as public."""
    for path in ("/api/activities", "/api/month_in_reviews"):
        assert (await client.get(path)).status_code == 401


# ---------------------------------------------------------------------------
# opening a planned meal
# ---------------------------------------------------------------------------

async def test_a_sitting_can_be_opened_on_its_own(client, phone, household):
    """
    Tapping a planned meal to edit it asks for that one sitting's occurrences.

    The list endpoint nests `instances` on every sitting, so a second call for
    the same thing looked like one nothing would make -- and it 501'd. `/hq`
    had the handler all along; only the delegation was missing.
    """
    headers, f = phone
    async with dbmod.sessionmaker()() as s:
        cat = MealCategory(household_id=household.id, label="Dinner", position=0)
        s.add(cat)
        await s.commit()
        await s.refresh(cat)
        sit = Sitting(household_id=household.id, meal_category_id=cat.id,
                      summary="Tacos", date=dt.datetime(2028, 6, 1))
        s.add(sit)
        await s.commit()
        await s.refresh(sit)
        sid = sit.id

    r = await client.get(f"/api/frames/{f}/meals/sittings/{sid}/instances",
                         headers=headers,
                         params={"date_min": "2028-06-01", "date_max": "2028-06-30"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert [d["id"] for d in data] == [str(sid)]
    assert data[0]["attributes"]["instances"] == ["2028-06-01"]


# ---------------------------------------------------------------------------
# opening an album, and a photo
# ---------------------------------------------------------------------------

async def _photo(household, name: str, albums: str) -> int:
    async with dbmod.sessionmaker()() as s:
        m = Message(household_id=household.id,
                    asset_url=f"https://app.ourskylight.com/media/{name}",
                    asset_type="photo", album_ids=albums, destroyed=False,
                    created_at=dt.datetime(2028, 1, 1, tzinfo=dt.timezone.utc))
        s.add(m)
        await s.commit()
        await s.refresh(m)
        return m.id


async def test_an_album_lists_only_its_own_photos(client, phone, household):
    """
    Opening an album asks for its photos. It used to 501.

    The album-id match is on the split list, not a substring: `album_ids` is a
    comma-joined string, so album 1 must not pick up album 11's photos.
    """
    headers, f = phone
    mine = await _photo(household, "mine.jpeg", "1")
    both = await _photo(household, "both.jpeg", "1,2")
    other = await _photo(household, "other.jpeg", "2")
    decoy = await _photo(household, "decoy.jpeg", "11")

    r = await client.get(f"/api/frames/{f}/albums/1/messages", headers=headers)
    assert r.status_code == 200, r.text
    got = {int(d["id"]) for d in r.json()["data"]}
    assert got == {mine, both}, f"album 1 returned {got}"
    assert decoy not in got, "album 1 matched album 11 by substring"
    assert other not in got


async def test_photo_comments_answer_empty(client, phone, household):
    """No comment model here; the detail screen asks anyway."""
    headers, f = phone
    mid = await _photo(household, "solo.jpeg", "1")
    r = await client.get(f"/api/frames/{f}/messages/{mid}/comments", headers=headers)
    assert r.status_code == 200
    assert r.json()["data"] == []


async def test_frames_can_be_filtered_by_app_through_the_path(client, phone):
    """
    The app asks `/api/frames/calendar`, `/api/frames/photo` and
    `/api/frames/tv`. The first two had routes; `tv` fell through to the
    show-one-frame route, failed to parse as an integer, and answered 422 — a
    validation error for a perfectly well-formed request.
    """
    headers, f = phone
    for app in ("calendar", "photo", "tv"):
        r = await client.get(f"/api/frames/{app}", headers=headers)
        assert r.status_code == 200, f"/api/frames/{app} -> {r.status_code}"
        assert isinstance(r.json()["data"], list)
    # And a numeric segment still means one frame.
    r = await client.get(f"/api/frames/{f}", headers=headers)
    assert r.status_code == 200
    assert isinstance(r.json()["data"], dict)


async def test_one_album_can_be_fetched(client, phone, household):
    """
    Opening an album, and the screen that adds photos to it, both ask for the
    album on its own. It used to 501, and the add screen threw `map of null`.
    """
    headers, f = phone
    await _photo(household, "in-album.jpeg", "1")

    r = await client.get(f"/api/frames/{f}/albums/1", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert isinstance(data, dict), "one album is an object, not a list"
    assert data["id"] == "1"
    # The counts come from the collection's own arithmetic rather than a second
    # implementation of it.
    assert data["attributes"]["photos_count"] >= 1


async def test_an_unknown_album_is_404_not_500(client, phone):
    headers, f = phone
    assert (await client.get(f"/api/frames/{f}/albums/99999",
                             headers=headers)).status_code == 404
