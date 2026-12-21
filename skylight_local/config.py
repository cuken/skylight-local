"""Runtime configuration. Everything overridable by environment variable."""
from __future__ import annotations
import logging
import os
from pathlib import Path
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _secret(name: str, default: str = "") -> str:
    """
    Read a secret from `NAME`, or from the file named by `NAME_FILE`.

    The `_FILE` form is what lets a Docker secret supply the value: the
    alternative is putting it in a compose file, which is often committed
    to a repository. A shared credential in git is a credential you cannot
    rotate without a commit, and one that outlives its usefulness in history.
    """
    path = os.environ.get(f"{name}_FILE")
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            # Deliberately not fatal, and deliberately not silent: an
            # unreadable secret leaves the value empty, and an empty web token
            # means the web API is closed. Failing shut is the right direction.
            logging.getLogger("skylight_local").error(
                "could not read %s_FILE=%s; %s is unset", name, path, name)
            return default
    return os.environ.get(name, default)


@dataclass
class Settings:
    # Where unimplemented endpoints go. Set to "" to disable passthrough entirely
    # (useful in tests and once migration is complete).
    upstream_base: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_UPSTREAM", "https://app.ourskylight.com"
        )
    )
    #: Forward requests this server does not implement to `upstream_base`,
    #: carrying the device's own credentials. Off by default: with it on, a
    #: frame or phone signed in to a real Skylight account would send that
    #: account's token to the real service for anything we do not answer.
    #: Turn it on (`SKYLIGHT_PASSTHROUGH=1`) only while migrating a device
    #: whose upstream account you own and want to keep reaching.
    passthrough: bool = field(default_factory=lambda: _bool("SKYLIGHT_PASSTHROUGH", False))

    #: The commit this image was built from, baked in at build time (#213).
    #:
    #: So that **production can be asked what it is running** over plain HTTP,
    #: by anything, without deploy credentials. The CI check that exists to
    #: catch "main moved but production did not" could not do its job without
    #: this: it depended on the deploy job, and the CI did not schedule a job
    #: whose `needs:` failed — an unscheduled job then reports `success` in the
    #: commit status, so the one check meant to prove a deploy happened was
    #: green precisely when it had not. Asking the running service is the only
    #: answer that cannot be green by omission.
    #:
    #: "dev" outside the image, which is the honest answer for a working tree.
    build: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_BUILD", "dev"))

    # LaunchDarkly Android bootstrap override.  In the image the JSON is copied
    # to /opt/skylight; the repository path keeps local development and tests
    # useful without an environment variable.
    feature_flags_file: str = field(default_factory=lambda: os.environ.get(
        "SKYLIGHT_FLAGS_FILE",
        str(Path(__file__).resolve().parent.parent / "reference" / "flags.json")))
    feature_flags_host: str = field(default_factory=lambda: os.environ.get(
        "SKYLIGHT_FLAGS_HOST", "clientsdk.launchdarkly.com").lower())
    feature_flags_stream_host: str = field(default_factory=lambda: os.environ.get(
        "SKYLIGHT_FLAGS_STREAM_HOST", "clientstream.launchdarkly.com").lower())

    database_url: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_DB", "sqlite+aiosqlite:///./skylight.db"
        )
    )

    # Serve `cal_plus` rather than `basic`. Our server, our entitlement.
    plus_enabled: bool = field(default_factory=lambda: _bool("SKYLIGHT_PLUS", True))

    # Upstream the device is read-only for rewards: they are created and edited
    # in the phone app only. That's a deliberate parental-control boundary, so
    # we keep it — a device-authenticated request can list and redeem rewards
    # but not create, edit or delete them unless this is turned on.
    device_can_edit_rewards: bool = field(
        default_factory=lambda: _bool("SKYLIGHT_DEVICE_CAN_EDIT_REWARDS", False)
    )

    # Adjusting a star balance by hand is a *separate* and strictly larger power
    # than authoring a reward: it mints or destroys stars directly, including
    # someone else's. The panel hangs on a wall and has no per-user identity —
    # whoever walks past it is "the device" — so this is off by default too, and
    # kept as its own flag because "redeem-only" and "may correct balances" are
    # genuinely different trust levels.
    device_can_adjust_points: bool = field(
        default_factory=lambda: _bool("SKYLIGHT_DEVICE_CAN_ADJUST_POINTS", False)
    )

    # ---- web app -----------------------------------------------------------
    # Which principal provider answers `/api/v1`. `static` is one shared secret
    # (tests, local dev, break-glass when the IdP is down); `oidc` is Keycloak.
    # See webauth.py.
    web_auth: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_WEB_AUTH", "static")
    )

    # The `static` provider's secret. **Empty means the web API is closed**, not
    # open — an unconfigured deployment must reject, because an accidentally
    # open household API on a LAN is not a failure anyone notices in time.
    web_static_token: str = field(
        default_factory=lambda: _secret("SKYLIGHT_WEB_TOKEN")
    )

    # ---- OIDC (Keycloak) ----------------------------------------------------
    # Only consulted when SKYLIGHT_WEB_AUTH=oidc. The issuer is the realm URL;
    # everything else (JWKS, endpoints) is read from its discovery document, so
    # a realm move is one setting.
    oidc_issuer: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_OIDC_ISSUER", "").rstrip("/"))
    #: The `aud` we require. Keycloak puts the client id here for access tokens
    #: issued to that client; leave empty to accept any audience (and rely on
    #: `azp` instead), which some realm configurations need.
    oidc_audience: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_OIDC_AUDIENCE", ""))
    #: The public client the SPA uses. Checked against `azp`, which is what
    #: actually identifies the client that obtained the token.
    oidc_client_id: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_OIDC_CLIENT_ID", ""))
    #: Further clients whose tokens are accepted, comma-separated, on top of
    #: `oidc_client_id`. This is how a *service account* gets in: a confidential
    #: client with `serviceAccountsEnabled` obtains its own token, so its `azp`
    #: is its own client id and the single-value check below would reject it.
    #:
    #: The alternative was enabling the password grant on the SPA client and
    #: giving automation a user account, which turns a browser-only client into
    #: one that accepts passwords for *every* user in the realm. Naming the
    #: extra clients keeps the check a closed set: unset, nothing changes.
    oidc_extra_client_ids: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_OIDC_EXTRA_CLIENT_IDS", ""))
    #: How long a fetched JWKS is reused. Short enough that a key rotation
    #: recovers on its own; an unknown `kid` also forces an immediate refetch.
    oidc_jwks_ttl: float = field(
        default_factory=lambda: float(
            os.environ.get("SKYLIGHT_OIDC_JWKS_TTL") or 900))
    #: Realm roles granting each capability set.
    oidc_parent_role: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_OIDC_PARENT_ROLE", "skylight-parent"))
    oidc_member_role: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_OIDC_MEMBER_ROLE", "skylight-member"))

    # ---- the phone app's OAuth (#254) --------------------------------------
    # Skylight's phone app signs in with the *browser* authorization-code flow
    # plus PKCE, which is a different grant from the frame's device
    # authorization (`/oauth/authorize_device`). Both exist; see
    # `services/mobile_auth.py`.

    #: `client_id` values `/oauth/authorize` will serve, comma-separated. The
    #: real app sends `skylight-mobile`; a shell we build ourselves would add
    #: its own here rather than reusing the app's identity.
    mobile_client_ids: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_MOBILE_CLIENT_IDS", "skylight-mobile"))

    #: Redirect URIs we will send an authorization code to, comma-separated and
    #: matched **exactly**. A custom scheme on purpose — the captured app uses
    #: `skylight-family://welcome`, not https — so the authorize endpoint has to
    #: be willing to 302 somewhere a browser cannot fetch. An allowlist is what
    #: keeps that from being an open redirect that hands out codes.
    mobile_redirect_uris: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_MOBILE_REDIRECT_URIS", "skylight-family://welcome"))

    #: The Keycloak client we authenticate the person against. Defaults to the
    #: SPA's client (`oidc_client_id`), which is the intended setup: add
    #: `{public_base}/oauth/callback` to its redirect URIs and nothing else
    #: changes. Set this only if the phone flow needs its own client.
    #:
    #: **Whatever it is, `oidc.verify` has to accept it** — its `azp` check is a
    #: closed set — so a distinct client must also appear in
    #: `SKYLIGHT_OIDC_EXTRA_CLIENT_IDS`. Reusing the SPA's client makes that
    #: true for free.
    mobile_oidc_client_id: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_MOBILE_OIDC_CLIENT_ID", ""))
    #: Only needed if that client is confidential. A public client with PKCE —
    #: which is what a browser leg should be — needs none.
    mobile_oidc_client_secret: str = field(
        default_factory=lambda: _secret("SKYLIGHT_MOBILE_OIDC_CLIENT_SECRET"))
    mobile_oidc_scopes: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_MOBILE_OIDC_SCOPES", "openid profile email"))

    #: Access-token lifetime. 86400 in the capture, with a refresh token — the
    #: app does not re-authorise on a cold start, so refresh has to work and
    #: this expiring is routine rather than a sign-in.
    mobile_token_ttl_seconds: int = field(
        default_factory=lambda: int(
            os.environ.get("SKYLIGHT_MOBILE_TOKEN_TTL") or 86400))
    #: How long an issued authorization code stays redeemable. Short by
    #: design: it crosses a custom-scheme redirect and is redeemed immediately.
    mobile_code_ttl_seconds: int = field(
        default_factory=lambda: int(
            os.environ.get("SKYLIGHT_MOBILE_CODE_TTL") or 300))

    # ---- external calendar accounts (#56/#57/#60) ---------------------------
    #: Fernet key(s) protecting stored provider credentials, newest first,
    #: comma-separated. **Unset means credentials cannot be stored at all** and
    #: the connect flow fails — deliberately, because the alternative is putting
    #: a standing grant to somebody's calendar into every backup in plaintext.
    #: See crypto.py.
    secret_key: str = field(
        default_factory=lambda: _secret("SKYLIGHT_SECRET_KEY"))

    #: The origin the *browser* uses to reach us, which is what the OAuth
    #: redirect URI is built from. Not `asset_base`: that one is the origin the
    #: DEVICE resolves to us via DNS override, and a provider would reject it.
    public_base: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_PUBLIC_BASE", "http://localhost:8000").rstrip("/"))

    #: Kroger, and so Harris Teeter (#137). Self-serve credentials from
    #: developer.kroger.com; the catalogue works on these alone, the cart also
    #: needs a household to consent through the browser.
    kroger_client_id: str = field(
        default_factory=lambda: _secret("KROGER_CLIENT_ID"))
    kroger_client_secret: str = field(
        default_factory=lambda: _secret("KROGER_CLIENT_SECRET"))

    google_client_id: str = field(
        default_factory=lambda: _secret("SKYLIGHT_GOOGLE_CLIENT_ID"))
    google_client_secret: str = field(
        default_factory=lambda: _secret("SKYLIGHT_GOOGLE_CLIENT_SECRET"))
    #: Space-separated. `calendar.events` is read *and write* — write-back is in
    #: scope (#56's `two_way` resolution) — and `calendar.readonly` is what
    #: `calendarList.list` needs so the UI can offer a calendar picker.
    google_scopes: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_GOOGLE_SCOPES",
            "https://www.googleapis.com/auth/calendar.events "
            "https://www.googleapis.com/auth/calendar.readonly"))

    #: The background sync loop. Off under tests: an asyncio task that talks to
    #: the network has no business running inside a test process, and #60 wants
    #: the scheduler driven a tick at a time rather than by wall clock.
    sync_enabled: bool = field(
        default_factory=lambda: _bool("SKYLIGHT_SYNC_ENABLED", True))
    #: Default cadence for a source that does not set its own.
    sync_interval_minutes: int = field(
        default_factory=lambda: int(
            os.environ.get("SKYLIGHT_SYNC_INTERVAL_MINUTES") or 15))
    #: How often the loop wakes to look for due sources. Well below the interval
    #: so jitter is meaningful, and cheap — a wake with nothing due is one query.
    sync_tick_seconds: float = field(
        default_factory=lambda: float(
            os.environ.get("SKYLIGHT_SYNC_TICK_SECONDS") or 60))
    #: Backoff ceiling. Six hours: long enough to stop hammering a broken feed,
    #: short enough that a calendar fixed in the morning is working by lunch.
    sync_backoff_cap_minutes: int = field(
        default_factory=lambda: int(
            os.environ.get("SKYLIGHT_SYNC_BACKOFF_CAP_MINUTES") or 360))

    # ---- Pushy-compatible push endpoint (#65) -------------------------------
    #: The hostname the client's Pushy SDK is hard-coded to talk to. Skylight
    #: calls `setEnterpriseConfig("https://skylight-us-east-1.pushy.me", ...)` at
    #: startup, so this is not ours to choose -- it is what DNS must answer for
    #: and what the certificate must carry as a SAN.
    #:
    #: Registration is served ONLY for this Host, so `/register` cannot be
    #: reached through `skylight.example.com` by anything that wanders past.
    pushy_host: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_PUSHY_HOST", "skylight-us-east-1.pushy.me"))

    #: Where refresh notifications are published. Empty falls back to the adb
    #: transport, which stays available deliberately -- see refresh.py.
    mqtt_host: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_MQTT_HOST", ""))
    mqtt_port: int = field(
        default_factory=lambda: int(os.environ.get("SKYLIGHT_MQTT_PORT") or 8883))
    #: Off by default because the normal path is container-to-container on the
    #: Docker network: the broker terminates TLS on 8883 for *devices*, using the
    #: certificate their SDK requires, and listens plain on 1883 for us. That
    #: avoids shipping the private CA into this container to talk to a service
    #: one hop away.
    mqtt_tls: bool = field(default_factory=lambda: _bool("SKYLIGHT_MQTT_TLS", False))
    #: Publisher credentials. Distinct from any device's, and authorised to
    #: publish to every topic rather than subscribe to one.
    mqtt_username: str = field(
        default_factory=lambda: _secret("SKYLIGHT_MQTT_USERNAME"))
    mqtt_password: str = field(
        default_factory=lambda: _secret("SKYLIGHT_MQTT_PASSWORD"))

    # Minutes the device waits between status reports.
    poll_interval_minutes: int = field(
        default_factory=lambda: int(os.environ.get("SKYLIGHT_POLL_MINUTES", "5"))
    )

    # Returned in the frame payload; harmless but the client displays it.
    notification_email: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_NOTIFY_EMAIL", "")
    )

    # Answers GET /hq/frames/timezone, the device's geo-IP lookup at setup.
    # We cannot geo-locate, so these are configurable rather than guessed.
    # lat/lng MUST be numbers: the client declares them as Float (k0) and
    # non-nullable, so a null or a missing value fails the whole response.
    local_timezone: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_TIMEZONE", "America/New_York"))
    local_lat: float = field(
        default_factory=lambda: float(os.environ.get("SKYLIGHT_LAT") or 0))
    local_lng: float = field(
        default_factory=lambda: float(os.environ.get("SKYLIGHT_LNG") or 0))
    local_city: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_CITY", "Local"))
    local_state: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_STATE", ""))
    local_country: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_COUNTRY", "United States"))
    local_country_code: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_COUNTRY_CODE", "US"))

    # Photos. Drop image files in `media_dir` and they become slideshow assets.
    # `asset_base` is the origin the DEVICE uses to fetch them: it must be a
    # host the device already resolves to us, so it defaults to the same
    # hostname the proxy rewrites rather than a LAN IP.
    media_dir: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_MEDIA_DIR",
            os.path.expanduser("~/skylight-photos")))
    asset_base: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_ASSET_BASE", "https://app.ourskylight.com").rstrip("/"))

    #: Key for the unguessable segment in `/media/{sig}/{name}` URLs.
    #:
    #: Media is served without credentials on purpose -- the slideshow fetches
    #: plain image URLs, exactly as it does from Skylight's CDN -- so the URL
    #: itself has to be the capability. Without that the drop folder's own
    #: filenames *are* the access-control list, and a camera roll is
    #: `IMG_4517.jpeg`: a four-digit space anyone can sweep in minutes. Harmless
    #: while this only ever answered on the LAN, and the whole library the
    #: moment it is published (found 2026-08-22, before the tunnel).
    #:
    #: Unset is fine and is the normal case: `assets.media_key()` falls back to
    #: `secret_key`, and failing that generates one next to the database and
    #: keeps it. Set this only to pin the same key across several deployments.
    media_url_key: str = field(
        default_factory=lambda: _secret("SKYLIGHT_MEDIA_URL_KEY"))

    #: Serve `/docs`, `/redoc` and `/openapi.json`.
    #:
    #: Off by default now that this is reachable from outside the LAN. The
    #: schema is not a secret and nothing is authorised by hiding it, but it
    #: does hand a stranger a labelled map of 153 routes -- including which of
    #: them are unimplemented and which take a household id -- for no benefit
    #: to anyone who is not developing against it. Set to 1 in development.
    api_docs: bool = field(default_factory=lambda: _bool("SKYLIGHT_API_DOCS", False))

    #: Burst ceiling on `mark_as_destroyed`, per frame, per window (#112).
    #:
    #: On 2026-08-11 a frame whose local photo cache had been cleared decided
    #: the household's library was gone and destroyed 23 of 25 photos in four
    #: seconds. Nobody deletes 23 photos in four seconds from a wall panel;
    #: a real multi-select is a handful. The ceiling is set above that and well
    #: under a library.
    #:
    #: Deliberately not zero-tolerance and deliberately not silent: the frame
    #: re-asserts its tombstones on later polls, so a refused delete that was
    #: genuine comes back and lands. What it costs a runaway is time, and what
    #: it buys is a log line at the moment it starts.
    destroy_burst_limit: int = field(
        default_factory=lambda: int(os.environ.get("SKYLIGHT_DESTROY_BURST") or 12))
    destroy_burst_window_seconds: int = field(
        default_factory=lambda: int(
            os.environ.get("SKYLIGHT_DESTROY_BURST_WINDOW") or 60))

    # ---- Magic Import over Signal (#287) ------------------------------------
    #: Base URL of the signal-cli bridge, e.g. "http://signal-cli:8080".
    #: Empty disables the whole channel, including the poller.
    signal_api_url: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_SIGNAL_API", "").rstrip("/"))
    #: The bot's own number, in E.164 ("+15551234567"). This is the account
    #: signal-cli is registered as, not the household's.
    signal_number: str = field(
        default_factory=lambda: _secret("SKYLIGHT_SIGNAL_NUMBER"))
    signal_timeout_seconds: float = field(
        default_factory=lambda: float(
            os.environ.get("SKYLIGHT_SIGNAL_TIMEOUT") or 30))
    #: How often to drain the bridge. Signal is a conversation, so this is
    #: much shorter than the mail poll: a person who has just sent a photo is
    #: still holding their phone.
    signal_poll_seconds: float = field(
        default_factory=lambda: float(
            os.environ.get("SKYLIGHT_SIGNAL_POLL") or 5))
    signal_poll_enabled: bool = field(
        default_factory=lambda: _bool("SKYLIGHT_SIGNAL_POLL_ENABLED", True))

    # Profile pictures. **Deliberately not `media_dir`**: that folder is
    # reconciled against the `messages` table by `sync_media`, so an avatar
    # dropped in there would become a slideshow photo.
    avatar_dir: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_AVATAR_DIR",
            os.path.expanduser("~/skylight-avatars")))
    # Premium reward-celebration artwork: animated WebP, one file per entry in
    # `reference/reward-animations.json`. Separate from `avatar_dir` because
    # these are not pictures of anybody — nothing may serve them as a profile
    # picture — and they are large, which is not a thumbnail budget. Supplied by
    # the operator; none ships with this repo. See the reference file's header.
    animation_dir: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_ANIMATION_DIR",
            os.path.expanduser("~/skylight-animations")))
    reward_animations_file: str = field(default_factory=lambda: os.environ.get(
        "SKYLIGHT_REWARD_ANIMATIONS_FILE",
        str(Path(__file__).resolve().parent.parent / "reference"
            / "reward-animations.json")))

    max_avatar_bytes: int = field(
        default_factory=lambda: int(
            os.environ.get("SKYLIGHT_MAX_AVATAR_BYTES") or 4 * 1024 * 1024))

    # How to tell the device its calendar cache is stale. The device only
    # refetches a month after a `calendar_refresh` push, so without this a
    # calendar edit is invisible until the app restarts. See refresh.py.
    #   emulator: adb shell am broadcast -a pushy.me -n com.skylight/... 
    #   frame:    adb -s <ip>:5555 shell am broadcast -a pushy.me -n com.skylight/...
    # Unset -> inert.
    refresh_command: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_REFRESH_COMMAND", ""))
    refresh_debounce_seconds: float = field(
        default_factory=lambda: float(
            os.environ.get("SKYLIGHT_REFRESH_DEBOUNCE") or 2.0))
    # 15s was too tight. The first push after a container restart pays for a
    # cold `adb` server plus connect and authenticate against a device across a
    # zone boundary, which routinely exceeds it -- so the one push most likely
    # to matter (the deploy just changed something) was the one that timed out.
    refresh_timeout: float = field(
        default_factory=lambda: float(
            os.environ.get("SKYLIGHT_REFRESH_TIMEOUT") or 45.0))

    # Diagnostic escape hatch: answer every sync with clear_cache=true. Useful
    # when a client is holding data cached from before a fix and will not let go.
    force_clear_cache: bool = field(
        default_factory=lambda: _bool("SKYLIGHT_FORCE_CLEAR_CACHE", False)
    )

    # ---- Amazon hand-off (#122) --------------------------------------------
    # No credential appears here, because the feature does not use one: we read
    # public search pages to resolve item labels to ASINs, and hand back a URL
    # the household opens themselves. See services/amazon.py for why there is
    # no API to use instead.
    amazon_marketplace: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_AMAZON_MARKETPLACE", "www.amazon.com"))

    # Required, and confirmed the hard way (#133): the identical cart URL adds
    # nothing without it and works with it. The endpoint lives under
    # `/associates/`, so an unattributed request is simply discarded -- silently,
    # with a 200 and an empty cart.
    #
    # The value is **not** checked against a real Associates account: an
    # invented `skylight-20` worked first time. So this defaults to something
    # rather than being required configuration, because a household should not
    # have to sign up for an affiliate programme to fill its own shopping cart.
    #
    # If you *have* an Associates tag, set it -- an add-to-cart is attributable,
    # and attributing your own shopping to a string we made up is at best
    # pointless and at worst credits a stranger who happens to own it.
    amazon_associate_tag: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_AMAZON_ASSOCIATE_TAG", "skylightlocal-20"))

    # Honest, per the house rule `recipe_import` states: identify rather than
    # pretend to be a browser, and treat a block as being told not to fetch.
    #
    # It also works. Amazon's robots.txt does not disallow `/s` for
    # `User-agent: *` (it names ~100 crawlers -- ClaudeBot, GPTBot, Scrapy --
    # and we are not one of them), and search returns 200 under this string:
    # 23 consecutive requests, no captcha, verified 2026-08-11. Amazon does
    # throttle with an intermittent 503 regardless of user agent, which is what
    # `blocked` in the outcomes means and why it is a per-item state rather
    # than a fatal one.
    #
    # Configurable because that throttling could tighten, not because a browser
    # string is the intended setting.
    amazon_user_agent: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_AMAZON_USER_AGENT", "skylight-local/1.0 (+list to cart)"))

    amazon_search_enabled: bool = field(
        default_factory=lambda: _bool("SKYLIGHT_AMAZON_SEARCH", True))

    amazon_max_items: int = field(
        default_factory=lambda: int(
            os.environ.get("SKYLIGHT_AMAZON_MAX_ITEMS") or 50))

    amazon_timeout: float = field(
        default_factory=lambda: float(
            os.environ.get("SKYLIGHT_AMAZON_TIMEOUT") or 12.0))

    upstream_timeout: float = 20.0

    # ---- models (#14, #131, #132) ------------------------------------------
    # The default host for the local provider. A per-household override lives on
    # `llm_accounts.base_url` and wins; this exists so a deployment that already
    # has an Ollama box on the LAN works without anybody visiting Settings.
    #
    # Empty by default and deliberately so: `OllamaProvider.configured()` reads
    # this, and an unset value is what greys the provider out with something
    # actionable rather than offering a control that times out.
    ollama_url: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_OLLAMA_URL", "").rstrip("/"))

    # Generous. Local extraction on a 30B model with CPU offload measured 70-93s
    # per flyer, and Magic Import is a draft queue where nothing waits on the
    # answer — so the failure we care about is giving up on a working request,
    # not being slow.
    # Ollama's default context window is small and counts the image as well as
    # the prompt and the answer, so a photo plus a multi-item extraction runs
    # off the end of it. 16k measured comfortable for a flyer on a 12 GB card.
    llm_num_ctx: int = field(
        default_factory=lambda: int(os.environ.get("SKYLIGHT_LLM_NUM_CTX") or 16384))

    llm_timeout: float = field(
        default_factory=lambda: float(os.environ.get("SKYLIGHT_LLM_TIMEOUT") or 600.0))

    # How long Ollama keeps a model resident after answering. Its own default is
    # 5 minutes, which is shorter than the gap between two shopping trips, so
    # every run paid a cold load — and a load costs more than the per-item
    # budget a caller like shopping-match can reasonably allow. Measured on the
    # LAN box: gemma3:4b takes ~7.5s to load and ~8s to answer, against a 20s
    # per-item timeout. Three items fell back to the catalogue before the model
    # was resident (observed live 2026-08-12).
    #
    # Passed through verbatim, so Ollama's own vocabulary works: a duration
    # string, `0` to unload immediately, `-1` to keep forever.
    llm_keep_alive: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_LLM_KEEP_ALIVE") or "30m")

    # ---- mailbox for Magic Import over email (#138) ------------------------
    # A single mailbox does both directions: IMAP in, SMTP out, one credential.
    # That is why a plain mailbox beat an inbound webhook — a webhook solves
    # half the problem and leaves sending to a second integration.
    #
    # Empty username means the transport is off, and the poller does not start.
    # Failing closed matters here: a half-configured mailbox that silently polls
    # nothing looks identical to one where nobody has emailed yet.
    mail_username: str = field(default_factory=lambda: _secret("SKYLIGHT_MAIL_USERNAME"))
    mail_password: str = field(default_factory=lambda: _secret("SKYLIGHT_MAIL_PASSWORD"))
    mail_imap_host: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_MAIL_IMAP_HOST", "imap.gmail.com"))
    mail_imap_port: int = field(
        default_factory=lambda: int(os.environ.get("SKYLIGHT_MAIL_IMAP_PORT") or 993))
    mail_smtp_host: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_MAIL_SMTP_HOST", "smtp.gmail.com"))
    mail_smtp_port: int = field(
        default_factory=lambda: int(os.environ.get("SKYLIGHT_MAIL_SMTP_PORT") or 587))
    mail_folder: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_MAIL_FOLDER", "INBOX"))

    #: The address households send to, and the base the reply token is built
    #: onto: `import@example.com` becomes `import+<token>@example.com`.
    #: Defaults to the mailbox itself, because Gmail does subaddressing natively
    #: — so the whole feature works before any DNS exists.
    mail_address: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_MAIL_ADDRESS", ""))

    #: How often the poller looks. Magic Import is a draft queue and nobody is
    #: watching a spinner, so this is deliberately unhurried; IMAP servers rate
    #: limit aggressive polling and there is nothing to gain from it.
    mail_poll_seconds: float = field(
        default_factory=lambda: float(os.environ.get("SKYLIGHT_MAIL_POLL_SECONDS") or 120))

    #: Belt and braces against a runaway loop: never process more than this in
    #: one round, so a mailbox that somehow accumulates thousands cannot spend
    #: an afternoon of GPU time before anybody notices.
    mail_max_per_round: int = field(
        default_factory=lambda: int(os.environ.get("SKYLIGHT_MAIL_MAX_PER_ROUND") or 10))

    #: Switch the poller off entirely. Separate from whether a mailbox is
    #: configured, because since #148 that can change at runtime and this
    #: cannot — it is the deployment saying "not on this instance".
    mail_poll_enabled: bool = field(
        default_factory=lambda: _bool("SKYLIGHT_MAIL_POLL_ENABLED", True))

    @property
    def mail_enabled(self) -> bool:
        return bool(self.mail_username and self.mail_password)

    @property
    def mail_from(self) -> str:
        """The address proposals are sent from and replies are built onto."""
        return self.mail_address or self.mail_username

    # ---- geocoding (#197) --------------------------------------------------
    #
    # The frame asks `hq/calendar_events/{id}/geocode` for an event's
    # coordinates so it can fetch that location's weather -- it calls
    # OpenWeatherMap itself, so coordinates are the whole of what we owe it.
    #
    # Off unless a contact string is set, because the one hard requirement of
    # the public Nominatim service is a User-Agent that identifies who is
    # calling. Requests without one are blocked outright, so "enabled" is
    # defined as "we can identify ourselves" rather than a separate flag
    # somebody can turn on into a wall of 403s.
    geocoder: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_GEOCODER", "nominatim"))
    geocoder_url: str = field(
        default_factory=lambda: os.environ.get(
            "SKYLIGHT_GEOCODER_URL", "https://nominatim.openstreetmap.org/search"))
    #: Identifies this deployment to the geocoder. Nominatim's usage policy
    #: requires it and blocks the default library UA; point it at an address a
    #: human answers.
    geocoder_contact: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_GEOCODER_CONTACT", ""))
    geocoder_timeout: float = field(
        default_factory=lambda: float(
            os.environ.get("SKYLIGHT_GEOCODER_TIMEOUT") or 10.0))
    #: ISO country codes the geocoder may answer from, as Nominatim's
    #: `countrycodes`. Not cosmetic: a bare "20010" matched a postcode in San
    #: Sebastián, Spain, and with `us` it resolves to Washington DC — closer to
    #: the real address than the coarse street tail managed. Set empty to search
    #: the world, which is right for a household with events abroad and wrong
    #: for one whose calendar is entirely domestic.
    geocoder_country: str = field(
        default_factory=lambda: os.environ.get("SKYLIGHT_GEOCODER_COUNTRY", "us"))
    #: Nominatim's policy is one request per second. Enforced here rather than
    #: trusted to the cache, because a cold start on a busy calendar would
    #: otherwise burst.
    geocoder_min_interval_seconds: float = field(
        default_factory=lambda: float(
            os.environ.get("SKYLIGHT_GEOCODER_MIN_INTERVAL") or 1.0))

    @property
    def geocoding_enabled(self) -> bool:
        return bool(self.geocoder_contact and self.geocoder_url)

    @property
    def accepted_client_ids(self) -> frozenset[str]:
        """
        The `azp` values `oidc.verify` will accept — the SPA plus any extras.

        Empty means "do not check", which is what an unconfigured
        `oidc_client_id` has always meant; the extras cannot turn the check on
        by themselves, because a set that names only the automation client
        would reject every browser session.
        """
        if not self.oidc_client_id:
            return frozenset()
        extras = (name.strip() for name in self.oidc_extra_client_ids.split(","))
        return frozenset({self.oidc_client_id, *(n for n in extras if n)})


    @property
    def mobile_clients(self) -> frozenset[str]:
        """`client_id` values `/oauth/authorize` serves."""
        return frozenset(
            n.strip() for n in self.mobile_client_ids.split(",") if n.strip())

    @property
    def mobile_redirects(self) -> frozenset[str]:
        """Redirect URIs an authorization code may be sent to."""
        return frozenset(
            n.strip() for n in self.mobile_redirect_uris.split(",") if n.strip())

    @property
    def mobile_idp_client_id(self) -> str:
        """The Keycloak client the phone flow authenticates against."""
        return self.mobile_oidc_client_id or self.oidc_client_id


settings = Settings()
