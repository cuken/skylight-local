# Putting skylight-local on the public internet

Everything here assumes the server stops being LAN-only — a Cloudflare tunnel,
so phones work away from the house. It is a different threat model from the one
this started in, and this page is what changed because of it.

Audited 2026-08-22, before the tunnel.

## What was already right

Worth stating, because it is most of the list and it is why this was a short
job:

- `SKYLIGHT_PASSTHROUGH=0` in production, so nothing is forwarded to Skylight's
  real API with a caller's headers attached.
- The `static` login provider is off under `oidc`, and `/auth/session/new` 404s.
  Sign-in is Keycloak, authorization-code with PKCE.
- No CORS headers, so no origin reflection.
- `/media` path confinement rejects `..` however it is encoded.
- `/api/v1/auth/config` is deliberately not an oracle for whether a secret is
  set.
- Avatar filenames have always been `p{id}-{16 hex}`, which is a capability URL
  by construction.

## What had to change

### Media URLs were the filename

`GET /media/...` takes no credentials and cannot be made to: the slideshow
fetches plain image URLs, exactly as it does from Skylight's CDN. The URL was
`/media/` plus the filename as dropped — so the drop folder's own names were
the entire access-control list, and phones name photos `IMG_4517.jpeg`.

Measured on the live server before the fix: sweeping a sixty-number range found
two of the household's four photos in three seconds, unauthenticated and
unthrottled. A full `IMG_0000`–`IMG_9999` sweep is about eight minutes. The
JPEGs carry EXIF GPS.

The path is now `/media/{sig}/{name}`, where `sig` is a keyed MAC of the name
(`assets.media_signature`). The URL is the capability. A bad signature answers
**404, not 403**, because anything else is the enumeration oracle again.

The key comes from `SKYLIGHT_MEDIA_URL_KEY`, else `SKYLIGHT_SECRET_KEY`, else a
random key generated once and kept beside the database. **The fallback file has
to persist** — a key that changed on every boot would 404 every asset the frame
had already cached.

Existing rows are rewritten on start-up by `db._sign_media_urls`, which is
idempotent and runs every boot.

### A burst ceiling on deletion (#112)

`mark_as_destroyed` had no ceiling. In 2026-08 a frame that had lost its local
photo cache reconciled against its own empty database and destroyed 23 of 25
photos in four seconds; the server took all of them.

`SKYLIGHT_DESTROY_BURST` (default 12) per `SKYLIGHT_DESTROY_BURST_WINDOW`
(default 60s), per frame. Over it: **429 and a loud log line**. Only
*transitions* count, so a frame re-asserting tombstones it has already sent —
which it does on every poll — never trips it.

Files still move to `media/.trash/` rather than being unlinked, so the undo is
still moving them back.

### The schema is no longer served

`/docs`, `/redoc` and `/openapi.json` are off unless `SKYLIGHT_API_DOCS=1`.
Nothing is authorised by hiding them; they were handing a stranger a labelled
map of 153 routes for no benefit to anyone not developing against it.

### Security headers

`nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, HSTS. The
referrer one is load-bearing rather than box-ticking: media URLs are capability
URLs, and a referrer header would hand one to any host a page links out to.

**No CSP.** The SPA's own needs are not catalogued and a guessed policy either
breaks it or is too loose to mean anything. Worth doing properly, separately.

## Still open

- **No rate limiting.** Less alarming than it sounds now that filenames are not
  guessable and there is no password endpoint here — Keycloak owns passwords
  and its own lockout. What remains is plain DoS, which belongs at the edge:
  turn on Cloudflare's rate limiting rather than building one here.
- **The pushy MQTT hooks** (`/pushy/mqtt/{user,acl,superuser}`, `/register`,
  `/devices/auth`) only ever need to be reachable by the broker and the frame,
  both of which are on the LAN. They authenticate on credentials in the body,
  so exposing them is not a hole, but there is no reason to publish them.
  Block the prefix at the tunnel.
- **`/hq/*` likewise.** That is the frame's contract and the frame is on the
  LAN. The phone needs `/api`, `/oauth`, `/media` and `/app`; nothing else has
  to face the internet.
