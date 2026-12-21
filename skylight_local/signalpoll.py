"""
The loop that drains the Signal bridge (#287).

A sibling of `mailpoll.py`, for the same reasons that one is a sibling of
`scheduler.py`: different cadence, different failure mode, different switch.
Folding them together would mean a Signal outage surfacing in the mailbox logs.

The rule that matters is copied verbatim, though:

> The loop outliving its own bugs is the whole point.

A bridge that is down for an hour must recover on its own. Nobody notices a
dead poller until the photo they sent an hour ago never got an answer.

**Much faster than the mail poll, deliberately.** Email is a medium where a
twenty-minute reply is normal. Signal is a conversation: somebody who has just
sent a photo is still holding their phone, and a five-second round trip is the
difference between a bot and a batch job.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import Optional

from .config import settings

log = logging.getLogger("skylight_local")

_task: Optional[asyncio.Task] = None


@dataclass
class Outcome:
    """What one round did. Mirrors `mailbox.run_once` so the logs read alike."""
    configured: bool = False
    received: int = 0
    handled: int = 0
    refused: int = 0
    failed: int = 0


def enabled() -> bool:
    """
    Whether to run the loop at all.

    Unlike the mail poller this *is* gated on configuration, because there is
    no Settings screen for Signal yet: with no bridge URL there is nothing a
    round could do but fail, and a loop that logs a connection error every five
    seconds is worse than no loop.
    """
    from .services import signal as signal_svc
    return settings.signal_poll_enabled and signal_svc.configured()


async def run_once(sessionmaker) -> Outcome:
    """
    Drain the bridge once and route everything in it.

    **Every message gets its own session and its own try.** One malformed envelope
    must not cost the others: the bridge acknowledges on read, so anything
    dropped here is gone, and a round that dies half way through would lose the
    rest of the batch with no way to ask for it again.
    """
    from .services import inbound_signal, signal as signal_svc

    outcome = Outcome(configured=signal_svc.configured())
    if not outcome.configured:
        return outcome

    try:
        messages = await signal_svc.receive()
    except signal_svc.SignalError as exc:
        log.warning("signal: could not receive: %s", exc)
        outcome.failed += 1
        return outcome

    outcome.received = len(messages)
    for message in messages:
        async with sessionmaker() as session:
            try:
                what = await inbound_signal.handle(session, message)
                await session.commit()
                outcome.handled += 1
                log.info("signal: %s", what)
            except inbound_signal.SignalRouteError as exc:
                # Expected refusals: an unknown sender, a reaction on something
                # that is not ours, a stray emoji. Logged at info because they
                # are ordinary, not faults.
                await session.rollback()
                outcome.refused += 1
                log.info("signal: dropped a message — %s", exc)
            except Exception:                        # noqa: BLE001
                await session.rollback()
                outcome.failed += 1
                log.exception("signal: handling a message raised")
    return outcome


async def _loop() -> None:
    from .db import sessionmaker

    log.info("signal poller: every %ss", settings.signal_poll_seconds)
    while True:
        try:
            await asyncio.sleep(settings.signal_poll_seconds)
            outcome = await run_once(sessionmaker())
            if outcome.received:
                log.info("signal: %d received, %d handled, %d refused, "
                         "%d failed", outcome.received, outcome.handled,
                         outcome.refused, outcome.failed)
        except asyncio.CancelledError:
            raise
        except Exception:                            # noqa: BLE001
            log.exception("signal: poll round raised; continuing")


def start() -> Optional[asyncio.Task]:
    """Start the loop, unless Signal is not set up. Never blocks startup."""
    global _task
    if not enabled():
        log.info("signal poller: disabled (no SKYLIGHT_SIGNAL_API/NUMBER)")
        return None
    if _task is not None and not _task.done():
        return _task
    _task = asyncio.create_task(_loop(), name="signal-poll")
    return _task


async def stop() -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await _task
    _task = None
