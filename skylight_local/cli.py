"""
Admin CLI.

    python -m skylight_local.cli init-household "Home" [Area/City]
    python -m skylight_local.cli seed [household_id]
    python -m skylight_local.cli new-code
    python -m skylight_local.cli frames
    python -m skylight_local.cli remove-frame <id> [--force]
"""
from __future__ import annotations

import asyncio
import datetime as dt
import secrets
import sys

from sqlalchemy import select

from .db import init_db, sessionmaker
from .seed import seed_household
from .models import (ActivationCode, DeviceAuthorization, Frame, Household,
                     StatusReport)


async def init_household(name: str = "Home", tz: str | None = None) -> None:
    """`tz` is an IANA zone; it defaults to `SKYLIGHT_TIMEZONE`."""
    if not tz:
        from .config import settings
        tz = settings.local_timezone
    await init_db()
    async with sessionmaker()() as s:
        hh = Household(name=name, timezone=tz)
        s.add(hh)
        await s.commit()
        await s.refresh(hh)
        # This was imported and never called, so every new household came up
        # empty -- no lists, no meal categories, no recipes -- and the device
        # rendered blank Lists and Meals tabs with no way to create the first
        # item. That is precisely what `seed.py` exists to prevent.
        counts = await seed_household(s, hh.id)
        print(f"household {hh.id}: {hh.name} ({hh.timezone})")
        print(f"seeded: {counts}")


async def seed(household_id: int | None = None) -> None:
    """
    (Re-)seed defaults into an existing household.

    Seeding is idempotent and only ever adds what is missing, so this is safe to
    run against a live install — which is the point. Defaults added after a
    household was created (the curated Recipe Box, say) would otherwise never
    reach it, because `init-household` only runs once.
    """
    await init_db()
    async with sessionmaker()() as s:
        if household_id is None:
            hh = (await s.execute(
                select(Household).order_by(Household.id))).scalars().first()
            if hh is None:
                print("no household — run init-household first", file=sys.stderr)
                raise SystemExit(1)
            household_id = hh.id
        counts = await seed_household(s, household_id)
        print(f"household {household_id} seeded: {counts}")


async def new_code(hours: int = 24) -> None:
    await init_db()
    async with sessionmaker()() as s:
        hh = (await s.execute(select(Household).order_by(Household.id))).scalars().first()
        if hh is None:
            print("no household — run init-household first", file=sys.stderr)
            raise SystemExit(1)
        code = f"{secrets.randbelow(900000) + 100000}"
        s.add(ActivationCode(
            code=code, household_id=hh.id,
            expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)))
        await s.commit()
        print(f"activation code: {code}  (valid {hours}h, household {hh.id})")


async def list_frames() -> None:
    """
    Every device, with the two things that tell a live one from a dead binding.

    `released` is shown because it is stored, but it is **not** the age signal it
    looks like: the client sends `release` for the binding it is taking *up*, so
    live devices tend to read `released` and abandoned ones `active` (#80). Last
    seen and a live sign-in are the columns to trust.
    """
    await init_db()
    async with sessionmaker()() as s:
        rows = (await s.execute(select(Frame).order_by(Frame.id))).scalars().all()
        if not rows:
            print("(no frames bound)")
            return
        print(f"{'id':>4}  {'name':<28} {'flag':<9} {'last seen':<20} signed-in")
        for f in rows:
            state = "released" if f.released else "active"
            seen = f.last_seen_at.isoformat(timespec="seconds") if f.last_seen_at \
                else "never"
            live = (await s.execute(
                select(DeviceAuthorization)
                .where(DeviceAuthorization.frame_id == f.id,
                       DeviceAuthorization.access_token.isnot(None))
            )).scalars().first()
            print(f"{f.id:>4}  {f.name:<28} {state:<9} {seen:<20} "
                  f"{'yes' if live else 'no'}")


async def remove_frame(frame_id: int, force: bool = False) -> None:
    """
    Delete a device and everything hanging off it.

    The CLI half of `DELETE /api/v1/frames/{id}`, and the reason this issue was
    filed: clearing five dead bindings previously meant a hand-written DELETE
    against the live database.
    """
    await init_db()
    async with sessionmaker()() as s:
        frame = await s.get(Frame, frame_id)
        if frame is None:
            print(f"no such frame: {frame_id}", file=sys.stderr)
            raise SystemExit(1)

        grants = (await s.execute(
            select(DeviceAuthorization)
            .where(DeviceAuthorization.frame_id == frame.id))).scalars().all()
        live = [g for g in grants if g.access_token]
        if live and not force:
            hardware = f" ({live[0].hardware})" if live[0].hardware else ""
            print(f"{frame.name} is still signed in on a device{hardware}; "
                  f"deleting it signs that device out. Re-run with --force if "
                  f"that is what you want.", file=sys.stderr)
            raise SystemExit(1)

        for grant in grants:
            await s.delete(grant)
        for report in (await s.execute(
            select(StatusReport)
            .where(StatusReport.frame_id == frame.id))).scalars().all():
            await s.delete(report)
        name = frame.name
        await s.delete(frame)
        await s.commit()
        print(f"removed frame {frame_id}: {name}")


def main() -> None:
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        raise SystemExit(2)
    cmd, rest = args[0], args[1:]
    if cmd == "init-household":
        asyncio.run(init_household(*rest))
    elif cmd == "seed":
        asyncio.run(seed(*(int(x) for x in rest)))
    elif cmd == "new-code":
        asyncio.run(new_code(*(int(x) for x in rest)))
    elif cmd == "frames":
        asyncio.run(list_frames())
    elif cmd == "remove-frame":
        force = "--force" in rest
        ids = [x for x in rest if x != "--force"]
        if len(ids) != 1:
            print("usage: remove-frame <id> [--force]", file=sys.stderr)
            raise SystemExit(2)
        asyncio.run(remove_frame(int(ids[0]), force))
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
