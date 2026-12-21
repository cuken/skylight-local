"""
Telling the device its calendar cache is stale.

The device never refetches a month it has already loaded
(`CalendarLoadedMonthsDB`), so no HTTP response can fix staleness. The lever is
a `calendar_refresh` push, which the client handles by calling
`setCalDbPopulated(false)` when `action`/`data` are absent.
"""

import asyncio
import time

import pytest

from skylight_local import refresh
from skylight_local.config import settings


@pytest.fixture
def fired(tmp_path, monkeypatch):
    """Record each delivery instead of talking to a device."""
    marker = tmp_path / "fired"
    monkeypatch.setattr(settings, "refresh_command",
                        f"printf x >> {marker}")
    monkeypatch.setattr(settings, "refresh_debounce_seconds", 0.05)
    # Both halves of the debounce state. `_queued` was added when pushes gained
    # per-domain statuses; leaving it un-reset let one test's pending status
    # leak into the next one's delivery count.
    monkeypatch.setattr(refresh, "_pending", None)
    monkeypatch.setattr(refresh, "_queued", set())
    return lambda: marker.read_text().count("x") if marker.exists() else 0

# ---------------------------------------------------------------------------
# Waiting for a delivery
#
# These used to be `await asyncio.sleep(0.3)` followed by an assertion, and
# that is what made this file flaky: a delivery **spawns a subprocess**, and
# 300ms is not a lot on a loaded 4-vCPU CI box. It passed alone and failed
# inside a full run, which is the signature. Worse, when it failed on `main`
# the deploy job was skipped — so a timing accident in a test quietly stopped
# production moving, twice (2026-08-12).
#
# The fix is to wait for the *condition* rather than the clock. None of these
# tests ever meant "within 300ms"; they meant "it happened" or "it never
# happened", and those want different tools.
# ---------------------------------------------------------------------------

#: Generous on purpose. A slow delivery is not a failing one, and this only
#: costs wall-clock when something is genuinely broken.
DELIVERY_TIMEOUT = 10.0


async def delivered(fired, expected: int, *, settle: float = 0.0) -> None:
    """
    Wait until exactly `expected` deliveries have landed.

    Polls, so it returns as soon as the delivery arrives. `settle` keeps
    watching afterwards to prove no *extra* delivery follows — needed wherever
    the point is coalescing, and it must exceed the debounce window in play.
    """
    deadline = time.monotonic() + DELIVERY_TIMEOUT
    while fired() < expected and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    if settle:
        await asyncio.sleep(settle)
    assert fired() == expected, (
        f"expected {expected} deliveries, saw {fired()}")


async def no_delivery(fired, *, window: float = 0.3) -> None:
    """
    Prove nothing was delivered.

    Here the wait genuinely *is* the assertion — there is no condition to poll
    for — so this stays a real sleep. It is not the flaky direction: a late
    delivery would make this pass wrongly, never fail spuriously.
    """
    await asyncio.sleep(window)
    assert fired() == 0, f"expected no delivery, saw {fired()}"



async def test_unconfigured_is_inert(monkeypatch):
    """Nothing configured must mean nothing happens -- not an error."""
    monkeypatch.setattr(settings, "refresh_command", "")
    assert refresh.configured() is False
    await refresh.calendar_changed()
    assert await refresh.refresh_now() is False


async def _profile(client, hdr, label="Alex"):
    """Events need a profile (#31)."""
    r = await client.post("/hq/categories", headers=hdr, json={"label": label})
    assert r.status_code == 200, r.text
    return int(r.json()["data"]["id"])


async def test_a_calendar_write_delivers_a_refresh(client, bound, fired):
    name, _t, hdr = bound
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "category_ids": [await _profile(client, hdr)],
        "summary": "Dentist", "starts_at": "2026-08-12T20:00:00",
        "ends_at": "2026-08-12T21:00:00", "timezone": "America/New_York"})
    assert r.status_code == 200, r.text
    await delivered(fired, 1)


async def test_a_burst_of_writes_collapses_to_one_delivery(
        client, bound, fired, monkeypatch):
    """
    A bulk import writing many events should wake the device once.

    The debounce is widened for this test rather than left at the fixture's
    50ms: five writes that each commit to SQLite routinely take longer than
    that, so the window closed mid-burst and a second delivery went out. The
    test was flaky (#39) because it was asserting coalescing over a window
    shorter than the work it was coalescing.
    """
    monkeypatch.setattr(settings, "refresh_debounce_seconds", 0.5)

    name, _t, hdr = bound
    cid = await _profile(client, hdr)
    for i in range(5):
        await client.post("/hq/calendar_events", headers=hdr, json={
            "category_ids": [cid],
            "summary": f"Event {i}", "starts_at": "2026-08-12T20:00:00",
            "ends_at": "2026-08-12T21:00:00", "timezone": "America/New_York"})
    # Wait for the delivery, then keep watching well past the 0.5s window: a
    # second one arriving late is the failure this test exists to catch.
    await delivered(fired, 1, settle=1.0)


async def test_a_failed_write_does_not_refresh(client, bound, fired):
    name, _t, hdr = bound
    r = await client.post("/hq/calendar_events", headers=hdr, json={})
    assert r.status_code >= 400
    await no_delivery(fired)


async def test_reads_do_not_refresh(client, bound, fired):
    name, _t, hdr = bound
    await client.get("/hq/calendar_events?after=2026-08-01&before=2026-08-31",
                     headers=hdr)
    await no_delivery(fired)


async def test_non_calendar_writes_do_not_refresh(client, bound, fired):
    """A shopping-list edit has no bearing on the calendar month cache."""
    name, _t, hdr = bound
    r = await client.post(f"/hq/frames/{name}/lists", headers=hdr,
                          data={"label": "Shopping", "kind": "shopping",
                                "color": "#6E9BE0"})
    assert r.status_code == 200, r.text
    lid = r.json()["data"]["id"]
    await client.post(f"/hq/frames/{name}/lists/{lid}/list_items", headers=hdr,
                      data={"label": "Milk"})
    await no_delivery(fired)


async def test_a_broken_command_does_not_break_the_write(client, bound, monkeypatch):
    """
    An unplugged device, a missing adb, a typo in the command -- none of that
    may fail the write that triggered it.
    """
    monkeypatch.setattr(settings, "refresh_command",
                        "definitely-not-a-real-binary-xyz")
    monkeypatch.setattr(settings, "refresh_debounce_seconds", 0.05)
    monkeypatch.setattr(refresh, "_pending", None)
    name, _t, hdr = bound
    r = await client.post("/hq/calendar_events", headers=hdr, json={
        "category_ids": [await _profile(client, hdr)],
        "summary": "Still fine", "starts_at": "2026-08-12T20:00:00",
        "ends_at": "2026-08-12T21:00:00", "timezone": "America/New_York"})
    assert r.status_code == 200, "the write must succeed regardless"
    # No assertion to make — the command is meant to fail. This only lets the
    # background task finish before the fixture tears its settings out from
    # under it.
    await asyncio.sleep(0.3)


async def test_a_hanging_command_is_killed(monkeypatch):
    monkeypatch.setattr(settings, "refresh_command", "sleep 30")
    monkeypatch.setattr(settings, "refresh_timeout", 0.2)
    await asyncio.wait_for(refresh.refresh_now(), timeout=5)


# ---------------------------------------------------------------------------
# One status per domain
# ---------------------------------------------------------------------------
#
# `calendar_refresh` invalidates the calendar and nothing else. Sending it
# after a chore write did nothing, and because the device does not poll chores
# on a timer either, a task edited in the web app stayed invisible on the panel
# until it changed day or restarted. These assert the status, not merely that
# *something* fired -- the old tests passed throughout that bug.

import pytest

from skylight_local import refresh as refresh_mod


@pytest.fixture
def statuses(monkeypatch):
    """
    Record the statuses handed to `refresh.changed`.

    Bare statuses are recorded as plain strings so the existing assertions read
    unchanged; one carrying an incremental `data` payload is recorded as a
    `(status, data)` tuple, because for those the payload *is* the message —
    a `list_item_created` without one is silently a no-op on the device.
    """
    seen: list = []

    async def record(*values: str, data: str | None = None) -> None:
        seen.extend((v, data) if data is not None else v for v in values)

    monkeypatch.setattr(refresh_mod, "changed", record)
    return seen


async def test_each_domain_pushes_its_own_status(client, web, statuses):
    pid = (await client.post("/api/v1/profiles", headers=web,
                             json={"label": "P"})).json()["id"]
    statuses.clear()

    cases = [
        ("/api/v1/chores", {"summary": "C", "category_id": pid}, refresh_mod.CHORES),
        ("/api/v1/recipes", {"summary": "R"}, refresh_mod.MEALS),
        ("/api/v1/albums", {"title": "A"}, refresh_mod.ALBUMS),
        ("/api/v1/calendar_events",
         {"summary": "E", "starts_at": "2026-08-10T14:00:00Z"}, refresh_mod.CALENDAR),
    ]
    for path, body, expected in cases:
        statuses.clear()
        r = await client.post(path, headers=web, json=body)
        assert r.status_code == 201, (path, r.text)
        assert statuses == [expected], f"{path} pushed {statuses}, wanted {expected}"


async def test_profile_writes_push_every_surface_a_profile_appears_on(
        client, web, statuses):
    """
    #196. A profile is not just a name in a list: events and chores are drawn
    in its colour and filed under it, so a profile write changes three surfaces.

    This asserted `[CATEGORIES]` alone, which is what let #196 through.
    """
    statuses.clear()
    r = await client.post("/api/v1/profiles", headers=web, json={"label": "New"})
    assert r.status_code == 201
    assert set(statuses) == {refresh_mod.CATEGORIES, refresh_mod.CALENDAR,
                             refresh_mod.CHORES}


async def test_deleting_a_profile_tells_the_frame_its_calendar_changed(
        client, web, statuses):
    """
    The live failure. `DELETE /api/v1/profiles/{id}` matched "profiles", sent
    `categories_changed`, and stopped -- while the same request had reassigned
    337 calendar events. The frame dropped the profile from its list and went
    on drawing its events in the deleted profile's colour, because nothing ever
    said the calendar had changed. Half an hour of "why is Family still there".
    """
    doomed = (await client.post("/api/v1/profiles", headers=web,
                                json={"label": "Family"})).json()["id"]
    statuses.clear()

    r = await client.delete(f"/api/v1/profiles/{doomed}", headers=web)
    assert r.status_code == 200, r.text
    assert refresh_mod.CALENDAR in statuses, \
        "a deleted profile takes its events with it; the calendar must refetch"
    assert refresh_mod.CHORES in statuses, "and its chores"
    assert refresh_mod.CATEGORIES in statuses


async def test_a_list_write_pushes_the_entity_it_changed(client, web, statuses):
    """
    #67. Lists have no blanket refresh: every status the client understands is
    incremental and fetches or evicts one entity, so a bare `list_updated` does
    nothing — confirmed by broadcasting each against a live frame.

    The shapes come from `ListsNotificationHandlerImpl` in the decompiled
    client: it only acts when the outer resource is a `ListItem` *and* the
    nested reference is a `List`, so both halves have to be right.
    """
    import json

    statuses.clear()
    list_id = (await client.post("/api/v1/lists", headers=web,
                                 json={"label": "Shopping"})).json()["id"]
    assert statuses == [(refresh_mod.LIST_CREATED,
                         json.dumps({"id": str(list_id), "type": "List"}))]

    statuses.clear()
    item_id = (await client.post(f"/api/v1/lists/{list_id}/items", headers=web,
                                 json={"label": "Milk"})).json()["id"]
    status, data = statuses[0]
    assert status == refresh_mod.LIST_ITEM_CREATED
    assert json.loads(data) == {
        "id": str(item_id), "type": "ListItem",
        "relationships": {"list": {"data": {"id": str(list_id), "type": "List"}}}}

    statuses.clear()
    await client.patch(f"/api/v1/lists/items/{item_id}", headers=web,
                       json={"status": "completed"})
    assert statuses[0][0] == refresh_mod.LIST_ITEM_UPDATED

    statuses.clear()
    await client.delete(f"/api/v1/lists/items/{item_id}", headers=web)
    assert statuses[0][0] == refresh_mod.LIST_ITEM_DELETED

    statuses.clear()
    await client.delete(f"/api/v1/lists/{list_id}", headers=web)
    assert statuses[0][0] == refresh_mod.LIST_DELETED


async def test_a_reward_write_pushes_the_shape_its_handler_wants(client, web,
                                                                 statuses):
    """
    The other half of #67. Rewards have no blanket refresh either, and each
    status wants a *different* shape — read from `RewardsNotificationHandlerImpl`:

    * `reward_updated` deserialises a whole JSON:API document;
    * `reward_deleted` only the innermost `{id, type}`;
    * `reward_points_updated` a bare **array** of balances, not a resource.

    Getting any of those wrong is silent: the handler returns "unhandled" and
    the panel simply never refetches.
    """
    import json

    pid = (await client.post("/api/v1/profiles", headers=web,
                             json={"label": "P"})).json()["id"]
    statuses.clear()

    rid = (await client.post("/api/v1/rewards", headers=web,
                             json={"name": "Ice cream", "point_value": 5})).json()["id"]
    status, data = statuses[0]
    assert status == refresh_mod.REWARD_UPDATED
    body = json.loads(data)
    assert body["data"]["type"] == "reward"
    assert body["data"]["attributes"]["name"] == "Ice cream"
    # The meta block the device uses to fire its redemption animation once.
    assert "just_redeemed" in body["data"]["meta"]

    statuses.clear()
    await client.post("/api/v1/reward_points/adjust", headers=web,
                      json={"category_id": pid, "delta": 3})
    status, data = statuses[0]
    assert status == refresh_mod.REWARD_POINTS_UPDATED
    balances = json.loads(data)
    assert isinstance(balances, list), "a bare array, not a resource"
    assert balances[0]["category_id"] == pid
    assert balances[0]["current_point_balance"] == 3

    statuses.clear()
    await client.delete(f"/api/v1/rewards/{rid}", headers=web)
    status, data = statuses[0]
    assert status == refresh_mod.REWARD_DELETED
    assert json.loads(data) == {"id": str(rid), "type": "reward"}


async def test_a_device_list_write_is_not_mistaken_for_a_settings_write(
        client, bound, statuses):
    """
    `/hq/frames/{name}/lists` contains both "lists" and "frames".

    Matching on substrings alone fired a settings push on every shopping-list
    edit. The domain table is ordered so nested resources win.
    """
    name, _t, hdr = bound
    statuses.clear()
    r = await client.post(f"/hq/frames/{name}/lists", headers=hdr,
                          data={"label": "Shopping", "kind": "shopping"})
    assert r.status_code == 200, r.text
    assert statuses == [], f"a list write pushed {statuses}"


async def test_reads_never_push(client, web, statuses):
    statuses.clear()
    for path in ("/api/v1/chores", "/api/v1/profiles", "/api/v1/lists"):
        assert (await client.get(path, headers=web)).status_code == 200
    assert statuses == []


async def test_the_command_carries_the_status(monkeypatch):
    """`{status}` in the command is what makes per-domain pushes possible."""
    from skylight_local.config import settings

    monkeypatch.setattr(settings, "refresh_command",
                        "adb shell am broadcast --es status {status}")
    assert refresh_mod.command_for(refresh_mod.CHORES).endswith("chore_refresh")

    # A command without the placeholder is the historical single-purpose form
    # and must keep working untouched.
    monkeypatch.setattr(settings, "refresh_command", "legacy --es status calendar_refresh")
    assert refresh_mod.command_for(refresh_mod.CHORES) == \
        "legacy --es status calendar_refresh"


async def test_a_timeout_does_not_raise_out_of_the_handler(monkeypatch):
    """
    `proc.kill()` on an already-dead process raises ProcessLookupError.

    Unguarded, that escaped the timeout handler and turned a logged timeout
    into an unhandled traceback -- which is how the first (cold-adb) push after
    a deploy failed while looking like a crash rather than a slow device.
    """
    from skylight_local.config import settings

    class DeadProcess:
        returncode = None

        async def communicate(self):
            raise asyncio.TimeoutError

        def kill(self):
            raise ProcessLookupError

    async def fake_exec(*_a, **_k):
        return DeadProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_shell", fake_exec)
    monkeypatch.setattr(settings, "refresh_timeout", 0.01)

    # Must return, not raise.
    await refresh_mod._run("whatever", refresh_mod.CHORES)


# ---- the MQTT transport (#65) ----------------------------------------------

@pytest.fixture
def mqtt(monkeypatch):
    """Point refresh at a broker and capture what it would publish."""
    published: list = []

    def fake_publish(topics, payload):
        published.append((topics, payload))

    monkeypatch.setattr(refresh_mod.settings, "mqtt_host", "mosquitto")
    monkeypatch.setattr(refresh_mod, "_publish_blocking", fake_publish)
    return published


async def register_device(client, android_id="d") -> str:
    r = await client.post("/register", headers={"Host": "skylight-us-east-1.pushy.me"},
                          json={"androidId": android_id})
    return r.json()["token"]


async def test_a_push_is_published_to_the_devices_own_topic(client, household, mqtt):
    """
    The SDK subscribes to the topic named after its token, so the token is the
    address. Publishing anywhere else reaches nobody.
    """
    import json

    token = await register_device(client)
    await refresh_mod._deliver_mqtt(refresh_mod.CALENDAR, None)

    topics, payload = mqtt[0]
    assert topics == [token]
    body = json.loads(payload)
    # Flat object: `publishNotification` turns every top-level key into an
    # intent extra, so this arrives exactly as the old adb broadcast did.
    assert body["status"] == "calendar_refresh"
    assert body["_pushyId"], "needed so a redelivery is dropped, not reapplied"


async def test_an_incremental_payload_rides_as_a_string(client, household, mqtt):
    """The handlers call `getStringExtra("data")` and deserialise it themselves."""
    import json

    await register_device(client)
    await refresh_mod._deliver_mqtt(refresh_mod.LIST_ITEM_CREATED,
                                    refresh_mod.list_item_payload(1, 2))
    _topics, payload = mqtt[0]
    body = json.loads(payload)
    assert isinstance(body["data"], str)
    assert json.loads(body["data"])["type"] == "ListItem"


async def test_every_registered_device_is_published_to(client, household, mqtt):
    a = await register_device(client, "one")
    b = await register_device(client, "two")
    await refresh_mod._deliver_mqtt(refresh_mod.CALENDAR, None)
    assert set(mqtt[0][0]) == {a, b}


async def test_no_registered_device_is_recorded_as_a_failure(client, household, mqtt):
    """
    Silence is the failure mode this issue exists about. Publishing into the
    void must leave a trace rather than looking like success.
    """
    await refresh_mod._deliver_mqtt(refresh_mod.CALENDAR, None)
    assert mqtt == []
    assert refresh_mod.describe()["last_failure"] is not None


async def test_describe_names_the_transport(client, household, mqtt):
    assert refresh_mod.describe()["transport"] == "mqtt"


# ---- a star that lands late is a star nobody saw (#224) ---------------------

async def test_ticking_a_chore_pushes_the_new_balance(client, web, statuses):
    """
    Reported live: the count beside a child's name did not move when they
    ticked a chore off. It was right on the next refresh, which is exactly the
    moment nobody is looking — the star is the reason the chore got done.

    `reward_points_updated` cannot ride the generic per-domain middleware the
    way `chore_refresh` does: it carries the balances that moved as its
    payload, so it has to be sent from somewhere that knows whose moved.
    """
    pid = (await client.post("/api/v1/profiles", headers=web,
                             json={"label": "Riley"})).json()["id"]
    cid = (await client.post("/api/v1/chores", headers=web, json={
        "summary": "Make Bed", "category_id": pid, "star_value": 3})).json()["id"]
    statuses.clear()

    r = await client.post(f"/api/v1/chores/{cid}/status", headers=web,
                          json={"status": "completed"})
    assert r.status_code == 200, r.text

    points = [s for s in statuses
              if isinstance(s, tuple) and s[0] == refresh_mod.REWARD_POINTS_UPDATED]
    assert points, f"no balance push; got {statuses}"
    assert '"current_point_balance": 3' in points[0][1] \
        or '"current_point_balance":3' in points[0][1], points[0][1]


async def test_unticking_pushes_the_balance_back_down(client, web, statuses):
    pid = (await client.post("/api/v1/profiles", headers=web,
                             json={"label": "Riley"})).json()["id"]
    cid = (await client.post("/api/v1/chores", headers=web, json={
        "summary": "Make Bed", "category_id": pid, "star_value": 3})).json()["id"]
    await client.post(f"/api/v1/chores/{cid}/status", headers=web,
                      json={"status": "completed"})
    statuses.clear()

    await client.post(f"/api/v1/chores/{cid}/status", headers=web,
                      json={"status": "pending"})
    points = [s for s in statuses
              if isinstance(s, tuple) and s[0] == refresh_mod.REWARD_POINTS_UPDATED]
    assert points, "un-ticking writes the compensating row, so it moves too"
    assert '"current_point_balance": 0' in points[0][1] \
        or '"current_point_balance":0' in points[0][1], points[0][1]


async def test_an_unowned_tick_pushes_no_balance(client, bound, statuses):
    """
    Nobody's chore credits nobody, so there is no total to report. The push
    must be skipped rather than sent for `category_id=None`.
    """
    _n, _t, hdr = bound
    made = await client.post("/hq/chores", headers=hdr, json={
        "summary": "Nobody's", "up_for_grabs": True, "reward_points": 2})
    statuses.clear()
    await client.put(f"/hq/chores/{made.json()['data']['id']}/completions",
                     headers=hdr, json={"status": "complete"})
    assert not [s for s in statuses
                if isinstance(s, tuple)
                and s[0] == refresh_mod.REWARD_POINTS_UPDATED]
