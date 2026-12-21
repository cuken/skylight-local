"""
The background sync loop.

Without it, an external calendar is imported exactly once — when somebody
remembers to press a button — and a Google calendar that only updates when you
remember to click is not a calendar.

**One replica, no lock.** The stack pins `replicas: 1` because SQLite (above
all on a network filesystem) tolerates a single writer, so there is no distributed lock here and none
is needed. That assumption is asserted rather than assumed: `assert_single_writer`
runs at startup and says so out loud, because the failure mode of quietly
running two of these is a corrupted database rather than a duplicated sync.

**Drain before pull, every round.** Pulling first would apply the provider's
older copy over a local edit that is still queued — the same revert `two_way`
used to produce, arriving on a timer instead of on a keystroke.

**A round that changed nothing fires nothing.** Every device refresh is an `adb`
round trip to a Pi across a zone boundary. Waking the frame on every poll would
poke it every few minutes forever; never waking it leaves the panel stale until
the app restarts, which is the failure the refresh mechanism exists to prevent.
So it is gated on counts, and the existing debounce collapses a round that
touched several sources into one delivery.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import select

from . import db as dbmod
from . import refresh
from .config import settings
from .models import CalendarAccount, SourceCalendar, Household
from .providers import base as providers
from .services import calendar_sync, calendar_writeback

log = logging.getLogger("skylight_local")

_task: Optional[asyncio.Task] = None


def scheduler_enabled() -> bool:
    return bool(settings.sync_enabled)


# ---- when a source is due ---------------------------------------------------

def interval_minutes(source: SourceCalendar) -> int:
    return int(source.sync_interval_minutes or settings.sync_interval_minutes)


def _jitter_fraction(source_id: int) -> float:
    """
    A stable offset in [0, 1) per source.

    Derived from the id rather than randomised: ten calendars still spread out
    instead of stampeding on the same tick, and a test can say exactly when a
    source is due instead of tolerating a window.
    """
    return ((source_id * 2654435761) % 1000) / 1000.0


def delay_minutes(source: SourceCalendar) -> float:
    """
    How long after the last attempt this source may run again.

    Failures back off exponentially and cap, so a feed that has been broken since
    Tuesday is retried hourly rather than every fifteen minutes for three days —
    while a source that is merely slow to change still comes back promptly once
    it works.
    """
    base = interval_minutes(source)
    failures = int(source.consecutive_failures or 0)
    if failures:
        base = min(base * (2 ** failures), settings.sync_backoff_cap_minutes)
    return base * (1.0 + 0.2 * _jitter_fraction(source.id))


def next_run_at(source: SourceCalendar) -> Optional[dt.datetime]:
    """When this source is next eligible, or None if it never is."""
    if not scheduler_enabled() or not source.enabled:
        return None
    last = source.last_attempt_at or source.last_synced_at
    if last is None:
        return dt.datetime.now(dt.timezone.utc)
    if last.tzinfo is None:
        last = last.replace(tzinfo=dt.timezone.utc)
    return last + dt.timedelta(minutes=delay_minutes(source))


def is_due(source: SourceCalendar, now: Optional[dt.datetime] = None) -> bool:
    due = next_run_at(source)
    return due is not None and due <= (now or dt.datetime.now(dt.timezone.utc))


# ---- one round --------------------------------------------------------------

@dataclass
class RoundResult:
    synced: int = 0
    failed: int = 0
    skipped: int = 0
    pushed: int = 0
    changes: int = 0
    errors: list[str] = field(default_factory=list)


async def sync_one(source_id: int) -> tuple[int, Optional[str]]:
    """
    Sync a single source in its own session.

    Its own session on purpose: a failure rolls back only this source, so one
    broken calendar cannot abort the round and leave the other nine unsynced.
    Returns `(changed_rows, error_or_None)`.
    """
    async with dbmod.sessionmaker()() as session:
        source = await session.get(SourceCalendar, source_id)
        if source is None or not source.enabled:
            return 0, None

        account = (await session.get(CalendarAccount, source.calendar_account_id)
                   if source.calendar_account_id else None)
        if account is not None and account.status == "needs_reauth":
            # Halt, don't retry. Presenting a dead credential on a loop is how an
            # account gets rate-limited, and no number of attempts will produce
            # consent the user withdrew.
            return 0, None

        household = await session.get(Household, source.household_id)
        default_tz = (household.timezone if household else None) or "UTC"

        changed = 0
        try:
            pushed = await calendar_writeback.drain(session, source_id=source.id)
            changed += pushed.pushed
            result = await calendar_sync.sync(session, source,
                                              default_tz=default_tz)
        except providers.NeedsReauth as exc:
            await session.commit()          # keep the status flip
            log.warning("sync: source %s needs reauth: %s", source_id, exc)
            return 0, str(exc)
        except Exception as exc:            # noqa: BLE001 - a bad feed must not
            await session.rollback()        # take the loop or the app down
            source = await session.get(SourceCalendar, source_id)
            if source is not None:
                await calendar_sync.record_failure(session, source, exc)
                await session.commit()
            log.warning("sync: source %s failed: %s", source_id, exc)
            return 0, str(exc)

        source.last_attempt_at = dt.datetime.now(dt.timezone.utc)
        await session.commit()
        changed += result.created + result.updated + result.deleted
        return changed, None


async def run_once(*, force: bool = False) -> RoundResult:
    """One pass over every due source. Safe to call directly from a test."""
    outcome = RoundResult()
    async with dbmod.sessionmaker()() as session:
        sources = (await session.execute(
            select(SourceCalendar).order_by(SourceCalendar.id)
        )).scalars().all()
        due = [s.id for s in sources
               if s.enabled and (force or is_due(s))]
        outcome.skipped = len(sources) - len(due)

    for source_id in due:
        changed, error = await sync_one(source_id)
        if error:
            outcome.failed += 1
            outcome.errors.append(error)
        else:
            outcome.synced += 1
        outcome.changes += changed

    if outcome.changes:
        # One delivery for the whole round: `calendar_changed` debounces, so a
        # round touching five sources still wakes the frame once.
        await refresh.calendar_changed()
    return outcome


# ---- the loop ---------------------------------------------------------------

async def assert_single_writer() -> None:
    """
    State the assumption the lock-free design rests on.

    Not enforceable from inside one container, so this logs rather than raises —
    but it puts the constraint somewhere it will be read when somebody scales the
    service to two replicas and starts wondering why the database is unhappy.
    """
    log.info("sync scheduler: assuming a single replica (SQLite "
             "tolerates one writer; run exactly one replica). "
             "Do not scale this service without replacing the database.")


async def _loop() -> None:
    await assert_single_writer()
    while True:
        try:
            await asyncio.sleep(settings.sync_tick_seconds)
            outcome = await run_once()
            if outcome.synced or outcome.failed:
                log.info("sync: %d synced, %d failed, %d changes",
                         outcome.synced, outcome.failed, outcome.changes)
        except asyncio.CancelledError:
            raise
        except Exception:                   # noqa: BLE001
            # The loop outliving its own bugs is the whole point: a sync failure
            # must never take the app down, and a dead scheduler is invisible.
            log.exception("sync: scheduler round raised; continuing")


def start() -> Optional[asyncio.Task]:
    """Start the loop, unless it is switched off. Never blocks startup."""
    global _task
    if not scheduler_enabled():
        log.info("sync scheduler: disabled (SKYLIGHT_SYNC_ENABLED=0)")
        return None
    if _task is not None and not _task.done():
        return _task
    _task = asyncio.create_task(_loop(), name="calendar-sync")
    return _task


async def stop() -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await _task
    _task = None
