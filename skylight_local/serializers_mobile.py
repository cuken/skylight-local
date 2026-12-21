"""
Wire format for the **phone app**'s `/api` surface.

Separate from `serializers.py` on purpose (#251). The two surfaces share the
JSON:API envelope and most of the domain objects, and it is tempting to share
the serialisers too — but the attribute sets genuinely differ, and where they do
the phone's set is not a superset:

    frame     `/hq` sends the panel's own display settings (`sleep_mode`,
              `nightlight*`, `start_week_on`, …). `/api` sends account-shaped
              things instead — `household_name`, `mine`, `access`, `activated`,
              `gift_status` — and puts the display settings on a **device**
              resource hanging off the frame.
    message   `/hq` sends `message_state` with `album_ids` and `caption`;
              `/api` sends `message` with `sender_id`, `thumbnail_url` and
              `updated_at`. Different type name, different keys.

Everything whose attribute set really is identical — categories, lists, list
items, rewards, chores, calendar events, meals — is serialised by the existing
functions in `serializers.py` and is *not* re-implemented here. That is the
point of the split: a second copy of the chore serialiser is exactly how the
frame and the phone end up disagreeing about what `completed_on` means.

## Two findings from the bundle, which is why some captured keys are missing

The captured `meta` on `GET /api/frames` carries `bulk_features` and
`trial_days_remaining`, and `GET /api/frames/{id}` adds `ab_test_group`. **None
of those three strings exists anywhere in the app's 18 MB Hermes bundle**
(searched raw, in both snake_case and camelCase, so the absence is conclusive
however the string table packs). The app never reads them. They are therefore
omitted rather than reproduced with a guessed shape — `bulk_features`'s shape
was never captured, only its key name, and inventing one would have been
inventing wire format for a key nothing looks at.

The keys that *are* present in the bundle are emitted: `has_next`,
`next_sync_token`, `next_page_token`, `current_page_token`,
`plus_gated_content` on messages, and `reward_points` /`milestones_achieved` on
a completion.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from . import assets
from .config import settings
from .entitlement import feature_bundle, is_plus
from .jsonapi import rel_one, resource
from .models import Frame, Household, Message, TaskBoxItem, User


def _iso_ms(value: Optional[dt.datetime]) -> Optional[str]:
    """
    `2026-08-07T01:43:17.905Z` — this surface always carries milliseconds.

    Same reasoning as `serializers._iso_ms`: `jsonapi.iso` drops them, and every
    timestamp in the phone capture has them.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    value = value.astimezone(dt.timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def asset_url(path: Optional[str], origin: Optional[str]) -> Optional[str]:
    """
    An image URL the **phone** can actually fetch.

    Not `assets.absolute`, which pins everything to `asset_base` — the origin
    the *frame* reaches us on through a DNS override. A phone may be pointed at
    `skylight.example.com` instead, and `app.ourskylight.com` there resolves
    to Skylight's real service, where the photo does not exist: the image would
    silently fail to load with nothing in any log of ours.

    So the URL is built against the origin this request actually arrived on,
    falling back to `asset_base` when there is none (a serialiser called outside
    a request, in a test or a push payload).

    **`Message.asset_url` is stored absolute on `asset_base`** — `photos.
    asset_url_for` has always written it that way — so the value has to be
    normalised back to a path first. `assets.relative` is exactly that, and it
    leaves a genuinely external URL alone, which is what stops a Cloudinary or
    CDN address being rewritten onto our own host.
    """
    if not path:
        return None
    path = assets.relative(path) or ""
    if path.startswith(("http://", "https://")):
        return path                       # external — not ours to rewrite
    if not origin:
        return assets.absolute(path)
    return f"{origin.rstrip('/')}{path}"


# ---------------------------------------------------------------------------
# account
# ---------------------------------------------------------------------------

def user_resource(user: User, *, profile_id: Optional[int] = None) -> dict:
    """
    `GET /api/user` — the call the app makes before it will show anything.

    `subscription_status` is the field that matters: `"plus"` is what unlocks
    the Plus features, and it comes from the same `entitlement.is_plus()` that
    decides the frame's feature bundle, so the two surfaces cannot disagree
    about whether this household has Plus.

    The billing fields are reproduced as **nulls**, not as the capture's Stripe
    values. We are not reimplementing billing, and the honest answer to "which
    provider bills this account" is "none". That this is safe is not a
    judgement call: `plus_billing_provider`, `dunning_since`,
    `was_plus_purchaser` and `email_mfa_enabled` are all absent from the app
    bundle, so nothing branches on them.

    `profile` carries the linked household profile when somebody has linked one
    (`Category.web_username`), which is what makes a person the same family
    member in the browser and on the phone.
    """
    return resource("user", user.id, {
        "subscription_status": "plus" if is_plus() else "basic",
        "trial_days_remaining": None,
        "profile": profile_id,
        "agreed_to_marketing": None,
        "phone": None,
        "trial_expires_at": None,
        "notification_preference": None,
        "created_at": _iso_ms(user.created_at),
        "plus_billing_provider": None,
        "birthday": None,
        "was_plus_purchaser": False,
        "dunning_since": None,
        "dunning_since_date": None,
        "email": user.email,
        "email_mfa_enabled": False,
    })


def plus_access_document(user: User) -> dict:
    """
    `GET /api/plus_access`.

    Captured from upstream on 2026-08-20 by running the real OAuth flow against
    `app.ourskylight.com` and calling the endpoint with the resulting token —
    the original capture recorded only status codes here, and the shape guessed
    from that was wrong in a way that broke the app outright: it reads
    `data.subscriptions` and calls `.some()` on it, so a JSON:API resource in
    `data` crashed the signed-in layout with "Cannot read property 'some' of
    undefined" and left a white screen.

    This is *not* a JSON:API document despite living beside ones that are:
    `data` is a plain object with two arrays and two flags.

    Upstream's `subscriptions[].attributes` were `status`, `created_at`,
    `billing_provider`, `renewal_cadence`, `plus_type`, `purchase_type` and
    `manageable`. `manageable` is False here on purpose: there is no billing
    behind this server, so the app should not offer to manage a subscription
    that cannot be managed. `self_serve_trial_eligibility` is likewise False —
    a trial the user starts here would lead nowhere.
    """
    subscriptions = []
    if is_plus():
        subscriptions.append({
            "id": str(user.id),
            "type": "subscription",
            "attributes": {
                "status": "active",
                "created_at": _iso_ms(user.created_at),
                "billing_provider": "local",
                "renewal_cadence": "monthly",
                "plus_type": "cal_plus",
                "purchase_type": "in_store",
                "manageable": False,
            },
        })
    return {"data": {
        "subscriptions": subscriptions,
        "shares": [],
        "bundle_entitlement": {"available": False},
        "self_serve_trial_eligibility": {"assistant": False},
    }}


# ---------------------------------------------------------------------------
# frames and devices
# ---------------------------------------------------------------------------

#: What `apps` a frame advertises. The type discriminator behind
#: `/api/frames/calendar` and `/api/frames/photo`, and ours are calendar frames
#: — `serializers.frame_attributes` has hardcoded `["calendar"]` since the
#: beginning, and the captured `/api/frames/photo` returned `[]` on an account
#: whose frame was a calendar, which is consistent with filtering on this.
FRAME_APPS = ["calendar"]


def frame_apps(frame: Frame) -> list[str]:
    return list(FRAME_APPS)


def mobile_frame_resource(frame: Frame, household: Optional[Household], *,
                          device_ids: Optional[list[int]] = None,
                          profile_id: Optional[int] = None,
                          user_id: Optional[int] = None) -> dict:
    """
    A frame as the phone app sees it (#253).

    Several attributes have no column and are constants, each for a reason:

    `share_token` is **null**, and deliberately not `frame.token`. Upstream's
    share token is an invitation credential; ours is the device's own Basic
    password, and putting it in a phone response would hand the panel's
    credential to every client that lists frames. We have no invitation concept,
    so the honest answer is that there is no token. Nothing in the app bundle
    reads the attribute anyway.

    `activated` follows `released` inverted — a released binding is exactly a
    frame that is no longer activated — rather than being hardcoded true.

    `open_to_public`, `message_viewability`, `locale`, `gift_status`, `access`
    and `gift_recipient_name` are sharing/gifting/localisation concepts this
    server does not have. They are emitted with the capture's values for a
    single, private, non-gifted, approved, English household, which is what
    every deployment of this is.
    """
    return resource(
        "frame",
        frame.id,
        {
            "name": frame.name,
            "open_to_public": False,
            "message_viewability": "only_viewable_to_owner",
            "apps": frame_apps(frame),
            "timezone": frame.timezone,
            "destroyed_at": None,
            "household_name": household.name if household else None,
            "locale": "en",
            "brightness": frame.brightness,
            "slideshow_speed": frame.slideshow_speed,
            "slideshow_style": frame.slideshow_style,
            "sleeps_at": frame.sleeps_at,
            "wakes_at": frame.wakes_at,
            "currently_sleeping": frame.currently_sleeping,
            "sleep_mode_on": frame.sleep_mode_on,
            "start_sound": frame.start_sound,
            "show_caption": frame.show_caption,
            "show_heart": frame.show_heart,
            "blur_effect": frame.blur_effect,
            "current_album_id": frame.current_album_id,
            "side_by_side": frame.side_by_side,
            "notification_email": settings.notification_email,
            "gift_status": "not_a_gift",
            "activated": not frame.released,
            "share_token": None,
            "activated_at": _iso_ms(frame.created_at),
            "mine": True,
            "plus": is_plus(),
            "trialing": False,
            "trial_expires_at": None,
            "user_created_at": _iso_ms(frame.created_at),
            "access": "approved",
            "gift_recipient_name": None,
            "feature_bundle": feature_bundle(),
        },
        relationships={
            "user": rel_one("user", user_id),
            # No per-frame notification rows exist here; `/hq` answers the same
            # question with the frame's own attributes. An explicit empty
            # to-one rather than a dangling id — see `jsonapi.rel_one`.
            "event_notification_setting": {"data": None},
            "devices": {"data": [{"id": str(i), "type": "device"}
                                 for i in (device_ids or [])]},
            "profile": rel_one("category", profile_id),
        },
    )


def device_resource(frame: Frame) -> dict:
    """
    The `device` hanging off a frame.

    **We have no separate device entity, and that is not a gap.** Upstream
    models a frame as an account-level object with one or more physical devices
    attached; here a `Frame` row *is* the device — it holds every attribute the
    captured device resource carries, which is itself the evidence that the two
    are the same thing in this deployment. So each frame yields exactly one
    device, sharing its id.

    `role` and `category_id` are how upstream ties a device to a profile.
    `category_id` we have; `role` we do not, and it is null rather than
    invented.
    """
    return resource("device", frame.id, {
        "name": frame.name,
        "timezone": frame.timezone,
        "activated": not frame.released,
        "category_id": frame.category_id,
        "role": None,
        "brightness": frame.brightness,
        "slideshow_speed": frame.slideshow_speed,
        "slideshow_style": frame.slideshow_style,
        "start_sound": frame.start_sound,
        "show_caption": frame.show_caption,
        "show_heart": frame.show_heart,
        "blur_effect": frame.blur_effect,
        "current_album_id": frame.current_album_id,
        "sleeps_at": frame.sleeps_at,
        "wakes_at": frame.wakes_at,
        "currently_sleeping": frame.currently_sleeping,
        "sleep_mode_on": frame.sleep_mode_on,
        "side_by_side": frame.side_by_side,
        "sleep_mode": frame.sleep_mode,
        "sleep_sound": frame.sleep_sound,
        "sleep_sound_volume": frame.sleep_sound_volume,
        "nightlight": frame.nightlight,
        "nightlight_brightness": frame.nightlight_brightness,
        "nightlight_color": frame.nightlight_color,
    })


def event_notification_settings_resource(frame: Frame) -> dict:
    """
    `GET /api/frames/{f}/event_notification_settings`.

    Four attributes in the capture, none of which we store — `/hq` answers this
    path with the whole frame instead. Emitted as the "notify me about nothing"
    state, which is what a server with no notification scheduler can truthfully
    say.
    """
    return resource("event_notification_setting", frame.id, {
        "early": False,
        "on_time": False,
        "early_minutes_before": None,
        "sound_on": None,
    })


def task_notification_settings_resource(frame: Frame) -> dict:
    """
    `GET /api/frames/{f}/task_notification_settings`.

    Returned an empty collection on the captured account, so the attribute set
    is unknown. `task_due` is what `/hq/task_notification_settings` has always
    sent and what the column is called, so the one thing we do know is named
    the way the rest of this codebase names it.
    """
    return resource("task_notification_setting", frame.id, {
        "task_due": frame.task_due_notifications,
    })


# ---------------------------------------------------------------------------
# messages
# ---------------------------------------------------------------------------

def message_resource(message: Message, *, origin: Optional[str] = None,
                     sender_id: Optional[int] = None) -> dict:
    """
    A photo, in the phone app's shape.

    Different from `/hq`'s `message_state` in type name and in nearly every
    key, which is why this exists rather than reusing that one.

    `thumbnail_url` is the same asset with `?size=grid`, which `routers/photos`
    already serves and caches — the capture's thumbnail is a 330×330 CDN render,
    and `grid` is this server's equivalent. Falling back to the original on any
    failure is that endpoint's contract, so a video or an unresizable file still
    yields something that loads.

    `updated_at` has no column. `acknowledged_at` is the only thing that ever
    changes on a `Message` after insert, so it is the honest answer when set and
    `created_at` otherwise.
    """
    url = asset_url(message.asset_url, origin)
    thumb = None
    if url:
        thumb = f"{url}{'&' if '?' in url else '?'}size=grid"
    out = resource("message", message.id, {
        "id": message.id,
        "status": "destroyed" if message.destroyed else "downloaded",
        "asset_type": message.asset_type or "photo",
        "created_at": _iso_ms(message.created_at),
        "updated_at": _iso_ms(message.acknowledged_at or message.created_at),
        "destroyed_at": None,
        "sender_id": sender_id,
        "thumbnail_url": thumb,
        "asset_url": url,
    })
    # Per-item `meta`, which the app reads for every asset it renders:
    # `item.meta.plus_gated_content.message` and `.caption`, singular here even
    # though the document-level copy is plural. Omitting it blanked the Photos
    # screen with "Cannot read property 'plus_gated_content' of undefined".
    #
    # Only the paginated form of the upstream call carries this, which is why it
    # was missed: `GET .../messages` alone returns items without `meta`, and the
    # app always asks with `?page_token=`.
    out["meta"] = {"plus_gated_content": {"caption": False, "message": False}}
    return out


# ---------------------------------------------------------------------------
# task box
# ---------------------------------------------------------------------------

def task_box_item_resource(item: TaskBoxItem) -> dict:
    """`GET /api/frames/{f}/task_box/items` — exactly the captured attributes."""
    return resource("task_box_item", item.id, {
        "id": item.id,
        "summary": item.summary,
        "emoji_icon": item.emoji_icon,
        "routine": item.routine,
        "reward_points": item.reward_points,
    })


def origin_of(request) -> str:
    """
    The absolute origin this request arrived on, for building asset URLs.

    `request.base_url` includes the root path and a trailing slash; both are
    stripped so callers can concatenate a leading-slash path onto it. Behind
    Traefik this is the public origin because uvicorn runs with
    `--forwarded-allow-ips *` — the same reason `auth.client_ip` can trust
    `X-Forwarded-For`.
    """
    return str(request.base_url).rstrip("/")


# ---------------------------------------------------------------------------
# chores: one attribute the two surfaces spell differently
# ---------------------------------------------------------------------------

#: How a chore's `status` is spelled on `/api`, keyed by how we store it.
#:
#: The frame is served `"completed"` and the phone app is served `"complete"`.
#: That is not a tidy-up — it is what the two captures show the real service
#: doing, and `services.chores.STATUS_SYNONYMS` already records the same split
#: on the *input* side, where the device sends `complete` and we store
#: `completed` (#79). This is the output half of the same fact.
#:
#: Only `completed` is remapped. `skipped` has never been observed on the phone
#: surface, so it is passed through as stored rather than renamed on a hunch.
MOBILE_CHORE_STATUS = {"completed": "complete"}


def as_mobile_statuses(doc: dict) -> dict:
    """
    Rewrite chore statuses in a document for the phone surface.

    Mutates and returns the document it was given. Applied by the `/api` router
    to what the shared `/hq` handlers build, so there is exactly one chore
    serialiser and this is the only place the surfaces differ — rather than a
    second `chore_resource` that would be free to drift in every other field
    too.
    """
    data = doc.get("data")
    items = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "chore":
            continue
        attributes = item.get("attributes")
        if not isinstance(attributes, dict):
            continue
        stored = attributes.get("status")
        if stored in MOBILE_CHORE_STATUS:
            attributes["status"] = MOBILE_CHORE_STATUS[stored]
    return doc


def retype(doc: dict, type_name: str) -> dict:
    """
    Rename the resource type on a document's `data`.

    The same domain object answers to different type names depending on how the
    phone asks for it, which is not a tidiness problem to be normalised away —
    it is measured behaviour (`reference/MOBILE-API-WRITES.md`):

        frame       collection      `frame`
        frame       update          `approved_viewer_frame`
        frame       `/hq`           `authenticated_frame`
        category    collection      `category`
        category    update          `category_detail`

    So a handler that delegates to a shared serialiser stamps the name its own
    surface uses, rather than each serialiser growing a mode argument.
    """
    data = doc.get("data")
    for item in (data if isinstance(data, list) else [data]):
        if isinstance(item, dict):
            item["type"] = type_name
    return doc
