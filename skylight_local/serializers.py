"""Wire-format serialisers. Attribute names mirror upstream exactly."""
from __future__ import annotations

import datetime as dt

from typing import Optional

from . import assets, avatar_catalog
from .config import settings
from .entitlement import feature_bundle, is_plus
from .jsonapi import iso, rel_many, rel_one, resource
from .models import (CalendarEvent, Category, Frame, ListItem, ListModel, Reward,
                     SourceCalendar)


def frame_attributes(frame: Frame) -> dict:
    """
    The `authenticated_frame` attribute block.

    Returned by bind/show/settings/notification_config/event_notification_settings —
    the client treats all of them as a full device refresh, so they must agree.
    """
    return {
        "name": frame.name,
        "apps": ["calendar"],
        "timezone": frame.timezone,
        "category_id": frame.category_id,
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
        "sleep_mode": frame.sleep_mode,
        "sleep_sound": frame.sleep_sound,
        "sleep_sound_volume": frame.sleep_sound_volume,
        "nightlight": frame.nightlight,
        "nightlight_brightness": frame.nightlight_brightness,
        "nightlight_color": frame.nightlight_color,
        "notification_email": settings.notification_email,
        "plus": is_plus(),
        "trialing": False,
        "trial_expires_at": None,
        "user_created_at": iso(frame.created_at),
        "feature_bundle": feature_bundle(),
        # NOT "are you entitled" — it means "a bundle is available to BUY", so it
        # is FALSE once you already have one. Verified in the captures:
        #   free tier: plus=false, bundle_entitlement={"available": true}
        #   Plus tier: plus=true,  bundle_entitlement={"available": false}
        # Hardcoding true here made the client show the Calendar Plus upsell with
        # a purchase QR code while every feature flag said cal_plus.
        "bundle_entitlement": {"available": not is_plus()},
        # Calendar display preferences
        "start_week_on": frame.start_week_on,
        "shade_weekends": frame.shade_weekends,
        "dim_past_events": frame.dim_past_events,
        "color_code_multi_profile_events": frame.color_code_multi_profile_events,
        "show_countdowns": frame.show_countdowns,
        "schedule_view_days": frame.schedule_view_days,
    }


def frame_resource(frame: Frame, *, include_token: bool = False) -> dict:
    attrs = frame_attributes(frame)
    if include_token:
        attrs["token"] = frame.token
    return resource("authenticated_frame", frame.id, attrs)


def list_resource(lst: ListModel, item_ids: list[int]) -> dict:
    """
    A `list` resource.

    Note the attribute block carries **no** `id` (unlike `category_detail`) —
    see the `GET /hq/frames/{frame}/lists` capture.
    """
    return resource(
        "list",
        lst.id,
        {
            "label": lst.label,
            "color": lst.color,
            "kind": lst.kind,
            "hide_on_device": lst.hide_on_device,
            "draft": lst.draft,
            "default_grocery_list": lst.default_grocery_list,
        },
        relationships={"list_items": rel_many("list_item", item_ids)},
    )


def list_item_resource(item: ListItem) -> dict:
    return resource(
        "list_item",
        item.id,
        {
            "id": item.id,
            "label": item.label,
            "status": item.status,
            "section": item.section,
            "position": item.position,
            "created_at": iso(item.created_at),
            # Captured on every list_item but never observed true, and we have
            # no column for it — emitted as a constant.
            "draft": False,
        },
        relationships={"list": rel_one("list", item.list_id)},
    )


def reward_resource(r: Reward, *, just_redeemed: bool = False,
                    redeemed_by_device_id: int | None = None,
                    redeemed_at: Optional[dt.datetime] = None) -> dict:
    """
    A reward, shaped exactly like the `GET /hq/rewards` capture.

    The capture carries a `category` relationship (nullable — a reward can be
    household-wide) and a `meta` block the device uses to fire its redemption
    animation once, so both are reproduced here.
    """
    out = resource(
        "reward",
        r.id,
        {
            "name": r.name,
            "emoji_icon": r.emoji_icon,
            "description": r.description,
            "point_value": r.point_value,
            "respawn_on_redemption": r.respawn_on_redemption,
            # `redeemed_at` answers "was this just redeemed?", not only "is it
            # gone for good". The device derives `isRedeemed()` from exactly
            # this field and celebrates on it, so a reward that respawns — and
            # therefore keeps a null `redeemed_at` on the row — still has to
            # report the instant it was redeemed in the response that redeemed
            # it. Otherwise every repeatable reward redeems in silence.
            "redeemed_at": iso(redeemed_at or r.redeemed_at),
            "origin": r.origin,
        },
        relationships={
            "category": (rel_one("category", r.category_id)
                         if r.category_id else {"data": None})
        },
    )
    out["meta"] = {
        "just_redeemed": just_redeemed,
        "redeemed_by_device_id": redeemed_by_device_id,
    }
    return out


def _picture_urls(avatar_url: Optional[str]) -> Optional[dict[str, str]]:
    """The five sizes the device expects, or None when there is no picture."""
    if not avatar_url:
        return None
    built_in = avatar_catalog.from_url(avatar_url)
    if built_in is not None:
        return {size: assets.absolute(path)
                for size, path in built_in.urls().items()}
    return {size: assets.absolute(avatar_url) for size in avatar_catalog.SIZES}


def avatar_resource(a: avatar_catalog.BuiltInAvatar) -> dict:
    """
    A built-in avatar, as the device's `included` block wants it.

    This is the resource that makes an avatar more than a picture. The device
    stores `name` and `kind` against the profile and reads them back to decide
    whether a premium celebration may play at all — a profile whose picture
    merely *happens* to match gets nothing, because the picture URL is not the
    identity. The client gates the celebration on `kind`, not the image.

    `reward_animations` is what the redeem dialog plays. Empty for the stock
    set — upstream's own answer, not a gap in ours — and three entries for each
    premium avatar, listed in `reference/reward-animations.json` -- but only
    those whose artwork is present in `SKYLIGHT_ANIMATION_DIR`. No artwork
    ships with this repository; with none present the list is empty and the
    device falls back to its plain dialog. `asset_url` points at our own copy
    of the artwork; the device asks its image loader for it, so an ordinary
    URL of ours is all it needs.
    """
    return resource(
        "avatar",
        avatar_catalog.identifier(a),
        {
            "name": a.name,
            "image_url": assets.absolute(a.urls()["original"]),
            "kind": a.kind,
            "display_position": a.display_position,
            "reward_animations": [
                {
                    "cache_key": w["cache_key"],
                    "message": w["message"],
                    "portrait_layout": w["portrait_layout"],
                    "landscape_layout": w["landscape_layout"],
                    "asset_url": assets.absolute(f"/animations/{w['file']}"),
                }
                for w in avatar_catalog.playable_reward_animations(a)
            ],
        },
    )


def category_resource(c: Category, *,
                      avatar: Optional[avatar_catalog.BuiltInAvatar] = None) -> dict:
    """
    A profile.

    `avatar` is passed only by callers that also put the matching
    `avatar_resource` in the document's `included` block — i.e. `/hq/categories`
    and nothing else. Everywhere a category rides along as an included resource
    of something larger (chores, events, source calendars) the relationship is
    omitted entirely rather than sent as null: a dangling reference is the
    failure #158 was about, and an explicit `{"data": null}` would tell the
    device this profile *has* no avatar, overwriting the one it stored.
    """
    relationships = ({"avatar": rel_one("avatar", avatar_catalog.identifier(avatar))}
                     if avatar is not None else None)
    return resource(
        "category",
        c.id,
        {
            "id": c.id,
            "label": c.label,
            "color": c.color,
            "selected_for_chore_chart": c.selected_for_chore_chart,
            "linked_to_profile": c.linked_to_profile,
            "position": c.position,
            # Absolute for the device: it resolves `asset_base` through the DNS
            # override and has no other host to resolve a relative path against.
            #
            # A catalogue avatar has a real file per size, so each key gets the
            # image that size asks for — which is what upstream does, and what
            # keeps a 336px render off a 48px thumbnail. An *uploaded* picture
            # is one file, so every key points at it and the client scales.
            "profile_picture_urls": _picture_urls(c.avatar_url),
        },
        relationships=relationships,
    )


def source_calendar_resource(sc: SourceCalendar) -> dict:
    """
    A configured external calendar.

    No capture of `GET /hq/source_calendars` exists — the only place the type
    appears upstream is as an (always empty) relationship on `category_detail`,
    which fixes the type name and nothing else. `email` and `provider` are the
    two attribute names the client's own account serialiser uses
    (`CalendarsResponse.CalendarData.Attributes`); `active_calendars` is
    reproduced from the same schema as a single-entry list so a client reading
    that shape finds something coherent. The rest are our column names.
    """
    return resource(
        "source_calendar",
        sc.id,
        {
            "provider": sc.provider,
            # The app reads `source_id` and calls `.toLowerCase().includes("yahoo")`
            # on it with no null check, to spot a Yahoo calendar. Omitting it
            # crashed the signed-in calendar home outright — "Cannot read
            # property 'toLowerCase' of undefined", white screen — and it never
            # showed up against upstream because the captured account had no
            # source calendars at all, so that branch was never taken.
            #
            # `remote_id` is the provider's own identifier for the calendar and
            # is the closest thing we hold to what upstream would put here;
            # falling back to the provider name keeps it a string, which is the
            # part the app actually depends on.
            "source_id": sc.remote_id or sc.provider,
            "email": sc.email,
            "url": sc.url,
            "direction": sc.direction,
            "category_id": sc.category_id,
            "default_for_new_events": sc.default_for_new_events,
            "last_synced_at": iso(sc.last_synced_at),
            "active_calendars": [
                {"id": str(sc.id), "name": sc.email or sc.url or sc.provider,
                 "role": "owner" if sc.direction == "two_way" else "reader",
                 "editable": sc.direction == "two_way"}
            ],
        },
        relationships={
            "category": (rel_one("category", sc.category_id)
                         if sc.category_id else {"data": None})
        },
    )


def _iso_ms(value: dt.datetime | None, zone: dt.tzinfo | None = None) -> str | None:
    """
    `2026-08-03T04:00:00.000Z` — the capture always carries milliseconds.

    `jsonapi.iso` drops them; events are the only place we've seen the
    millisecond form on the wire, so the variant lives here rather than in the
    shared helper.

    With a `zone`, the same instant is written in local time with its offset --
    `2026-08-24T00:00:00.000-04:00`. **The two clients are captured wanting
    different things here**: the frame's `/hq/calendar_events` carries `Z`, the
    phone's `/api/…/calendar_events` carries the offset. Passing no zone keeps
    the frame's form, which is why this is a parameter rather than a change.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    if zone is None:
        value = value.astimezone(dt.timezone.utc)
        return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"
    value = value.astimezone(zone)
    off = value.strftime("%z")                       # '-0400'
    return (value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}"
            + (off[:3] + ":" + off[3:] if off else "Z"))


def _all_day_ms(value: dt.datetime | None, zone: dt.tzinfo) -> str | None:
    """
    An all-day event's *date*, written as local midnight.

    All-day events are stored at midnight UTC, which is the previous evening
    almost everywhere west of Greenwich. Handed to the phone as an instant,
    every birthday in this household started at 8pm the day before and covered
    two days on the grid -- `2026-08-18T00:00:00.000Z` is Aug 17 20:00 in New
    York, so "Grandpa's Birthday" drew on the 17th and
    the 18th. The date is the fact here, not the instant, so the date survives
    and midnight is re-attached in the reader's zone.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    day = value.astimezone(dt.timezone.utc).date()
    return _iso_ms(dt.datetime.combine(day, dt.time.min, tzinfo=zone), zone)


def split_emails(raw: str | None) -> list[str]:
    return [e.strip() for e in (raw or "").split(",") if e.strip()]


def _stamp(ev: CalendarEvent, value: dt.datetime | None,
           zone: dt.tzinfo | None) -> str | None:
    """A timestamp as the reader wants it: see `_iso_ms` and `_all_day_ms`."""
    if zone is not None and ev.all_day:
        return _all_day_ms(value, zone)
    return _iso_ms(value, zone)


def calendar_event_resource(
    ev: CalendarEvent,
    *,
    instance_id: str,
    starts_at: dt.datetime,
    ends_at: dt.datetime | None,
    category_ids: list[int],
    rrule_lines: list[str] | None = None,
    recurring: bool = False,
    master_event_id: int | None = None,
    zone: dt.tzinfo | None = None,
) -> dict:
    """
    One `calendar_event` resource — a standalone event or a single expanded
    instance of a recurring series.

    Attribute set and types come from the `GET /hq/calendar_events` capture;
    `starts_at`/`ends_at` are passed in because an instance's times are computed
    from the recurrence, not read off the stored row.
    """
    return resource(
        "calendar_event",
        instance_id,
        {
            "uid": ev.uid,
            "summary": ev.summary,
            "invited_emails": split_emails(ev.invited_emails),
            "status": ev.status,
            "all_day": ev.all_day,
            "timezone": ev.timezone,
            "starts_at": _stamp(ev, starts_at, zone),
            # An all-day event with no end is not open-ended, it is one day
            # long: RFC 5545 defaults DTEND to DTSTART + 1 day for a DATE
            # value, and 58 of this household's occurrences arrived without
            # one. Left null, the phone drew them across three days.
            "ends_at": _stamp(ev, ends_at, zone) if ends_at is not None else (
                _all_day_ms(starts_at + dt.timedelta(days=1), zone)
                if ev.all_day and zone is not None else None),
            "recurring": recurring,
            "recurring_config": recurring,
            "rrule": rrule_lines,
            "master_event_id": str(master_event_id) if master_event_id else None,
            "description": ev.description or "",
            "location": ev.location or "",
            # Where that location is, for the frame's per-event weather (#197).
            # **Null rather than 0.0 when unknown** — the client discards a
            # coordinate pair that is exactly zero, so a zero here would read
            # as "geocoded to null island" instead of "not geocoded".
            "lat": ev.latitude,
            "lng": ev.longitude,
            # Distinguishes "looked and found nothing" from "never looked", so
            # an unresolvable address is asked about once rather than on every
            # poll forever.
            "geocoding_attempted": bool(ev.geocoding_attempted),
            "source": "skylight",
            "kind": "standard",
            "editable": ev.editable,
            "countdown_enabled": ev.countdown_enabled,
            "owner_email": settings.notification_email or None,
            "calendar_id": ev.source_calendar_id,
            "supports_notification_settings": True,
        },
        relationships={
            "categories": rel_many("category", category_ids),
            # We have no per-event notification rows; the client tolerates null
            # (`EventNotificationSetting.data` is optional in its serialiser)
            # but the relationship key itself is required.
            "event_notification_setting": {"data": None},
            "calendar_account": {"data": None},
        },
    )
