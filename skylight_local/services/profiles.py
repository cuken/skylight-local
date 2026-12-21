"""
Profiles — `Category` rows, the spine of the data model.

Events, chores, rewards and every star balance hang off `category_id`, which is
what makes deletion the interesting operation here and the reason this is the
first domain to be extracted.

Surfaces on top of this: `routers/categories.py` (`/hq`, the device) and
`webapi/profiles.py` (`/api/v1`, the browser). Neither should reimplement
anything below.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import (Category, Chore, EventCategory, Frame, Reward,
                      RewardPoint, SourceCalendar)


class ProfileNotFound(LookupError):
    """No such profile in this household. Adapters turn this into a 404."""


class NotYourProfile(PermissionError):
    """
    The profile belongs to another account.

    Ownership is checked *before* role: a parent is not entitled to administer
    a person, only a household. What hangs off a profile — and shortly, that
    person's connected Google or iCloud credentials — is theirs.
    """

    def __init__(self, label: str, owner: str) -> None:
        super().__init__(f"{label} belongs to {owner}")
        self.label = label
        self.owner = owner


class UsernameAlreadyLinked(ValueError):
    """Another profile in this household already claims that account."""

    def __init__(self, username: str, profile_label: str) -> None:
        super().__init__(f"{username} is already linked to {profile_label}")
        self.username = username
        self.profile_label = profile_label


class ProfileInUse(ValueError):
    """Deletion would orphan rows and no reassignment target was given."""

    def __init__(self, dependents: "Dependents") -> None:
        super().__init__(str(dependents))
        self.dependents = dependents


@dataclass(frozen=True)
class Dependents:
    """What else points at a profile. Every one of these is a real foreign key."""
    events: int = 0
    chores: int = 0
    rewards: int = 0
    ledger: int = 0
    source_calendars: int = 0
    frames: int = 0

    @property
    def total(self) -> int:
        return (self.events + self.chores + self.rewards + self.ledger
                + self.source_calendars + self.frames)

    def __str__(self) -> str:
        parts = [f"{n} {name}" for name, n in (
            ("events", self.events), ("chores", self.chores),
            ("rewards", self.rewards), ("ledger entries", self.ledger),
            ("calendar sources", self.source_calendars), ("frames", self.frames),
        ) if n]
        return ", ".join(parts) or "nothing"


async def _owned(session: AsyncSession, household_id: int,
                 profile_id: int) -> Category:
    row = await session.get(Category, profile_id)
    if row is None or row.household_id != household_id:
        raise ProfileNotFound(profile_id)
    return row


async def list_profiles(session: AsyncSession,
                        household_id: int) -> list[Category]:
    return list((await session.execute(
        select(Category)
        .where(Category.household_id == household_id)
        .order_by(Category.position, Category.id)
    )).scalars().all())


async def get_profile(session: AsyncSession, household_id: int,
                      profile_id: int) -> Category:
    return await _owned(session, household_id, profile_id)


async def next_position(session: AsyncSession, household_id: int) -> int:
    return (await session.execute(
        select(func.coalesce(func.max(Category.position), -1) + 1)
        .where(Category.household_id == household_id)
    )).scalar_one()


async def create_profile(session: AsyncSession, household_id: int, *,
                         label: str, color: str = "#6E9BE0",
                         selected_for_chore_chart: bool = True,
                         linked_to_profile: bool = True,
                         position: Optional[int] = None,
                         avatar_url: Optional[str] = None) -> Category:
    row = Category(
        household_id=household_id,
        label=label.strip(),
        color=color,
        selected_for_chore_chart=selected_for_chore_chart,
        linked_to_profile=linked_to_profile,
        position=(await next_position(session, household_id)
                  if position is None else position),
        avatar_url=avatar_url,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


#: Everything an adapter is allowed to change. Kept here so both surfaces agree
#: on what is writable rather than each keeping its own tuple.
WRITABLE = ("label", "color", "selected_for_chore_chart", "linked_to_profile",
            "position", "avatar_url", "web_username")


def normalise_username(value: Optional[str]) -> Optional[str]:
    """Blank means unlinked. Case is not significant in a username."""
    cleaned = (value or "").strip().lower()
    return cleaned or None


async def profile_for_username(session: AsyncSession, household_id: int,
                               username: Optional[str]) -> Optional[Category]:
    """Which profile *is* this account, if any."""
    cleaned = normalise_username(username)
    if cleaned is None:
        return None
    return (await session.execute(
        select(Category).where(Category.household_id == household_id,
                               func.lower(Category.web_username) == cleaned)
    )).scalars().first()


async def update_profile(session: AsyncSession, household_id: int,
                         profile_id: int, changes: dict) -> Category:
    row = await _owned(session, household_id, profile_id)

    if "web_username" in changes:
        changes = dict(changes)
        changes["web_username"] = normalise_username(changes["web_username"])
        # One account is one person. Letting two profiles claim the same
        # username would make "which profile am I" ambiguous, and the answer
        # would depend on row order.
        clash = await profile_for_username(session, household_id,
                                           changes["web_username"])
        if clash is not None and clash.id != row.id:
            raise UsernameAlreadyLinked(changes["web_username"], clash.label)

    for field in WRITABLE:
        if field in changes:
            setattr(row, field, changes[field])
    await session.commit()
    await session.refresh(row)
    return row


async def reorder_profiles(session: AsyncSession, household_id: int,
                           ordered_ids: list[int]) -> list[Category]:
    """
    Apply an explicit order. Ids not listed keep their relative place after the
    ones that are, so a partial reorder cannot silently shuffle the rest.
    """
    rows = {c.id: c for c in await list_profiles(session, household_id)}
    unknown = [i for i in ordered_ids if i not in rows]
    if unknown:
        raise ProfileNotFound(unknown[0])

    position = 0
    for pid in ordered_ids:
        rows[pid].position = position
        position += 1
    for pid, row in rows.items():
        if pid not in ordered_ids:
            row.position = position
            position += 1
    await session.commit()
    return await list_profiles(session, household_id)


async def dependents_of(session: AsyncSession, household_id: int,
                        profile_id: int) -> Dependents:
    async def count(model, column) -> int:
        return (await session.execute(
            select(func.count()).select_from(model).where(column == profile_id)
        )).scalar_one()

    return Dependents(
        events=await count(EventCategory, EventCategory.category_id),
        chores=await count(Chore, Chore.category_id),
        rewards=await count(Reward, Reward.category_id),
        ledger=await count(RewardPoint, RewardPoint.category_id),
        source_calendars=await count(SourceCalendar, SourceCalendar.category_id),
        # `Frame.category_id` is a plain Integer with no foreign key, so nothing
        # in the database protects it -- which is precisely why it is counted.
        frames=(await session.execute(
            select(func.count()).select_from(Frame)
            .where(Frame.household_id == household_id,
                   Frame.category_id == profile_id)
        )).scalar_one(),
    )


class LedgerNeedsAnOwner(ValueError):
    """Unassigning was asked for, but star history cannot belong to nobody."""

    def __init__(self, dependents: "Dependents") -> None:
        super().__init__(
            f"{dependents.ledger} ledger entries cannot be unassigned — "
            "star history has to belong to somebody. Reassign instead.")
        self.dependents = dependents


async def delete_profile(session: AsyncSession, household_id: int,
                         profile_id: int, *,
                         reassign_to: Optional[int] = None,
                         unassign: bool = False) -> Dependents:
    """
    Delete a profile, moving everything that referenced it to `reassign_to`.

    Or, with `unassign=True`, leaving it owned by nobody instead (#191).

    Reassignment is the right answer for "Casey has left, give her chores to
    Riley". It is the wrong one for a profile that was never a person: a
    "Family" bucket's 337 calendar events are the household's, and forcing them
    onto Jordan to be rid of the bucket makes the calendar wrong in order to make
    the profile list right. Since #158 a chore may already belong to nobody, so
    the model for this exists — this extends it to the rest.

    **Except the ledger.** `RewardPoint.category_id` is the one column here
    that is NOT NULL, and that is the guarantee this function's original
    refusal was protecting: dropping star history quietly rewrites somebody's
    balance. So unassigning refuses when there is a ledger, and says so, rather
    than deleting rows to satisfy the request.

    Six tables point at `categories.id`. `/hq` historically reassigned only
    `event_categories` and then deleted the row, which left chores, rewards,
    ledger entries and calendar sources dangling — including a profile's entire
    star history, silently. `Chore.category_id` and `RewardPoint.category_id`
    are non-nullable, so those rows were not merely orphaned but unreadable.

    So: if anything at all still points at the profile, a target is required.
    Reassignment moves the lot, which is what "reassign" means — a profile's
    stars becoming someone else's is a visible, deliberate outcome, whereas
    dropping the ledger would quietly rewrite a balance.

    Returns what was moved, so an adapter can report it.
    """
    row = await _owned(session, household_id, profile_id)
    dependents = await dependents_of(session, household_id, profile_id)

    if dependents.total and unassign:
        if dependents.ledger:
            raise LedgerNeedsAnOwner(dependents)

        # The join carries the assignment, so unassigning is deleting the row.
        # The event itself survives and keeps whichever other profiles it had —
        # an event with no links is simply an event nobody is named on.
        for link in (await session.execute(
            select(EventCategory).where(EventCategory.category_id == profile_id)
        )).scalars().all():
            await session.delete(link)

        # Every one of these is nullable, and null already means "nobody" on
        # each: a chore reads as Up For Grabs (#158), a calendar source as
        # household-wide, a frame as belonging to no particular person.
        for model, column in ((Chore, Chore.category_id),
                              (Reward, Reward.category_id),
                              (SourceCalendar, SourceCalendar.category_id)):
            for dependent in (await session.execute(
                select(model).where(column == profile_id)
            )).scalars().all():
                dependent.category_id = None
                if model is Chore:
                    # Keep the flag agreeing with the column (#180), or the
                    # chore goes out owned by nobody and up for grabs by
                    # nobody, and the frame renders it in no column at all.
                    dependent.up_for_grabs = True

        for frame in (await session.execute(
            select(Frame).where(Frame.household_id == household_id,
                                Frame.category_id == profile_id)
        )).scalars().all():
            frame.category_id = None

        await session.flush()

    elif dependents.total:
        if reassign_to is None:
            raise ProfileInUse(dependents)
        target = await _owned(session, household_id, reassign_to)
        if target.id == row.id:
            raise ProfileInUse(dependents)

        # Events are multi-profile and `event_categories` is unique on
        # (event_id, category_id), so an event assigned to *both* the doomed
        # profile and the target cannot simply be repointed -- that collides.
        # Drop the row instead; the event keeps the target it already had.
        already = {e for (e,) in (await session.execute(
            select(EventCategory.event_id)
            .where(EventCategory.category_id == target.id)
        )).all()}
        for link in (await session.execute(
            select(EventCategory).where(EventCategory.category_id == profile_id)
        )).scalars().all():
            if link.event_id in already:
                await session.delete(link)
            else:
                link.category_id = target.id

        for model, column in ((Chore, Chore.category_id),
                              (Reward, Reward.category_id),
                              (RewardPoint, RewardPoint.category_id),
                              (SourceCalendar, SourceCalendar.category_id)):
            for dependent in (await session.execute(
                select(model).where(column == profile_id)
            )).scalars().all():
                dependent.category_id = target.id

        for frame in (await session.execute(
            select(Frame).where(Frame.household_id == household_id,
                                Frame.category_id == profile_id)
        )).scalars().all():
            frame.category_id = target.id

        await session.flush()

    # Any external calendar account this profile owned goes with it: revoked
    # upstream, credentials dropped, imported events removed.
    #
    # Not reassignment, deliberately — a refresh token is a standing grant to
    # *that person's* calendar, and handing it to whoever inherits the chores is
    # not a transfer anyone consented to. Leaving it instead would strand a
    # credential nobody can administer: `calendar_accounts.may_manage` refuses an
    # account whose owner is not the caller, and once the owning profile is gone
    # that is everyone, permanently, while the scheduler keeps presenting it to
    # Google.
    from ..models import CalendarAccount
    from . import calendar_accounts as accounts_svc

    for account in (await session.execute(
        select(CalendarAccount).where(
            CalendarAccount.household_id == household_id,
            CalendarAccount.owner_profile_id == profile_id)
    )).scalars().all():
        await accounts_svc.disconnect(session, account)

    await session.delete(row)
    await session.commit()
    return dependents


# ---------------------------------------------------------------------------
# ownership
# ---------------------------------------------------------------------------

def may_manage(principal, profile: Category) -> bool:
    """
    May this principal change this profile?

    Three cases, in order:

    1. **It is theirs.** Always allowed, whatever their role — a member can
       edit their own name, colour and picture without needing a parent.
    2. **Nobody has claimed it.** A profile with no linked account belongs to
       the household, so managing it is an ordinary household-management right.
       This is how a parent maintains the children's profiles.
    3. **It is somebody else's.** Refused, *including for parents*. Only the
       break-glass override crosses this line, and that credential already has
       the whole household by definition.

    The rule this encodes: being a parent is authority over a household, not
    over a person. It matters most for what is coming next — a linked profile
    will hold that person's external calendar credentials, and "we are married"
    is not the same statement as "the software cannot tell us apart".
    """
    from ..webauth import CAP_MANAGE_ANY_PROFILE, CAP_MANAGE_HOUSEHOLD

    if principal.owns(profile.id):
        return True
    if principal.may(CAP_MANAGE_ANY_PROFILE):
        return True
    if profile.web_username:
        return False                     # somebody else's
    return principal.may(CAP_MANAGE_HOUSEHOLD)


def assert_may_manage(principal, profile: Category) -> None:
    if not may_manage(principal, profile):
        raise NotYourProfile(profile.label, profile.web_username or "someone else")


def may_relink(principal, profile: Category) -> bool:
    """
    May this principal change which account a profile belongs to?

    Stricter than `may_manage`, because relinking is how ownership would
    otherwise be *taken*: a parent who can point Casey's profile at their own
    account has just acquired everything attached to it. So an already-claimed
    profile can only be relinked by its owner (to hand it over, or to let it
    go), or by the break-glass override.

    **This currently denies nothing that `may_manage` allows** — anyone who
    reaches a claimed profile at all already owns it or holds the override.
    Kept anyway, as the check that has to be revisited deliberately if
    `may_manage` is ever loosened: taking a profile is a strictly bigger act
    than editing one, and the two should not share a single condition by
    accident.
    """
    from ..webauth import CAP_MANAGE_ANY_PROFILE, CAP_MANAGE_HOUSEHOLD

    if principal.may(CAP_MANAGE_ANY_PROFILE):
        return True
    if profile.web_username:
        return principal.owns(profile.id)
    return principal.may(CAP_MANAGE_HOUSEHOLD)
