"""
Asset URLs, and who each form is for.

Photos and avatars are fetched by two very different clients:

* **The device** only ever talks to `app.ourskylight.com`, a name it resolves to
  us through a DNS override. It needs an **absolute** URL on `asset_base`,
  because it has no notion of "the host that served this JSON".
* **The browser** is on whatever hostname the web app is served from —
  `localhost:8791` in development, `skylight.example.com` in production. An
  absolute URL on `asset_base` sends it to Skylight's *real* API, where the
  image does not exist. This is exactly why avatars appeared to upload fine and
  then never rendered.

So the database stores the **relative** path and each surface renders the form
its own client can resolve. Storing absolute also meant a change to
`asset_base` silently stranded every existing row, which relative fixes for
free.
"""
from __future__ import annotations

from typing import Optional

from .config import settings


def absolute(path: Optional[str]) -> Optional[str]:
    """Relative -> absolute on `asset_base`. For the device."""
    if not path:
        return None
    if path.startswith(("http://", "https://")):
        return path                      # already absolute, or an external URL
    return f"{settings.asset_base}{path}"


def relative(url: Optional[str]) -> Optional[str]:
    """
    Absolute-on-our-own-asset-base -> relative. For the browser.

    Rows written before this module existed hold absolute URLs, so normalise on
    read rather than requiring a migration. A genuinely external URL is left
    alone — it is not ours to rewrite.
    """
    if not url:
        return None
    base = settings.asset_base
    if base and url.startswith(base):
        return url[len(base):] or "/"
    return url


# ---------------------------------------------------------------------------
# capability URLs for media
# ---------------------------------------------------------------------------
#
# `GET /media/...` takes no credentials and cannot be made to. The slideshow
# fetches these as plain image URLs, the same way it fetches them from
# Skylight's CDN, and the device has nowhere to put a bearer token on an
# `<img>`-shaped request. So the URL has to *be* the capability.
#
# Until this existed the URL was `/media/` plus the filename as dropped, which
# means the drop folder's own names were the access-control list. Phones name
# their photos `IMG_4517.jpeg`; that is a four-digit space, and with no
# throttling in front of it a full sweep takes about eight minutes. On the LAN
# that cost nothing. Published through a tunnel it is the household's whole
# photo library, EXIF GPS included.
#
# The signature is a keyed MAC of the media-relative name, so it is stable
# across restarts and reingests without anything being stored per asset: the
# same file always has the same URL, which is what lets `sync_media` keep
# reconciling on `asset_url`.

import base64
import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path

_log = logging.getLogger("skylight_local")

#: Length of the signature segment. 16 url-safe base64 characters is 96 bits of
#: the MAC -- far past guessing, and short enough to keep the URL readable.
SIG_LEN = 16

_key_cache: Optional[bytes] = None


def _key_path() -> Path:
    """
    Where a generated key is kept: beside the database.

    Not in `media_dir`. That folder is the user's, is reconciled by
    `sync_media`, and is the thing most likely to be synced or shared around.
    """
    url = settings.database_url
    marker = "sqlite+aiosqlite:///"
    if url.startswith(marker):
        return Path(url[len(marker):]).expanduser().resolve().parent / "media_url.key"
    return Path("./media_url.key").resolve()


def media_key() -> bytes:
    """
    The signing key, in order of preference.

    `SKYLIGHT_MEDIA_URL_KEY`, then `SKYLIGHT_SECRET_KEY`, then a random key
    generated once and kept beside the database. The fallback matters: an
    operator who upgrades without setting anything must still get unguessable
    URLs, and must get the *same* ones after a restart -- a key that changed on
    every boot would 404 every asset the frame had already cached.
    """
    global _key_cache
    if _key_cache is not None:
        return _key_cache
    for configured in (settings.media_url_key, settings.secret_key):
        if (configured or "").strip():
            _key_cache = hashlib.sha256(
                b"skylight-media-url|" + configured.strip().encode()).digest()
            return _key_cache
    path = _key_path()
    try:
        if path.is_file():
            raw = path.read_text(encoding="utf-8").strip()
            if raw:
                _key_cache = hashlib.sha256(
                    b"skylight-media-url|" + raw.encode()).digest()
                return _key_cache
        raw = secrets.token_urlsafe(32)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw, encoding="utf-8")
        os.chmod(path, 0o600)
        _log.info("media: generated a URL signing key at %s", path)
        _key_cache = hashlib.sha256(b"skylight-media-url|" + raw.encode()).digest()
        return _key_cache
    except OSError:
        # A read-only data directory must not take photos down. Fall back to a
        # process-lifetime key: URLs stay unguessable, and the cost is that the
        # device re-fetches after a restart.
        _log.error("media: cannot persist a URL key at %s; using a "
                   "process-lifetime key. Set SKYLIGHT_MEDIA_URL_KEY to fix "
                   "this properly.", path)
        _key_cache = secrets.token_bytes(32)
        return _key_cache


def media_signature(name: str) -> str:
    """The capability segment for a media-relative name (`disney/x.jpg`)."""
    mac = hmac.new(media_key(), name.strip("/").encode("utf-8"),
                   hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode()[:SIG_LEN]


def media_signature_ok(sig: str, name: str) -> bool:
    """Constant-time check of a signature against a name."""
    return hmac.compare_digest(sig or "", media_signature(name))


def media_path(name: str) -> str:
    """
    The path a client should be given for a media-relative name.

    `quote(safe="/")` is applied by the caller so a sub-folder stays a path.
    """
    return f"/media/{media_signature(name)}/{name.strip('/')}"


def unsign_media(path: Optional[str]) -> Optional[str]:
    """
    A `/media/...` path (signed or not) -> the media-relative name.

    Tolerates the unsigned form so that anything reading an old row -- and the
    migration that rewrites them -- keeps working.
    """
    if not path:
        return None
    rest = (relative(path) or "").removeprefix("/media/")
    if not rest:
        return None
    head, _, tail = rest.partition("/")
    if tail and len(head) == SIG_LEN and media_signature_ok(head, tail):
        return tail
    return rest
