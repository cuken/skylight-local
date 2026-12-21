"""
Noticing a frame that authenticates happily and receives nothing (#195).

**The failure this exists for.** A frame can activate, authenticate, and serve
every screen correctly while receiving no pushes at all. It happened here: a Pi
was set up following a runbook whose hosts-file recipe listed only
`app.ourskylight.com` and not `skylight-us-east-1.pushy.me`, so the Pushy SDK
registered with *Skylight's real service* and subscribed to a broker we do not
control. The display went stale for half an hour with a deleted profile still
on 337 events.

Nothing caught it, because every signal available said healthy: activation
succeeded, every endpoint answered 200, the frame's own Settings screen said
"Connection to Skylight servers: Connected" — that reflects the API connection,
which was fine — and the server logged the push as *delivered*, because
publishing to the broker succeeded. There was simply no subscriber.

**Why the source address.** `frames` and `push_devices` are not linked and
cannot easily be: `/pushy/register` is the SDK's own call and carries no frame
credential, and nothing in a frame's authenticated requests names its push
token. The one fact both halves share is where they came from, and for a
wall-mounted device on a LAN that is stable.

So this is **a heuristic and is documented as one**. It answers "did anything
at this address ever register for push?", not "is this exact frame
subscribed". It is wrong behind NAT or a proxy that rewrites the client
address, and it is silent rather than wrong when it has no address to compare.
That is the right direction: the failure it replaces was *invisible*, and a
hint that points at the right frame beats a certainty nobody can compute.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Frame, PushDevice

#: How recently a frame must have spoken to be worth asking about. Frames poll
#: continuously, so anything quiet for this long is off, not broken — and a
#: retired frame that nobody has unbound should not raise an alarm forever.
ACTIVE_WITHIN = dt.timedelta(hours=6)

#: A push device this stale is not part of the current picture. Used only to
#: decide whether the evidence is complete enough to judge on — a long-dead
#: registration must not block the check forever.
DEVICE_STALE_AFTER = dt.timedelta(days=30)


def _aware(value: Optional[dt.datetime]) -> Optional[dt.datetime]:
    """SQLite hands back naive datetimes; everything here is UTC."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


async def unsubscribed_frames(
    session: AsyncSession, now: Optional[dt.datetime] = None,
) -> list[dict]:
    """
    Frames that are talking to us from an address no push device registered from.

    Empty is the healthy answer, and also the answer whenever the question
    cannot be asked — a frame with no recorded address is skipped rather than
    reported, because "we do not know" and "it is broken" must not look alike.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    cutoff = now - ACTIVE_WITHIN

    if not await evidence_is_complete(session, now):
        return []

    registered = {
        ip for (ip,) in await session.execute(
            select(PushDevice.registered_ip).where(PushDevice.registered_ip.isnot(None)))
    }

    out: list[dict] = []
    frames = (await session.execute(select(Frame))).scalars().all()
    for frame in frames:
        seen = _aware(frame.last_seen_at)
        if seen is None or seen < cutoff:
            continue                      # quiet: off, or retired
        if not frame.last_seen_ip:
            continue                      # nothing to compare; say nothing
        if frame.last_seen_ip in registered:
            continue
        out.append({
            "frame_id": frame.id,
            "name": frame.name,
            "address": frame.last_seen_ip,
            "last_seen_at": seen.isoformat(),
        })
    return out


async def evidence_is_complete(session: AsyncSession,
                               now: Optional[dt.datetime] = None) -> bool:
    """
    Whether we know enough to accuse anything of being unsubscribed.

    **Absence of a matching registration only means something once we have
    observed every device register.** `registered_ip` is filled when a device
    calls `/register` or `/devices/auth`, which it does on connect — so a
    device holding a long-lived MQTT connection may not do so for days after
    this ships. In that window its address is unknown, and a frame sitting
    behind it would be reported as unsubscribed while it is perfectly fine.

    That was not hypothetical: on the day this shipped the live database had
    one device with a known address and three without, including the Pi whose
    frame was healthy and pushing. Reporting it would have taught everybody to
    ignore this field within a week, which is the exact fate of the signals
    #195 is about.

    So: judge only when every device that is not long dead has an address.
    Silence here is "we cannot tell yet", and `summary()` says which it is.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    fresh = now - DEVICE_STALE_AFTER
    devices = (await session.execute(select(PushDevice))).scalars().all()
    current = [d for d in devices
               if (_aware(d.last_seen_at) or now) >= fresh]
    return all(d.registered_ip for d in current)


async def summary(session: AsyncSession,
                  now: Optional[dt.datetime] = None) -> dict:
    """
    A compact push-health block for `/healthz`.

    `unsubscribed` is the part worth alerting on; the counts are there so that
    an empty list can be read as "checked and fine" rather than "did not look".
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    cutoff = now - ACTIVE_WITHIN
    frames = (await session.execute(select(Frame))).scalars().all()
    active = [f for f in frames
              if (_aware(f.last_seen_at) or dt.datetime.min.replace(
                  tzinfo=dt.timezone.utc)) >= cutoff]
    devices = (await session.execute(select(PushDevice))).scalars().all()
    complete = await evidence_is_complete(session, now)
    return {
        "frames_active": len(active),
        "devices_registered": len(devices),
        # Named so an empty list is never ambiguous: "ready" means we looked
        # and everything is fine, "waiting" means we cannot tell yet because
        # some device has not registered since its address started being
        # recorded. Reporting those two the same way is how a check becomes
        # noise.
        "evidence": "ready" if complete else "waiting",
        "unsubscribed": await unsubscribed_frames(session, now),
    }
