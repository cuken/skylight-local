"""
The built-in avatars a profile can be given, mirrored from upstream's CDN.

Upstream serves these from a public bucket and hands the device a
`profile_picture_urls` map in five sizes. We serve the same images from
`/avatars/` instead, for two reasons that both bite in a self-hosted setup: the
device resolves the upstream app host to *us* through a DNS override, so a URL
on somebody else's CDN is a bet that the frame has working internet and that
the bucket keeps that path forever; and the premium set is licensed artwork (a
kid-friendly character add-on in the upstream product) that should live on the
household's own server rather than be hot-linked from a third party on every
render.

**The image files are not in the repository.** The premium artwork is licensed
content and is not shipped; the operator supplies it. If you want the built-in
pictures, put them in the server's `SKYLIGHT_AVATAR_DIR` yourself, named as
`BuiltInAvatar.urls()` expects (`avatar_raccoon.png`, `avatar_raccoon_112.png`,
...). This module knows names, not bytes. Without them nothing breaks: the
picker and the frame show an empty picture for a built-in avatar, and photos
uploaded from the web app work as usual.

## Why a table rather than a directory listing

Because `kind` is not derivable from a filename, and it is the field that
decides whether an avatar may be offered at all: the premium set is gated on
`households.disney_profile_pictures`, the add-on the frame toggles (#192). A
directory scan would happily offer a premium avatar to a household that has not
enabled the add-on. Naming an avatar here is also what makes a missing image a
*visible* absence — the picker offers it and the image 404s — rather than a
silent one.

## Names come from upstream, exactly as upstream spells them

A built-in avatar's name is matched against the exact string the device holds,
so each name is transcribed from upstream rather than tidied: a name may carry
a space, and a file on disk may use a different stem than the name (`dinosaur`
ships as `avatar_dino.png`). The name is what the device matches on; the stem
is only where the bytes live.

Note: `kind` is the upstream wire/DB value and is preserved verbatim. The
premium character names shown here are generic placeholders — the real roster
is licensed content that this public repo does not reproduce.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

#: The size suffixes we mirror, mapped to the key each one occupies in the
#: device's `profile_picture_urls`. `original` is the unresized image.
SIZES: dict[str, Optional[int]] = {
    "original": None,
    "xl": 336,
    "large": 112,
    "medium": 80,
    "small": 48,
}

KIND_DEFAULT = "default"
KIND_DISNEY = "disney"


@dataclass(frozen=True)
class BuiltInAvatar:
    #: Upstream's bare name, exactly as its `avatar` resource spells it —
    #: `raccoon`, and a premium name may carry a space.
    #:
    #: The spaces are not a tidiness question. The device looks an avatar up by
    #: this exact string, so an underscored name misses the lookup and the
    #: celebration silently does not play. Verified against upstream's own
    #: catalogue on 2026-08-18.
    name: str
    #: `default` (always available) or `disney` (the wire/DB `kind` value for
    #: the premium set, gated on the household add-on).
    kind: str
    #: Upstream's own id for this avatar — the device joins the `avatar`
    #: relationship to `included` on it. Captured, not invented, so a document
    #: of ours is byte-comparable with a capture.
    id: int
    #: Where the picker sorts it; upstream numbers these in tens.
    display_position: Optional[int] = None
    #: The file stem, when upstream's file disagrees with upstream's name.
    #: `dinosaur` ships as `avatar_dino.png`; a multi-word name is underscored
    #: on disk while spaced on the wire. The name is what the device celebrates
    #: on, the stem is only where the bytes live.
    file: Optional[str] = None

    @property
    def slug(self) -> str:
        """The file stem on disk, which carries upstream's prefix."""
        prefix = "disney" if self.kind == KIND_DISNEY else "avatar"
        return f"{prefix}_{self.file or self.name.replace(' ', '_')}"

    @property
    def label(self) -> str:
        """`comet sprout` -> `Comet Sprout`, for a picker."""
        return self.name.replace("_", " ").title()

    def urls(self) -> dict[str, str]:
        """
        Relative paths per size, the form the database and the browser want.

        Relative because `assets.py` says so: the device gets these made
        absolute on `asset_base`, the browser resolves them against whatever
        host is serving the app, and storing absolute is what stranded avatars
        the first time.
        """
        return {key: f"/avatars/{self.slug}.png" if px is None
                     else f"/avatars/{self.slug}_{px}.png"
                for key, px in SIZES.items()}


#: Everything upstream offers, with upstream's own ids and picker order.
#:
#: The `default` rows are captured from upstream's
#: `GET /api/frames/{id}/categories` on 2026-08-18. The premium rows below are
#: gated on the household add-on; the upstream product populates this tier with
#: a licensed kid-friendly character set whose names and artwork this public
#: repo does not reproduce. Two invented placeholder avatars stand in so the
#: gating mechanism still has test coverage. `kind` is the upstream wire value
#: and is preserved verbatim.
CATALOG: tuple[BuiltInAvatar, ...] = (
    BuiltInAvatar("raccoon", KIND_DEFAULT, 37),
    BuiltInAvatar("unicorn", KIND_DEFAULT, 38),
    BuiltInAvatar("lab", KIND_DEFAULT, 39),
    BuiltInAvatar("husky", KIND_DEFAULT, 40),
    BuiltInAvatar("elephant", KIND_DEFAULT, 41),
    BuiltInAvatar("dinosaur", KIND_DEFAULT, 42, file="dino"),
    BuiltInAvatar("cat", KIND_DEFAULT, 43),
    BuiltInAvatar("bunny", KIND_DEFAULT, 44),
    BuiltInAvatar("beagle", KIND_DEFAULT, 45),
    BuiltInAvatar("bear", KIND_DEFAULT, 46),

    BuiltInAvatar("comet", KIND_DISNEY, 147, 90),
    BuiltInAvatar("sprout", KIND_DISNEY, 148, 10),
)

_BY_NAME = {a.name: a for a in CATALOG}
#: Also indexed by file stem, so a stored `avatar_url` can be matched back to
#: its catalogue entry without the caller knowing which form it holds.
_BY_SLUG = {a.slug: a for a in CATALOG}


def get(name: Optional[str]) -> Optional[BuiltInAvatar]:
    """
    A catalogue entry by name (`comet`), file stem (`disney_comet`), or the
    underscored spelling of a spaced name (`comet_tail`).

    The last form is why this is not a dict lookup. Upstream's name carries a
    space, the file does not, and callers reasonably hold either: the web
    picker round-trips whatever it was given, and a stored `avatar_url` only
    ever has the stem. Accepting both here keeps that choice from becoming a
    404, while `name` on the wire stays exactly what upstream says it is.
    """
    key = (name or "").strip().lower()
    return (_BY_NAME.get(key)
            or _BY_SLUG.get(key)
            or _BY_NAME.get(key.replace("_", " ")))


def available(*, disney: bool) -> list[BuiltInAvatar]:
    """
    What this household may choose from.

    The premium set is withheld rather than shown-and-refused: an avatar that
    cannot be picked is not a feature preview, it is a control that does
    nothing. The frame's own add-on screen is where it gets switched on.
    """
    return [a for a in CATALOG if disney or a.kind != KIND_DISNEY]


def from_url(url: Optional[str]) -> Optional[BuiltInAvatar]:
    """
    The catalogue entry a stored `avatar_url` refers to, if any.

    An uploaded picture returns None — it is a real file with no catalogue
    entry, and callers use that to tell "chose a built-in avatar" from
    "uploaded a photo".
    """
    if not url:
        return None
    stem = url.rsplit("/", 1)[-1]
    for suffix in (".png", ".jpg", ".jpeg", ".webp"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    # A sized file (`disney_comet_112`) belongs to the same entry as its
    # original; strip the pixel suffix before matching.
    for px in sorted({p for p in SIZES.values() if p}, reverse=True):
        if stem.endswith(f"_{px}"):
            stem = stem[: -len(f"_{px}")]
            break
    return _BY_SLUG.get(stem)


def identifier(avatar: BuiltInAvatar) -> int:
    """
    The id this avatar takes in a JSON:API document.

    Upstream's own, so a document of ours can be diffed against a capture
    without an id map in between.
    """
    return avatar.id


def visible(url: Optional[str], *, disney: bool) -> Optional[BuiltInAvatar]:
    """
    The catalogue entry a stored `avatar_url` refers to, if the household may
    see it.

    Same withholding rule as `available`, applied on the way out rather than on
    the way in: a household that turned the add-on off stops being told that a
    stored avatar belongs to the premium (`kind == "disney"`) set, which is
    what switches the device's premium behaviour (celebrations included) back
    off with it.

    An uploaded picture returns None here as it does from `from_url` — it has
    no catalogue entry to advertise.
    """
    found = from_url(url)
    if found is not None and found.kind == KIND_DISNEY and not disney:
        return None
    return found



@lru_cache(maxsize=1)
def _animations() -> dict[str, list[dict[str, Any]]]:
    """
    The captured celebration records, keyed by upstream's avatar name.

    Data, not code: `reference/reward-animations.json` is a transcription of
    what upstream serves, and the loader deliberately does no interpreting.
    A missing file is not an error — a deployment that never mirrored the
    artwork should serve empty lists and lose the celebration, not 500 on
    every profile request.
    """
    from .config import settings                     # late: config imports us
    try:
        with Path(settings.reward_animations_file).open(encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    return {name: entry.get("reward_animations", [])
            for name, entry in raw.items()
            if not name.startswith("_") and isinstance(entry, dict)}


def reward_animations(avatar: BuiltInAvatar) -> list[dict[str, Any]]:
    """
    What the device should play when this avatar's profile redeems a reward.

    Empty for every stock avatar — that is upstream's own answer, not a gap in
    ours: the raccoon in the reference capture carries `reward_animations: []`.
    """
    return _animations().get(avatar.name, [])


def playable_reward_animations(avatar: BuiltInAvatar) -> list[dict[str, Any]]:
    """
    `reward_animations`, minus any whose artwork is not on this server.

    No artwork ships with the repository, so on most installs every file is
    absent. Offering the device an `asset_url` that 404s gains nothing; an
    empty list makes the redeem dialog fall back to its plain celebration,
    which is the graceful answer.
    """
    from .config import settings                     # late: config imports us
    root = Path(settings.animation_dir).expanduser()
    return [w for w in reward_animations(avatar)
            if w.get("file") and (root / w["file"]).is_file()]
