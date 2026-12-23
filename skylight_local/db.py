"""Async SQLAlchemy engine + session plumbing."""
from __future__ import annotations
import logging
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .config import settings
from .models import Base

log = logging.getLogger("skylight_local")

_engine = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def engine():
    global _engine
    if _engine is None:
        _engine = create_async_engine(settings.database_url, future=True)
    return _engine


def sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(engine(), expire_on_commit=False)
    return _sessionmaker


async def init_db() -> None:
    async with engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_missing_columns)
        await conn.run_sync(_relax_chore_category)
        await conn.run_sync(_heal_chore_invariants)
        await conn.run_sync(_sign_media_urls)


# Columns added after a database was first created. `create_all` only creates
# missing TABLES, so a new column on an existing table is invisible to it and
# every query against it fails. There is no migration tool here and the local
# database holds real household data, so add them in place. SQLite's
# ADD COLUMN is cheap and this is a no-op once applied.
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("recipes", "mealie_id", "VARCHAR(36)"),
    ("sittings", "request_id", "VARCHAR(36)"),
    ("messages", "liked", "BOOLEAN DEFAULT 0"),
    # A recipe a model read off a page with no JSON-LD (#132).
    ("recipes", "inferred", "BOOLEAN DEFAULT 0"),
    ("recipes", "inferred_by", "VARCHAR(120)"),
    # Spotting a frame that never registered for push (#195).
    ("frames", "last_seen_ip", "VARCHAR(45)"),
    ("push_devices", "registered_ip", "VARCHAR(45)"),
    # Linking a household profile to a web account.
    ("categories", "web_username", "VARCHAR(160)"),
    # Magic Import over Signal (#287). `reply_ref` is the sent-timestamp of the
    # proposal message, which is the only handle a reaction can be matched
    # against; `channel` splits the submitter allowlist by transport.
    #
    # The unique constraint on `inbound_senders` stays (household_id, address)
    # rather than growing `channel`: SQLite cannot alter one in place, so
    # widening it means rebuilding the table, and the collision it would
    # prevent -- one household holding the same string as both an email address
    # and a phone number -- cannot happen with real values.
    ("import_batches", "reply_ref", "VARCHAR(64)"),
    ("inbound_senders", "channel", "VARCHAR(16) DEFAULT 'email'"),
    # Account-backed calendar sources (#56). `calendar_accounts` itself is a new
    # table and arrives via create_all; these hang off rows that already exist.
    ("source_calendars", "calendar_account_id", "INTEGER"),
    ("source_calendars", "remote_id", "VARCHAR(255)"),
    ("source_calendars", "display_name", "VARCHAR(160)"),
    ("source_calendars", "sync_token", "TEXT"),
    ("source_calendars", "color", "VARCHAR(16)"),
    ("source_calendars", "enabled", "BOOLEAN DEFAULT 1"),
    ("source_calendars", "sync_interval_minutes", "INTEGER"),
    ("source_calendars", "last_error", "TEXT"),
    ("source_calendars", "consecutive_failures", "INTEGER DEFAULT 0"),
    ("source_calendars", "last_attempt_at", "DATETIME"),
    ("calendar_events", "remote_id", "VARCHAR(255)"),
    ("calendar_events", "remote_etag", "VARCHAR(255)"),
    # Added after `calendar_accounts` shipped in this branch, so a database that
    # already linked an account gets it in place rather than only on a fresh
    # `create_all`.
    ("calendar_accounts", "owner_profile_id", "INTEGER"),
    # Per-household reward permissions (#114). Null = the env default.
    ("households", "device_can_edit_rewards", "BOOLEAN"),
    ("households", "device_can_adjust_points", "BOOLEAN"),
    # Real last-seen for devices (#80). Existing rows start null and fill in the
    # first time each device authenticates, so an untouched frame reads as
    # "never seen" rather than as freshly active.
    ("frames", "last_seen_at", "DATETIME"),
    # The household's Harris Teeter (#137). Null until somebody picks one.
    ("households", "kroger_location_id", "VARCHAR(24)"),
    ("households", "kroger_location_name", "VARCHAR(160)"),
    # Where an event is, for the frame's per-event weather (#197). No DEFAULT
    # on the coordinates on purpose: the client discards a pair that is exactly
    # 0.0, so a zero default would read as "geocoded to null island" rather
    # than "not geocoded". `geocoding_attempted` does default, because false is
    # the truth for every row that predates this.
    ("calendar_events", "latitude", "FLOAT"),
    ("calendar_events", "longitude", "FLOAT"),
    ("calendar_events", "geocoding_attempted", "BOOLEAN DEFAULT 0"),
    # What the geocoder was actually asked, which is coarser than the stored
    # location (#197). Added after the table shipped, so existing rows need it.
    ("geocode_cache", "asked", "VARCHAR(512)"),
    # The phone app's owner-profile screen, and its hide-a-frame action. `users`
    # is a new table but it shipped in an earlier release than these columns,
    # so production has the table without them — `create_all` would not notice.
    ("users", "name", "VARCHAR(160)"),
    ("users", "birthday", "VARCHAR(16)"),
    ("frames", "hidden", "BOOLEAN DEFAULT 0"),
)


def _add_missing_columns(conn) -> None:
    from sqlalchemy import text
    for table, column, ddl in _ADDED_COLUMNS:
        rows = conn.execute(text(f"PRAGMA table_info({table})")).fetchall()
        if not rows:                                   # table isn't there yet
            continue
        if any(r[1] == column for r in rows):
            continue
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
    for table, key in (("recipes", "mealie_id"), ("sittings", "request_id")):
        conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS uq_{table}_{key} "
                          f"ON {table}(household_id, {key})"))


def _relax_chore_category(conn) -> None:
    """
    Let `chores.category_id` be null, so a chore can be Up For Grabs (#158).

    Adding a column is one statement; *removing a constraint* is not — SQLite
    has no `ALTER COLUMN`, so the only way is to rebuild the table and copy the
    rows. Done here rather than reaching for a migration framework because it is
    one table, once, and `create_all` already leaves existing tables alone.

    Guarded on `notnull`, so it runs at most once and is a no-op on a database
    created after this shipped.
    """
    from sqlalchemy import text

    rows = conn.execute(text("PRAGMA table_info(chores)")).fetchall()
    if not rows:                                       # fresh database
        return
    category = next((r for r in rows if r[1] == "category_id"), None)
    if category is None or not category[3]:            # r[3] is `notnull`
        return

    # Quoted, because `chores.group` is a SQL reserved word and an unquoted
    # column list makes the copy a syntax error — which is a failed start-up
    # against a real database, not a test-only detail.
    columns = ", ".join(f'"{r[1]}"' for r in rows)
    conn.execute(text("PRAGMA foreign_keys=OFF"))
    conn.execute(text("ALTER TABLE chores RENAME TO chores_pre158"))

    # **Indexes keep their names when their table is renamed.** So the old
    # table's `ix_chores_start` is still called that, and creating the new table
    # fails on the collision — after the rename has already committed, leaving
    # the rows in a table nothing reads. That is exactly what happened in
    # production on 2026-08-12; dropping them first is what makes the rebuild
    # safe to retry. `sql IS NOT NULL` skips SQLite's own auto-indexes, which
    # cannot be dropped and go with the table anyway.
    stale = conn.execute(text(
        "SELECT name FROM sqlite_master WHERE type = 'index' "
        "AND tbl_name = 'chores_pre158' AND sql IS NOT NULL")).fetchall()
    for (name,) in stale:
        conn.execute(text(f'DROP INDEX "{name}"'))

    Base.metadata.tables["chores"].create(conn)
    conn.execute(text(
        f"INSERT INTO chores ({columns}) SELECT {columns} FROM chores_pre158"))
    conn.execute(text("DROP TABLE chores_pre158"))
    conn.execute(text("PRAGMA foreign_keys=ON"))

    # A chore that was Up For Grabs *and* assigned is the contradiction this
    # issue is about: the service already refused to count it as anybody's work.
    # Now that null is expressible, say it once, in the column.
    conn.execute(text(
        "UPDATE chores SET category_id = NULL WHERE up_for_grabs = 1"))


def _heal_chore_invariants(conn) -> None:
    """
    Restate the chore invariants that direct row construction can skip (#180).

    Two of them, and they have to be applied together: a chore with a null
    `group`/`series` fails the client's serialiser for the *whole list*, so
    flagging unowned chores visible without fixing those turns an empty Tasks
    screen into "Chores could not be loaded!".

    `_relax_chore_category` above only fixed chores that already carried the
    flag: it nulled their category. Nothing set the flag for a chore unassigned
    *from birth*, which is precisely what #158 made possible by letting an
    import name nobody. Such a row is owned by no one and up for grabs by no
    one, and the client renders it in no column at all — fetched, parsed, and
    dropped, while the response meta counts it under `None`.

    Deliberately NOT inside `_relax_chore_category`: that is guarded on the old
    `notnull` constraint and is a no-op on any database that has already been
    through it, which is every database this bug can exist in. This runs every
    start-up instead, which is safe because it is idempotent and because the
    invariant it enforces should hold at all times, not once.
    """
    from sqlalchemy import text

    rows = conn.execute(text("PRAGMA table_info(chores)")).fetchall()
    if not rows:                                       # fresh database
        return
    conn.execute(text(
        "UPDATE chores SET up_for_grabs = 1 "
        "WHERE category_id IS NULL AND up_for_grabs = 0"))

    # And `group`/`series`, null for the same reason and from the same rows.
    # `chores.create` sets them from the row's own id and explains why that is
    # not cosmetic: the client's serialiser drops a chore with nulls here, and
    # one bad row fails the *whole list* — the frame shows "Chores could not be
    # loaded!" rather than omitting it. Harmless while those rows were also
    # unflagged and therefore never rendered; the flag backfill above is what
    # makes them reachable, so both have to land together or the fix breaks the
    # screen it was meant to fill.
    conn.execute(text(
        'UPDATE chores SET "group" = CAST(id AS TEXT) WHERE "group" IS NULL'))
    conn.execute(text(
        "UPDATE chores SET series = CAST(id AS TEXT) WHERE series IS NULL"))

    # A routine with no hour is a routine the client cannot file (#185). It is
    # keyed by hour — `RoutineTimePeriodDataModel` is Morning(6)/Afternoon(14)/
    # Evening(20) — so a chore carrying a block name and a null `start_time`
    # goes out flagged as a routine belonging to no period, and is dropped.
    # Only fills the gap: a routine somebody deliberately timed differently
    # keeps its time and lands in the nearest period, which is the client's own
    # rule.
    for block, hour in (("morning", "06:00"),
                        ("afternoon", "14:00"),
                        ("evening", "20:00")):
        conn.execute(
            text("UPDATE chores SET start_time = :hour "
                 "WHERE LOWER(routine_block) = :block AND start_time IS NULL"),
            {"hour": hour, "block": block})


async def reset_engine() -> None:
    """Drop cached engine/sessionmaker — used by tests switching DB URLs."""
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None


async def get_session() -> AsyncIterator[AsyncSession]:
    async with sessionmaker()() as session:
        yield session


def _sign_media_urls(conn) -> None:
    """
    Rewrite `messages.asset_url` into the capability form (#112-adjacent).

    Media URLs used to be `/media/` plus the filename as dropped, which made the
    drop folder's own names the access-control list on an endpoint that takes no
    credentials. They now carry a keyed MAC segment -- see
    `assets.media_path` -- and rows written before that need bringing forward or
    every existing photo 404s the moment the new route ships.

    Idempotent by construction rather than by a guard: `unsign_media` accepts
    both forms and returns the bare name, so re-signing an already-signed row
    produces the identical string and the UPDATE does nothing. That matters
    because this runs on every start-up, like `_heal_chore_invariants`, and for
    the same reason -- the invariant should hold at all times, not once.

    Deliberately touches only rows on our own `asset_base`. An externally hosted
    asset is not ours to sign, and `unsign_media` leaves it alone.
    """
    from sqlalchemy import text
    from . import assets
    from .routers.photos import asset_url_for

    rows = conn.execute(text("PRAGMA table_info(messages)")).fetchall()
    if not rows:                                       # fresh database
        return
    have = {r[1] for r in rows}
    if "asset_url" not in have:
        return

    changed = 0
    for mid, url in conn.execute(
            text("SELECT id, asset_url FROM messages "
                 "WHERE asset_url IS NOT NULL AND asset_url != ''")).fetchall():
        # Only our own media. `relative()` returns the URL unchanged when it is
        # not on `asset_base`, so an external one never reaches `media_path`.
        if "/media/" not in url:
            continue
        name = assets.unsign_media(url)
        if not name:
            continue
        fresh = asset_url_for(name)
        if fresh != url:
            conn.execute(text("UPDATE messages SET asset_url = :u WHERE id = :i"),
                         {"u": fresh, "i": mid})
            changed += 1
    if changed:
        log.info("media: signed %d asset URL(s)", changed)
