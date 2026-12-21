"""
The one migration in this repo that rewrites a table rather than adding to it.

`chores.category_id` was NOT NULL, and SQLite cannot drop a constraint in
place — so making a chore ownerless (#158) means rebuilding the table and
copying every row across. That is the only operation here that can *lose*
somebody's data, so it is tested against a database built the old way rather
than against `create_all`, which would never produce the old shape.

The legacy DDL below is the real one, taken from the schema as it shipped.
"""
from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy.dialects import sqlite

from skylight_local import db as dbmod
from skylight_local.config import settings

def legacy_chores_ddl() -> str:
    """
    The `chores` table as it was: today's columns, with the old constraint.

    Generated from the model rather than pasted, so it cannot drift. A frozen
    copy would keep passing while the real table grew columns the rebuild then
    failed to carry across — and the failure would land on somebody's database
    at start-up, not here. The only edit is the one thing #158 changes.
    """
    from sqlalchemy.schema import CreateIndex, CreateTable

    from skylight_local.models import Base

    table = Base.metadata.tables["chores"]
    ddl = str(CreateTable(table).compile(dialect=sqlite.dialect()))
    assert "category_id INTEGER" in ddl
    ddl = ddl.replace("category_id INTEGER", "category_id INTEGER NOT NULL", 1)

    # **With its indexes.** `CreateTable` emits only the table, and a fixture
    # without indexes cannot reproduce the failure that actually happened: an
    # index keeps its name when its table is renamed, so creating the new table
    # collides with the old one's. Missing these is why this file passed while
    # production would not start (2026-08-12).
    indexes = "".join(
        f"{CreateIndex(i).compile(dialect=sqlite.dialect())};\n"
        for i in table.indexes)
    assert indexes.strip(), "chores has no indexes — has the model changed?"
    return f"{ddl};\n{indexes}"


def seed(raw: sqlite3.Connection) -> None:
    """
    Two chores: one owned, one flagged Up For Grabs *and* owned — the
    contradiction the issue is about.

    Columns are filled by introspection rather than by name. Several are NOT
    NULL with a Python-side default, which SQLAlchemy applies on insert and raw
    SQL does not, and listing them here by hand would be a second copy of the
    schema to keep in step.
    """
    info = raw.execute("PRAGMA table_info(chores)").fetchall()
    blank = {"INTEGER": 0, "BOOLEAN": 0, "VARCHAR": "", "TEXT": "",
             "DATETIME": "2026-08-01 00:00:00", "FLOAT": 0.0}

    for row in ({"id": 1, "category_id": 7, "summary": "Sam's bins",
                 "up_for_grabs": 0, "position": 1, "group": "1", "series": "1"},
                {"id": 2, "category_id": 7, "summary": "Anyone?",
                 "up_for_grabs": 1, "position": 2, "group": "2", "series": "2"}):
        values = {}
        for _, name, kind, notnull, default, _pk in info:
            if name in row:
                values[name] = row[name]
            elif name == "household_id":
                values[name] = 1
            elif notnull and default is None:
                base = kind.split("(")[0].upper()
                values[name] = blank.get(base, "")
        columns = ", ".join(f'"{c}"' for c in values)
        marks = ", ".join("?" for _ in values)
        raw.execute(f"INSERT INTO chores ({columns}) VALUES ({marks})",
                    list(values.values()))


@pytest.fixture
async def legacy_db(tmp_path):
    """A database as it existed before #158, then opened by the app."""
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as raw:
        raw.executescript(legacy_chores_ddl())   # other tables: create_all
        seed(raw)

    url = f"sqlite+aiosqlite:///{path}"
    previous = settings.database_url
    settings.database_url = url
    await dbmod.reset_engine()
    await dbmod.init_db()
    await dbmod.reset_engine()          # close before reading the file directly
    yield path
    settings.database_url = previous
    await dbmod.reset_engine()


def rows(path, sql):
    with sqlite3.connect(path) as raw:
        return raw.execute(sql).fetchall()


async def test_the_column_becomes_nullable(legacy_db):
    info = rows(legacy_db, "PRAGMA table_info(chores)")
    category = next(r for r in info if r[1] == "category_id")
    assert category[3] == 0, "category_id is still NOT NULL"


async def test_every_chore_survives_the_rebuild(legacy_db):
    """A table rebuild that drops a row is worse than the bug it fixes."""
    assert rows(legacy_db, "SELECT count(*) FROM chores")[0][0] == 2
    kept = rows(legacy_db,
                "SELECT summary, position, \"group\", series FROM chores "
                "WHERE id = 1")
    assert kept == [("Sam's bins", 1, "1", "1")]


async def test_an_owned_chore_keeps_its_owner(legacy_db):
    assert rows(legacy_db,
                "SELECT category_id FROM chores WHERE id = 1") == [(7,)]


async def test_the_contradictory_row_is_settled(legacy_db):
    """
    Flagged Up For Grabs *and* assigned. The service already refused to count
    it as anybody's work, so the assignment was a fiction; now that null can be
    said, it is said.
    """
    assert rows(legacy_db,
                "SELECT category_id FROM chores WHERE id = 2") == [(None,)]


async def test_the_scratch_table_is_gone(legacy_db):
    names = [r[0] for r in rows(
        legacy_db, "SELECT name FROM sqlite_master WHERE type = 'table'")]
    assert "chores_pre158" not in names
    assert "chores" in names


async def test_running_again_changes_nothing(legacy_db):
    """
    Every start-up calls this. It has to notice the work is already done —
    a rebuild that ran twice would be a rebuild that could truncate.
    """
    before = rows(legacy_db, "SELECT id, category_id, summary FROM chores")

    settings.database_url = f"sqlite+aiosqlite:///{legacy_db}"
    await dbmod.reset_engine()
    await dbmod.init_db()
    await dbmod.reset_engine()

    assert rows(legacy_db, "SELECT id, category_id, summary FROM chores") == before


async def test_the_indexes_come_back(legacy_db):
    """
    The rebuild drops the old table's indexes to free their names. If it then
    failed to recreate them, every chore query would quietly table-scan — and
    nothing else in the suite would notice.
    """
    from skylight_local.models import Base

    present = {r[0] for r in rows(
        legacy_db,
        "SELECT name FROM sqlite_master WHERE type = 'index' "
        "AND tbl_name = 'chores'")}
    expected = {i.name for i in Base.metadata.tables["chores"].indexes}
    assert expected and expected <= present


async def test_no_index_is_left_pointing_at_the_scratch_table(legacy_db):
    orphans = rows(legacy_db,
                   "SELECT name FROM sqlite_master WHERE type = 'index' "
                   "AND tbl_name = 'chores_pre158'")
    assert orphans == []


# --------------------------------------------------------------------------- #
# #180 — the same invariant, in the direction #158 never backfilled
# --------------------------------------------------------------------------- #

@pytest.fixture
async def post158_db(tmp_path):
    """
    A database already past #158, carrying a chore that is unowned but unflagged.

    Built with `create_all` rather than the legacy DDL on purpose: this is the
    shape every real database is in by now, which is exactly why the #158
    rebuild cannot fix it — that one is guarded on the old NOT NULL and is a
    no-op here.
    """
    path = tmp_path / "post158.db"
    previous = settings.database_url
    settings.database_url = f"sqlite+aiosqlite:///{path}"
    await dbmod.reset_engine()
    await dbmod.init_db()                 # today's schema
    await dbmod.reset_engine()

    blank = {"INTEGER": 0, "BOOLEAN": 0, "VARCHAR": "", "TEXT": "",
             "DATETIME": "2026-08-01 00:00:00", "FLOAT": 0.0}
    with sqlite3.connect(path) as raw:
        info = raw.execute("PRAGMA table_info(chores)").fetchall()
        # Row 1 is what `magic_import` produced: no owner, no flag, and no
        # group/series either, because it built the row directly instead of
        # going through `chores.create`.
        for row in ({"id": 1, "category_id": None, "summary": "Nobody's job",
                     "up_for_grabs": 0, "position": 1, "group": None,
                     "series": None},
                    {"id": 2, "category_id": 7, "summary": "Sam's bins",
                     "up_for_grabs": 0, "position": 2, "group": "2", "series": "2"},
                    # #185: a routine with no hour, and one deliberately timed.
                    {"id": 3, "category_id": 7, "summary": "Dishwasher",
                     "up_for_grabs": 0, "position": 3, "group": "3", "series": "3",
                     "routine_block": "morning", "start_time": None},
                    {"id": 4, "category_id": 7, "summary": "Late dishes",
                     "up_for_grabs": 0, "position": 4, "group": "4", "series": "4",
                     "routine_block": "evening", "start_time": "21:30"}):
            values = {}
            for _, name, kind, notnull, default, _pk in info:
                if name in row:
                    values[name] = row[name]
                elif name == "household_id":
                    values[name] = 1
                elif notnull and default is None:
                    values[name] = blank.get(kind.split("(")[0].upper(), "")
            columns = ", ".join(f'"{c}"' for c in values)
            marks = ", ".join("?" for _ in values)
            raw.execute(f"INSERT INTO chores ({columns}) VALUES ({marks})",
                        list(values.values()))

    await dbmod.reset_engine()
    await dbmod.init_db()                 # the start-up that should heal it
    await dbmod.reset_engine()
    yield path
    settings.database_url = previous
    await dbmod.reset_engine()


async def test_an_unowned_chore_is_flagged_up_for_grabs(post158_db):
    """
    Owned by nobody and up for grabs by nobody is not a state the client can
    render: it belongs to no profile column and not to Up For Grabs either, so
    it is fetched, parsed and dropped. Two real chores off a school flyer were
    invisible on the frame this way.
    """
    assert rows(post158_db,
                "SELECT up_for_grabs FROM chores WHERE id = 1") == [(1,)]


async def test_an_owned_chore_is_not_annexed(post158_db):
    """The backfill keys off a null category, so somebody's work stays theirs."""
    assert rows(post158_db,
                "SELECT category_id, up_for_grabs FROM chores WHERE id = 2") \
        == [(7, 0)]


async def test_a_null_group_is_healed(post158_db):
    """
    One row with a null `group`/`series` fails the client's serialiser for the
    entire list — the frame says "Chores could not be loaded!" rather than
    skipping it. Backfilling the up-for-grabs flag without this makes an empty
    Tasks screen into a broken one, so the two must land together.
    """
    assert rows(post158_db,
                'SELECT "group", series FROM chores WHERE id = 1') == [("1", "1")]


async def test_a_routine_with_no_hour_is_given_one(post158_db):
    """
    #185. Routines are keyed by hour — Morning(6)/Afternoon(14)/Evening(20) —
    so a block name with a null `start_time` is a routine belonging to no
    period, which the client drops.
    """
    assert rows(post158_db,
                "SELECT start_time FROM chores WHERE id = 3") == [("06:00",)]


async def test_a_deliberate_routine_time_is_left_alone(post158_db):
    """Only the gap is filled; a time somebody chose lands in the nearest period."""
    assert rows(post158_db,
                "SELECT start_time FROM chores WHERE id = 4") == [("21:30",)]
