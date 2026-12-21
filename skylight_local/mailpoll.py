"""
The loop that drains the Magic Import mailbox (#138).

Deliberately a sibling of `scheduler.py` rather than a branch inside it. They
are two jobs with different cadences, different failure modes and different
switches, and folding them together would mean a mailbox outage showing up in
the calendar sync logs. The shape is copied on purpose, though — including the
rule that matters most:

> The loop outliving its own bugs is the whole point.

A mailbox failure must never take the app down, and a dead poller is invisible
until somebody notices their forwarded newsletter went unanswered.

Off unless a mailbox is configured, and off in tests: polling Gmail from a test
run would be slow, flaky and rude.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Optional

from .config import settings

log = logging.getLogger("skylight_local")

_task: Optional[asyncio.Task] = None


def enabled() -> bool:
    """
    Whether to run the loop at all.

    Always, unless explicitly switched off. It cannot be `settings.mail_enabled`
    any more: since #148 the mailbox may be configured in Settings, and a loop
    that only started when an environment variable was present would leave
    somebody staring at a saved mailbox that never polls until the next
    redeploy — the exact ceremony #148 exists to remove.

    A round with nothing configured is one indexed SELECT and returns, so the
    cost of running it regardless is not worth a switch nobody would find.
    """
    return settings.mail_poll_enabled


async def _loop() -> None:
    from .db import sessionmaker
    from .services import mailbox

    log.info("mail poller: every %ss", int(settings.mail_poll_seconds))
    quiet = False
    while True:
        try:
            await asyncio.sleep(settings.mail_poll_seconds)
            outcome = await mailbox.run_once(sessionmaker())
            if outcome.configured and quiet:
                log.info("mail poller: mailbox configured, now watching")
                quiet = False
            elif not outcome.configured and not quiet:
                # Said once, not every two minutes. A log line per round would
                # bury the ones that matter.
                log.info("mail poller: no mailbox configured yet")
                quiet = True
            if outcome.fetched:
                log.info("mail: %d fetched, %d submitted, %d replied, "
                         "%d refused, %d failed",
                         outcome.fetched, outcome.submitted, outcome.replied,
                         outcome.refused, outcome.failed)
        except asyncio.CancelledError:
            raise
        except Exception:                    # noqa: BLE001
            # Same rule as the sync scheduler: survive our own bugs. A mailbox
            # that is down for an hour must not need a restart to recover.
            log.exception("mail: poll round raised; continuing")


def start() -> Optional[asyncio.Task]:
    """Start the loop, unless there is no mailbox. Never blocks startup."""
    global _task
    if not enabled():
        log.info("mail poller: disabled (no SKYLIGHT_MAIL_USERNAME)")
        return None
    if _task is not None and not _task.done():
        return _task
    _task = asyncio.create_task(_loop(), name="mail-poll")
    return _task


async def stop() -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await _task
    _task = None
