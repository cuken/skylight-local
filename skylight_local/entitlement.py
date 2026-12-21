"""
Feature bundles.

`feature_bundle` is server-authoritative — the client only reads it. Returning
the `cal_plus` bundle is the entire Plus unlock, and it's legitimate here
because we are the server.

Both shapes below are verbatim captures from upstream; see
`reference/feature-bundles.json`.
"""
from __future__ import annotations

from .config import settings

_BASIC = {
    "chores": {"enabled": True},
    "dinner_plans": {"enabled": True},
    "lists": {"enabled": True},
    "countdowns": {"enabled": True},
    "captions": {"enabled": False},
    "videos": {"enabled": False},
    "photos": {"enabled": False},
    "bundle_name": "basic",
    "bundle_names": ["basic"],
}

_CAL_PLUS = {
    "chores": {"enabled": True},
    # NOTE: false on Plus — meal_planning supersedes dinner_plans rather than
    # extending it. Setting both true is not a state upstream ever produces.
    "dinner_plans": {"enabled": False},
    "lists": {"enabled": True},
    "countdowns": {"enabled": True},
    "albums": {"enabled": True},
    "character_customization": {"enabled": True},
    "character_accessories": {"enabled": True},
    "captions": {"enabled": True},
    "doodles": {"enabled": True},
    "greeting_cards": {"enabled": True},
    "magic_import": {"enabled": True},
    "meal_planning": {"enabled": True, "unsupported_hardware": False},
    "nudges": {"enabled": True},
    "photos": {"enabled": True},
    "remote_settings": {"enabled": True},
    "rewards": {"enabled": True, "unsupported_hardware": False},
    "screensaver": {"enabled": True},
    "sidekick": {"enabled": True},
    "app_slideshow": {"enabled": True},
    "timers": {"enabled": True},
    "videos": {"enabled": True},
    "recipes": {"enabled": True},
    "disney": {"enabled": True},
    "habit_tracking": {"enabled": True},
    "bundle_name": "cal_plus",
    "bundle_names": ["cal_plus"],
}


def feature_bundle() -> dict:
    return dict(_CAL_PLUS if settings.plus_enabled else _BASIC)


def is_plus() -> bool:
    return settings.plus_enabled
