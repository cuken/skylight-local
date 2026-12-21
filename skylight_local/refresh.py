"""
Telling the device its calendar is stale.

The device caches the calendar per MONTH in its own Room database
(`CalendarLoadedMonthsDB`) and never refetches a month it has already loaded.
Nothing we put in an HTTP response can fix that: a month it considers loaded is
simply never requested again. That is why edits kept "not showing up" until the
app was restarted, while months it had never opened rendered correctly.

Upstream's lever is a push. `CalendarPushNotificationsHandlerImpl` matches
`status=calendar_refresh`, and when `action`/`data` are ABSENT it calls
`setCalDbPopulated(false)` -- a full invalidation. With them present it applies
a create/update/destroy incrementally instead. We use the full form: it is one
message, it cannot drift from our state, and the refetch that follows is a
single request for the visible window.

Delivery is deliberately NOT Pushy. Pushy is Skylight's paid service and the
app's credentials are theirs, so sending through it would be using someone
else's infrastructure to run our hardware. The same intent can be broadcast
locally on the device, which is all the handler actually reacts to:

    am broadcast -a pushy.me \\
        -n com.skylight/odesk.johnlife.skylight.receivers.NotificationReceiver \\
        --es status calendar_refresh

So `SKYLIGHT_REFRESH_COMMAND` is whatever runs that where the device lives --
`adb shell ...` over USB or adb-over-TCP to the frame. Unset, this
whole module is inert and nothing changes. Put `{status}` in the command where
the status value belongs; a command without it gets `calendar_refresh`, which
is what this module used to send unconditionally.

**`calendar_refresh` only invalidates the calendar.** That is the whole of what
`CalendarPushNotificationsHandlerImpl` does, and sending it after a chore write
achieves nothing -- the device does not poll chores on a timer either, so a
task edited anywhere but on the panel stayed invisible until the frame changed
day or restarted. Found in production 2026-08-09.

The app's own status vocabulary, read out of its dex strings and then confirmed
one at a time against a real frame by broadcasting each and watching which
endpoint it refetched:

    calendar_refresh        calendar events
    chore_refresh           /hq/chores
    categories_changed      /hq/categories
    meal_sitting_refresh    /hq/meals/sittings
    albums_changed          /hq/frames/{name}/albums
    settings_updated        /hq/frames/{name}

`list_updated`, `list_item_updated`, `reward_updated` and
`reward_points_updated` produce **no** refetch when sent bare, which is what
made lists and rewards look unpushable for a while (#67). They are the
*incremental* form: the handler applies a create/update/destroy from
`action`/`data`, so a status with nothing attached is silently a no-op rather
than an error.

Both now carry that payload -- the shapes are recorded on the constants below,
read out of `ListsNotificationHandlerImpl` and `RewardsNotificationHandlerImpl`
rather than guessed -- so every domain in this module pushes something the
device acts on.

This hangs off the HTTP layer, so it only sees writes that come through this
API. That is deliberate: anything editing the database directly -- including a
future web app -- is expected to go through the REST API too, so the request
path is a complete picture of what changed.

Firing is debounced and never blocks a request: a bulk import that writes forty
events should produce one refresh, and a device that is switched off must not
make writes hang or fail.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import secrets
import shlex
import time
from typing import Optional

from .config import settings

log = logging.getLogger("skylight_local")

#: Statuses the device acts on. Anything not here is silently useless, so
#: callers name a domain and this module owns the mapping.
CALENDAR = "calendar_refresh"
#: Lists and rewards have no blanket form. Read out of the decompiled client
#: (`ListsNotificationHandlerImpl`, `RewardsNotificationHandlerImpl`): every one
#: of their statuses is *incremental* and fetches or evicts one entity, so a
#: bare status is silently a no-op -- which is exactly what #67 observed when
#: each was broadcast on its own against a live frame.
LIST_CREATED = "list_created"
LIST_UPDATED = "list_updated"
LIST_DELETED = "list_deleted"
LIST_ITEM_CREATED = "list_item_created"
LIST_ITEM_UPDATED = "list_item_updated"
LIST_ITEM_DELETED = "list_item_deleted"
#: Rewards are incremental too, and each wants a different shape — read from
#: `RewardsNotificationHandlerImpl`. `reward_updated` takes a whole JSON:API
#: document, `reward_deleted` only `{id, type}`, and `reward_points_updated`
#: takes a bare *array* of balances rather than a resource at all.
REWARD_UPDATED = "reward_updated"
REWARD_DELETED = "reward_deleted"
REWARD_POINTS_UPDATED = "reward_points_updated"
CHORES = "chore_refresh"
CATEGORIES = "categories_changed"
MEALS = "meal_sitting_refresh"
ALBUMS = "albums_changed"
SETTINGS = "settings_updated"
#: The photo cache. Read out of `FramePushNotificationHandlerImpl`, which
#: handles it beside `message_deleted` and `message_state`.
#:
#: Needed *as well as* `ALBUMS`, and finding that out cost an evening: an album
#: arrives from `/hq/frames/{name}/albums` but its pictures come from
#: `/hq/messages`, so pushing only `albums_changed` puts the album on the wall
#: with nothing in it. Sixteen screensavers were dropped in, the album appeared,
#: and it was empty — which reads as a broken feature rather than as half a
#: notification.
MESSAGES = "message_clear_cache"

# Only one delivery in flight, and at most one per debounce window. Statuses
# accumulate while a window is open, so a burst of mixed writes becomes one
# delivery per distinct status rather than one per request.
_lock = asyncio.Lock()
_pending: asyncio.Task | None = None
_queued: set[tuple[str, str | None]] = set()
_last_fired: float = 0.0


def configured() -> bool:
    """Whether there is any way at all to reach a device."""
    return bool(settings.refresh_command.strip()) or using_mqtt()


async def _run(command: str, status: str = "") -> None:
    proc = await asyncio.create_subprocess_shell(
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(
            proc.communicate(), timeout=settings.refresh_timeout)
    except asyncio.TimeoutError:
        # The process may already be gone -- `communicate()` can time out on the
        # pipe while the child exits underneath us -- and an unguarded kill then
        # raises ProcessLookupError *out of the timeout handler*, turning a
        # logged timeout into an unhandled traceback that buries it.
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        log.warning("refresh: %s timed out after %ss", status or "push",
                    settings.refresh_timeout)
        return
    if proc.returncode != 0:
        log.warning("refresh: %s FAILED, exit %s: %s", status or "push",
                    proc.returncode,
                    (out or b"").decode(errors="replace").strip()[:300])
    else:
        # Name the status. It was hardcoded, so the log said
        # "calendar_refresh delivered" no matter what went out --
        # which is part of why sending the wrong status for months
        # looked exactly like success.
        log.info("refresh: %s delivered", status or "push")


def extras_for(data: str | None) -> str:
    """
    The extra intent arguments carrying an incremental payload.

    `jr.b.handleNotificationIntent` reads `status`, `action`, `data`, `meta` and
    `origin` off the intent. The blanket statuses need only `status`; the
    incremental ones deserialise `data` into a resource and fetch it, so without
    it they parse to null and the handler returns "unhandled".
    """
    return f"--es data {shlex.quote(data)}" if data else ""


def command_for(status: str, data: str | None = None) -> str:
    """
    The shell command that delivers `status`, and its payload if it has one.

    A command without `{status}` is the historical single-purpose form; it gets
    run as-is, which keeps an existing deployment working unchanged. A command
    without `{extras}` cannot carry a payload at all -- which is not silent,
    because a status that needs one does nothing without it.
    """
    command = settings.refresh_command
    if "{status}" in command:
        command = command.replace("{status}", status)
    if "{extras}" in command:
        return command.replace("{extras}", extras_for(data))
    if data:
        log.warning("refresh: %s needs a data payload but SKYLIGHT_REFRESH_COMMAND "
                    "has no {extras} placeholder; the device will ignore it", status)
    return command


# ---- delivery outcome -------------------------------------------------------
#
# Failures are swallowed on purpose -- a calendar edit must not fail because a
# panel is switched off -- but "swallowed" used to also mean "invisible". This
# transport has now died silently twice: once because adb trust was lost, and
# once because `am broadcast` was being denied by Android while still exiting 0,
# so the log said "delivered" for weeks of nothing. Recording the last success
# and the last failure is what makes that noticeable. See #65.

_last_success: Optional[dt.datetime] = None
_last_failure: Optional[tuple[dt.datetime, str]] = None


def _succeeded(status: str) -> None:
    global _last_success
    _last_success = dt.datetime.now(dt.timezone.utc)
    log.info("refresh: %s delivered", status)


def _failed(status: str, why: str) -> None:
    global _last_failure
    _last_failure = (dt.datetime.now(dt.timezone.utc), f"{status}: {why}")
    log.warning("refresh: %s FAILED: %s", status, why)


# ---- MQTT ------------------------------------------------------------------

def using_mqtt() -> bool:
    return bool(settings.mqtt_host.strip())


async def _device_topics() -> list[str]:
    """
    Every registered device's topic.

    The SDK subscribes to the topic named after its own token, so the token *is*
    the address. Imported here rather than at module scope: `db` reaches models
    which reach nothing here, but keeping it local means `refresh` stays
    importable by anything.
    """
    from .db import sessionmaker
    from .models import PushDevice
    from sqlalchemy import select

    async with sessionmaker()() as session:
        return list((await session.execute(select(PushDevice.token))).scalars().all())


def _publish_blocking(topics: list[str], payload: str) -> None:
    """One connect, N publishes, disconnect. Called off the event loop."""
    import paho.mqtt.publish as publish

    auth = None
    if settings.mqtt_username:
        auth = {"username": settings.mqtt_username,
                "password": settings.mqtt_password}
    publish.multiple(
        [{"topic": topic, "payload": payload,
          # QoS 1: the SDK subscribes at 1 and a refresh that is silently
          # dropped is the failure mode this whole issue exists about.
          "qos": 1, "retain": False}
         for topic in topics],
        hostname=settings.mqtt_host, port=settings.mqtt_port,
        auth=auth, tls={} if settings.mqtt_tls else None,
        client_id="skylight-local-publisher",
    )


async def _deliver_mqtt(status: str, data: Optional[str]) -> None:
    """
    Publish one notification to every registered device.

    The payload is a flat JSON object because that is exactly what
    `PushyBroadcastManager.publishNotification` turns into intent extras: each
    top-level key becomes one, so `{"status": "calendar_refresh"}` arrives as
    the same intent `am broadcast --es status calendar_refresh` used to send.

    `_pushyId` is included so a redelivery is dropped rather than applied twice
    -- the SDK remembers ids it has already seen.
    """
    topics = await _device_topics()
    if not topics:
        _failed(status, "no device has registered for push yet")
        return

    message = {"status": status, "_pushyId": secrets.token_hex(8)}
    if data:
        # A string, deliberately: the handlers read `getStringExtra("data")`
        # and deserialise it themselves.
        message["data"] = data

    await asyncio.to_thread(_publish_blocking, topics, json.dumps(message))
    _succeeded(status)


async def _fire_after_debounce() -> None:
    global _last_fired, _pending
    await asyncio.sleep(settings.refresh_debounce_seconds)
    async with _lock:
        _pending = None
        statuses = sorted(_queued)
        _queued.clear()
        _last_fired = time.monotonic()

    # A command with no placeholder can only say one thing, so saying it more
    # than once per window is pure adb round trips at the device.
    if "{status}" not in settings.refresh_command:
        statuses = statuses[:1]

    for status, data in statuses:
        try:
            if using_mqtt():
                await _deliver_mqtt(status, data)
            else:
                await _run(command_for(status, data), status)
        except Exception as exc:
            # A missing adb, an unplugged device, an unreachable broker -- none
            # of that is worth failing the write that triggered it. It is worth
            # recording, which is what `_failed` is for.
            _failed(status, f"{type(exc).__name__}: {exc}")
            log.exception("refresh: delivery failed for %s", status)


async def changed(*statuses: str, data: str | None = None) -> None:
    """
    Note that something the device displays changed, and schedule a push.

    Safe to call on every write. Coalesces a burst into one delivery per
    distinct status and returns immediately; the caller never waits on the
    device.
    """
    global _pending
    if not configured() or not statuses:
        return
    async with _lock:
        _queued.update((status, data) for status in statuses)
        if _pending is not None:            # already scheduled
            return
        _pending = asyncio.create_task(_fire_after_debounce())


# ---- incremental payloads ---------------------------------------------------
#
# Shapes read from the decompiled client rather than guessed. `mr.a` is the
# resource the lists handler deserialises: `id`, `type`, and an optional
# `relationships`, with `nr.c` supplying `{id, type}` for the nested reference.
# The handler only acts when the outer type is `ListItem` *and* the nested one
# is `List`, so both must be right or it silently returns "unhandled".

def list_payload(list_id: int) -> str:
    """The `data` for `list_created` / `list_updated` / `list_deleted`."""
    return json.dumps({"id": str(list_id), "type": "List"})


def list_item_payload(list_id: int, item_id: int) -> str:
    """The `data` for the `list_item_*` statuses. `fetchListItem` needs both ids."""
    return json.dumps({
        "id": str(item_id),
        "type": "ListItem",
        "relationships": {"list": {"data": {"id": str(list_id), "type": "List"}}},
    })


def reward_payload(resource: dict) -> str:
    """
    The `data` for `reward_updated`, which is a whole JSON:API document.

    `serializers.reward_resource` already produces exactly the resource the
    handler deserialises — attributes, the nullable `category` relationship and
    the `meta` block it uses to fire its redemption animation once — so the
    payload is that, wrapped.
    """
    return json.dumps({"data": resource})


def reward_deleted_payload(reward_id: int) -> str:
    """The `data` for `reward_deleted`: the innermost `{id, type}` only."""
    return json.dumps({"id": str(reward_id), "type": "reward"})


def reward_points_payload(balances: list[dict]) -> str:
    """
    The `data` for `reward_points_updated`: a bare array, not a resource.

    The handler deserialises it with a list serialiser and hands the result to
    `onPointProfilesUpdated`, so every profile whose balance moved should be in
    one message rather than one message each.
    """
    return json.dumps([
        {
            "category_id": b["category_id"],
            "current_point_balance": b.get("current_point_balance", 0),
            "lifetime_points_earned": b.get("lifetime_points_earned", 0),
            "chores_completed_with_rewards_count":
                b.get("chores_completed_with_rewards_count", 0),
        }
        for b in balances
    ])


async def reward_changed(status: str, data: str) -> None:
    """Queue one of the incremental reward statuses with its payload."""
    await changed(status, data=data)


async def list_changed(status: str, list_id: int,
                       item_id: int | None = None) -> None:
    """Queue one of the incremental list statuses with the payload it needs."""
    await changed(status, data=(list_payload(list_id) if item_id is None
                                else list_item_payload(list_id, item_id)))


async def calendar_changed() -> None:
    """Back-compat shim for callers that only ever meant the calendar."""
    await changed(CALENDAR)


async def refresh_now(status: str = CALENDAR) -> bool:
    """Deliver immediately, bypassing the debounce. False if unconfigured."""
    if not configured():
        return False
    await _run(command_for(status), status)
    return True


def describe() -> dict:
    """
    What the transport is and whether it is actually working.

    `last_success` / `last_failure` are the point: this transport has died
    silently twice, and both times the only symptom was a panel quietly showing
    stale data. A check that alerts when the last success ages past a threshold
    is worth more than any amount of care in the delivery code (#65).
    """
    return {
        "transport": "mqtt" if using_mqtt() else ("adb" if configured() else "none"),
        "mqtt_host": settings.mqtt_host or None,
        "last_success": _last_success.isoformat() if _last_success else None,
        "last_failure_at": _last_failure[0].isoformat() if _last_failure else None,
        "last_failure": _last_failure[1] if _last_failure else None,
        "configured": configured(),
        "command": settings.refresh_command or None,
        "debounce_seconds": settings.refresh_debounce_seconds,
    }


def default_command_hint() -> str:
    """The emulator form, for docs and the admin endpoint."""
    return shlex.join([
        "adb", "shell", "am", "broadcast", "-a", "pushy.me",
        "-n", "com.skylight/odesk.johnlife.skylight.receivers.NotificationReceiver",
        "--es", "status", "calendar_refresh",
    ])

