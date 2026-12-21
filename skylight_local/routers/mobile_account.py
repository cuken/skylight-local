"""
`/api/user` and `/api/plus_access` — the two calls the phone app makes before it
will show anything (#252).

`/api/user` is what it uses to decide the account is real, and neither existed
here because the frame never needed a user. See `mobileauth.py` for who that
user is and `services/mobile_auth.py` for how they signed in.

**A 401 on `plus_access` is an ordinary state.** The app calls it on a cold
start, before it holds a token, and the real service answers 401. Nothing here
should treat that as an error worth escalating — the dependency raising is the
whole implementation, and the note is here so a future reader does not "fix" it
into a 200 with an empty body.

Both answer 304 to a conditional request, which the capture shows the real
service doing on both.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from .. import avatar_catalog
from ..db import get_session
from ..http_cache import conditional
from ..jsonapi import document
from ..mobileauth import MobilePrincipal, current_user
from ..models import Household
from ..serializers_mobile import asset_url, origin_of, plus_access_document, user_resource
from ..services import mobile_auth as svc

router = APIRouter(prefix="/api")


@router.get("/user", include_in_schema=False)
async def get_user(request: Request,
                   principal: MobilePrincipal = Depends(current_user),
                   session: AsyncSession = Depends(get_session)):
    profile_id = await svc.linked_profile_id(session, principal.user)
    return conditional(
        document(user_resource(principal.user, profile_id=profile_id)), request)


@router.get("/plus_permissions", include_in_schema=False)
async def get_plus_permissions(request: Request,
                               principal: MobilePrincipal = Depends(current_user),
                               session: AsyncSession = Depends(get_session)):
    """
    An alias for `/api/user`.

    Not a guess: the real service answers this path with a `user` resource
    carrying the identical attribute block, measured on 2026-08-20. The name
    suggests a permissions document and it is not one, which is exactly why
    this is worth stating — a plausible-looking `{"permissions": [...]}` would
    have been wrong.
    """
    profile_id = await svc.linked_profile_id(session, principal.user)
    return conditional(
        document(user_resource(principal.user, profile_id=profile_id)), request)


@router.get("/plus_access", include_in_schema=False)
async def get_plus_access(request: Request,
                          principal: MobilePrincipal = Depends(current_user)):
    return conditional(plus_access_document(principal.user), request)


# ---------------------------------------------------------------------------
# pickers
# ---------------------------------------------------------------------------

#: Upstream's colour palette for profiles and calendar labels, captured
#: 2026-08-21 from `GET /api/colors` with a real account. Twenty entries, in
#: upstream's order — the app renders them as a horizontal strip and the order
#: is the design, so it is preserved rather than sorted.
COLORS: tuple[tuple[str, str], ...] = (
    ("Deep River", "#00526D"), ("Blue", "#2178AF"), ("Sky", "#82D7DD"),
    ("River", "#93D1E6"), ("Cyan", "#A8D4D3"), ("Deep Lavender", "#915EA1"),
    ("Lavender", "#D5B6EC"), ("Deep Sky", "#2D8086"), ("Deep Sprout", "#408257"),
    ("Sprout", "#B6E085"), ("Charcoal", "#DADADA"), ("Deep Grapefruit", "#CB434C"),
    ("Grapefruit", "#FBA994"), ("Coral", "#F66951"), ("Deep Clementine", "#CF632E"),
    ("Clementine", "#F3B075"), ("Deep Sunshine", "#FDB305"), ("Sunshine", "#FBD97E"),
    ("Ochre", "#CE812D"), ("Orange", "#FDC36D"),
)


@router.get("/colors", include_in_schema=False)
async def get_colors(request: Request):
    """
    The colour picker on the profile screen.

    **Not a JSON:API document**, unlike nearly everything else on this prefix:
    `data` is a flat list of `{name, hex}`. Captured, not guessed.

    Answering 501 here left the picker empty and logged
    `[QueryCollection] Error observing query colors` on every visit to
    "Add a Profile".
    """
    return conditional({"data": [{"name": n, "hex": h} for n, h in COLORS]}, request)


@router.get("/avatars", include_in_schema=False)
async def get_avatars(request: Request,
                      principal: MobilePrincipal = Depends(current_user),
                      session: AsyncSession = Depends(get_session)):
    """
    The built-in avatars this household may choose from.

    Same catalogue and the same premium gating as the web API's `/avatars`
    (`webapi/profiles.list_avatars`) — the add-on the frame toggles — but in the
    shape the phone expects: a JSON:API list of `avatar`, whose ids are
    upstream's own, so a document of ours stays comparable with a capture.

    `image_url` is built against the origin the request arrived on rather than
    `asset_base`, for the reason `serializers_mobile.asset_url` gives: a phone
    is not necessarily reaching us on the frame's DNS override.
    """
    household = await session.get(Household, principal.user.household_id)
    disney = bool(household and household.disney_profile_pictures)
    origin = origin_of(request)

    data = []
    for avatar in avatar_catalog.available(disney=disney):
        data.append({
            "id": str(avatar_catalog.identifier(avatar)),
            "type": "avatar",
            "attributes": {
                "name": avatar.name,
                "image_url": asset_url(avatar.urls().get("original"), origin),
                "kind": avatar.kind,
                "display_position": avatar.display_position,
                "reward_animations": avatar_catalog.reward_animations(avatar),
            },
        })
    return conditional(document(data), request)


@router.get("/activities", include_in_schema=False)
async def list_activities(request: Request,
                          principal: MobilePrincipal = Depends(current_user)):
    """
    The household's activity feed — who did what, lately.

    Empty, and deliberately so: nothing here records an audit trail. Chores,
    events and lists are stored as current state, not as a history of who
    touched them, and inventing a feed from `created_at` would be a story about
    the data rather than a record of it.

    It answers at all because a 501 is worse than an empty list on this screen.
    The app calls `activities` and `month_in_reviews` the moment Activity is
    opened, hands both to `handleGeneralApiResponse`, and turns a non-2xx into
    a tagged failure — so the screen shows an error where the honest answer is
    "nothing yet".
    """
    return document([], meta={"has_next": False, "next_page_token": None})


@router.get("/month_in_reviews", include_in_schema=False)
async def list_month_in_reviews(request: Request,
                                principal: MobilePrincipal = Depends(current_user)):
    """
    Upstream's end-of-month recap cards. There are none, and there is nothing
    to generate them from. See `list_activities` for why this answers 200.
    """
    return document([], meta={"has_next": False, "next_page_token": None})
