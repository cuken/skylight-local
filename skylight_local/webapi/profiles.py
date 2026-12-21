"""
Profiles on the web API.

The `/hq` side of this exists but only a device holding a frame token can reach
it, which is why "there is no way to add a profile" was true. Rules live in
`services.profiles`; this adds what a browser needs on top — real validation and
an avatar upload, neither of which the device surface can safely acquire.
"""
from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from .. import assets, avatar_catalog
from ..config import settings
from ..db import get_session
from ..models import Category, Household
from ..services import profiles as svc
from ..webauth import (CAP_MANAGE_HOUSEHOLD, WebError, WebPrincipal,
                       current_household, requires)


def _forbidden(exc: svc.NotYourProfile) -> WebError:
    return WebError(403, f"{exc.label} belongs to {exc.owner}. A profile "
                         f"linked to an account can only be managed by that "
                         f"account.", code="not_your_profile")


async def _manageable(session: AsyncSession, principal: WebPrincipal,
                      profile_id: int):
    """Fetch a profile the principal is entitled to change, or raise."""
    try:
        row = await svc.get_profile(session, principal.household_id, profile_id)
    except svc.ProfileNotFound as exc:
        raise _not_found(exc)
    try:
        svc.assert_may_manage(principal, row)
    except svc.NotYourProfile as exc:
        raise _forbidden(exc)
    return row

router = APIRouter(prefix="/api/v1", tags=["profiles"])

#: One saturated hex per profile. The UI renders chips at low alpha and rings at
#: full strength, both derived from this — so a pre-lightened pastel stored here
#: would wash out twice. See the UI notes on the design issue.
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")

#: Sniffed, not trusted from the filename. `/avatars` is served unauthenticated,
#: so "whatever the browser posted" is not an acceptable answer.
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)


def _sniff(head: bytes) -> Optional[str]:
    for magic, suffix in _MAGIC:
        if head.startswith(magic):
            return suffix
    # WEBP is "RIFF" + 4 size bytes + "WEBP".
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return None


# ---------------------------------------------------------------------------
# response models (#87)
# ---------------------------------------------------------------------------

class ProfileOut(BaseModel):
    id: int
    label: str
    color: str
    position: int
    #: Relative, because the browser is on whatever host serves the app.
    avatar_url: Optional[str]
    selected_for_chore_chart: bool
    linked_to_profile: bool
    #: Which web account this person is. Null for the many profiles that are
    #: family members rather than users.
    web_username: Optional[str]


class ReassignedOut(BaseModel):
    events: int
    chores: int
    rewards: int
    ledger: int


class ProfileDeletedOut(BaseModel):
    deleted: int
    reassigned: ReassignedOut


def profile_json(row: Category) -> dict:
    return {
        "id": row.id,
        "label": row.label,
        "color": row.color,
        "position": row.position,
        # Relative: the browser is on whatever host serves the app, not on
        # `asset_base`. See `assets.py`.
        "avatar_url": assets.relative(row.avatar_url),
        "selected_for_chore_chart": row.selected_for_chore_chart,
        "linked_to_profile": row.linked_to_profile,
        # Which web account is this person. Null for the many
        # profiles that are family members and not users.
        "web_username": row.web_username,
    }


class ProfileCreate(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    color: str = "#6E9BE0"
    selected_for_chore_chart: bool = True
    linked_to_profile: bool = True


class ProfileUpdate(BaseModel):
    label: Optional[str] = Field(default=None, min_length=1, max_length=80)
    color: Optional[str] = None
    selected_for_chore_chart: Optional[bool] = None
    linked_to_profile: Optional[bool] = None
    position: Optional[int] = None
    #: Empty string unlinks; omitted leaves the link alone.
    web_username: Optional[str] = Field(default=None, max_length=160)


class Reorder(BaseModel):
    ids: list[int]


class AvatarOut(BaseModel):
    """One choice in the picker."""
    name: str
    label: str
    kind: str
    #: Relative, like every other URL the browser is handed. The `small` size
    #: is what a picker grid wants; `original` is what gets stored.
    urls: dict[str, str]


class AvatarChoice(BaseModel):
    #: A catalogue name (`raccoon`, `comet`). Not a URL — accepting one of
    #: those would let a profile point at any host on the internet, which is
    #: exactly what serving these locally is meant to avoid.
    name: str = Field(min_length=1, max_length=64)


def _check_colour(colour: Optional[str]) -> None:
    if colour is not None and not HEX.match(colour):
        raise WebError(422, "Colour must be #RRGGBB.", field="color")


def _not_found(exc: svc.ProfileNotFound) -> WebError:
    return WebError(404, f"No such profile: {exc.args[0]}.")


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------

@router.get("/profiles", response_model=list[ProfileOut])
async def list_profiles(principal: WebPrincipal = Depends(current_household),
                        session: AsyncSession = Depends(get_session)) -> list[dict]:
    return [profile_json(p) for p in
            await svc.list_profiles(session, principal.household_id)]


@router.get("/profiles/{profile_id}", response_model=ProfileOut)
async def get_profile(profile_id: int,
                      principal: WebPrincipal = Depends(current_household),
                      session: AsyncSession = Depends(get_session)) -> dict:
    try:
        return profile_json(
            await svc.get_profile(session, principal.household_id, profile_id))
    except svc.ProfileNotFound as exc:
        raise _not_found(exc)


# ---------------------------------------------------------------------------
# write — parent-only, per the capability matrix
# ---------------------------------------------------------------------------

@router.post("/profiles", status_code=201, response_model=ProfileOut)
async def create_profile(body: ProfileCreate,
                         principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
                         session: AsyncSession = Depends(get_session)) -> dict:
    _check_colour(body.color)
    if not body.label.strip():
        raise WebError(422, "Label is required.", field="label")
    return profile_json(await svc.create_profile(
        session, principal.household_id,
        label=body.label, color=body.color,
        selected_for_chore_chart=body.selected_for_chore_chart,
        linked_to_profile=body.linked_to_profile))


@router.patch("/profiles/{profile_id}", response_model=ProfileOut)
async def update_profile(profile_id: int, body: ProfileUpdate,
                         principal: WebPrincipal = Depends(current_household),
                         session: AsyncSession = Depends(get_session)) -> dict:
    """
    Edit a profile.

    **Not** gated on `manage_household`: your own profile is yours to edit
    whatever your role, and somebody else's is not yours to edit whatever your
    role. See `services.profiles.may_manage`.
    """
    row = await _manageable(session, principal, profile_id)
    _check_colour(body.color)
    # `exclude_none` would make unlinking impossible, so the link is read from
    # the unfiltered dump: present-and-empty means unlink.
    raw = body.model_dump(exclude_unset=True)
    changes = {k: v for k, v in raw.items() if v is not None}
    if "web_username" in raw:
        changes["web_username"] = raw["web_username"]
    if "label" in changes and not changes["label"].strip():
        raise WebError(422, "Label is required.", field="label")

    # Relinking is how ownership would otherwise be taken, so it is stricter
    # than editing: an already-claimed profile can only be relinked by its
    # owner.
    if "web_username" in changes and not svc.may_relink(principal, row):
        raise WebError(403, f"{row.label} is linked to {row.web_username}. "
                            f"Only that account can change or remove the link.",
                       code="not_your_profile", field="web_username")

    try:
        return profile_json(await svc.update_profile(
            session, principal.household_id, profile_id, changes))
    except svc.ProfileNotFound as exc:
        raise _not_found(exc)
    except svc.UsernameAlreadyLinked as exc:
        raise WebError(409, f"{exc.username} is already linked to "
                            f"{exc.profile_label}.",
                       code="username_linked", field="web_username")


@router.post("/profiles/reorder", response_model=list[ProfileOut])
async def reorder(body: Reorder,
                  principal: WebPrincipal = Depends(requires(CAP_MANAGE_HOUSEHOLD)),
                  session: AsyncSession = Depends(get_session)) -> list[dict]:
    try:
        rows = await svc.reorder_profiles(session, principal.household_id, body.ids)
    except svc.ProfileNotFound as exc:
        raise _not_found(exc)
    return [profile_json(p) for p in rows]


@router.delete("/profiles/{profile_id}", response_model=ProfileDeletedOut)
async def delete_profile(profile_id: int, reassign_to: Optional[int] = None,
                         unassign: bool = False,
                         principal: WebPrincipal = Depends(current_household),
                         session: AsyncSession = Depends(get_session)) -> dict:
    """
    Delete a profile. Anything still pointing at it moves to `reassign_to`,
    or is left owned by nobody with `?unassign=true` (#191).

    The 409 carries the counts so the UI can say *what* is in the way — "3
    chores and 12 ledger entries" is actionable where "in use" is not.
    """
    await _manageable(session, principal, profile_id)
    try:
        moved = await svc.delete_profile(session, principal.household_id,
                                         profile_id, reassign_to=reassign_to,
                                         unassign=unassign)
    except svc.ProfileNotFound as exc:
        raise _not_found(exc)
    except svc.LedgerNeedsAnOwner as exc:
        # A distinct code, because the remedy is different: this one cannot be
        # retried by unassigning harder. The UI has to offer a target.
        raise WebError(409, str(exc), code="ledger_needs_an_owner",
                       field="reassign_to")
    except svc.ProfileInUse as exc:
        d = exc.dependents
        raise WebError(
            409,
            f"Profile still has {d}. Pass ?reassign_to=<other profile id> "
            "or ?unassign=true to leave them unassigned.",
            code="profile_in_use", field="reassign_to")
    return {"deleted": profile_id, "reassigned": {
        "events": moved.events, "chores": moved.chores,
        "rewards": moved.rewards, "ledger": moved.ledger,
        "source_calendars": moved.source_calendars, "frames": moved.frames}}


# ---------------------------------------------------------------------------
# avatars
# ---------------------------------------------------------------------------

@router.post("/profiles/{profile_id}/avatar", response_model=ProfileOut)
async def upload_avatar(profile_id: int, file: UploadFile = File(...),
                        principal: WebPrincipal = Depends(current_household),
                        session: AsyncSession = Depends(get_session)) -> dict:
    """
    Store a profile picture and point `avatar_url` at it.

    Stored **relative**. The device gets it absolutised against `asset_base`
    by `serializers.category_resource`; the browser uses the path as-is against
    whatever host is serving the app. Storing it absolute is what made avatars
    upload cleanly and then never render in a browser.
    """
    await _manageable(session, principal, profile_id)

    data = await file.read(settings.max_avatar_bytes + 1)
    if not data:
        raise WebError(422, "Empty upload.", field="file")
    if len(data) > settings.max_avatar_bytes:
        raise WebError(413, f"Avatar exceeds "
                            f"{settings.max_avatar_bytes // 1024}KB.", field="file")

    suffix = _sniff(data[:16])
    if suffix is None:
        raise WebError(415, "Not a PNG, JPEG, GIF or WebP image.", field="file")

    root = Path(settings.avatar_dir).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    name = f"p{profile_id}-{secrets.token_hex(8)}{suffix}"

    # Write beside the target and rename into place, so a reader can never see
    # a half-written file.
    temporary = root / f".{name}.part"
    temporary.write_bytes(data)
    temporary.replace(root / name)

    row = await svc.update_profile(
        session, principal.household_id, profile_id,
        {"avatar_url": f"/avatars/{quote(name)}"})
    return profile_json(row)


@router.get("/avatars", response_model=list[AvatarOut])
async def list_avatars(principal: WebPrincipal = Depends(current_household),
                       session: AsyncSession = Depends(get_session)) -> list[dict]:
    """
    The built-in avatars this household may choose from.

    The premium set appears only when `disney_profile_pictures` is on — the
    add-on the frame toggles (#192). Withheld rather than shown-and-refused: an
    option that cannot be picked is not a preview of a feature, it is a control
    that does nothing.
    """
    household = await session.get(Household, principal.household_id)
    disney = bool(household and household.disney_profile_pictures)
    return [{"name": a.name, "label": a.label, "kind": a.kind, "urls": a.urls()}
            for a in avatar_catalog.available(disney=disney)]


@router.put("/profiles/{profile_id}/avatar", response_model=ProfileOut)
async def choose_avatar(profile_id: int, body: AvatarChoice,
                        principal: WebPrincipal = Depends(current_household),
                        session: AsyncSession = Depends(get_session)) -> dict:
    """
    Point a profile at one of the built-in avatars.

    `PUT` beside the upload's `POST`: this replaces the picture with one we
    already hold rather than creating a file. The upload path is untouched — a
    photo of an actual child is still the better avatar for most families, and
    nothing here competes with it.

    The premium gate is enforced here as well as in the picker, because the
    picker is a browser and this is what writes to the database.
    """
    await _manageable(session, principal, profile_id)

    chosen = avatar_catalog.get(body.name)
    if chosen is None:
        raise WebError(404, f"No such avatar: {body.name!r}.", field="name")

    household = await session.get(Household, principal.household_id)
    if chosen.kind == avatar_catalog.KIND_DISNEY and not (
            household and household.disney_profile_pictures):
        raise WebError(
            422, "Premium avatars are off for this household. Turn the premium "
                 "avatars add-on on from the frame, under Settings, to use them.",
            code="premium_disabled", field="name")

    row = await svc.update_profile(
        session, principal.household_id, profile_id,
        {"avatar_url": chosen.urls()["original"]})
    return profile_json(row)
