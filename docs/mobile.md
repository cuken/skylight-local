# The phone app

Skylight's phone app (`com.skylightframe.mobile`) talks to a **different API
surface** from the frame, against the same host. This is what skylight-local
serves it, and how to point a phone at it.

The contract itself — 33 method+path pairs captured from the real service with
app 2.18.0 behind mitmproxy — is `reference/MOBILE-API.md`. This document is
about the implementation.

## Three surfaces, not two

| | `/hq` | `/api` | `/api/v1` |
|---|---|---|---|
| client | the frame | Skylight's phone app | our own web app |
| addressed by | the credential (`/hq/frames/{name}` is advisory) | **numeric frame id** | the principal's household |
| shape | JSON:API | JSON:API | plain JSON |
| ids on the wire | strings | strings | integers |
| errors | `{"detail": {"errors": [...]}}` | `{"detail": {"errors": [...]}}` | `{"error": {...}}` |
| auth | `auth.current_frame` — a device token | `mobileauth.current_user` — a person | `webauth.current_household` |
| may it change? | **no** | **no** | yes, it's ours |

`/hq` and `/api` are both reverse-engineered and both load-bearing. The same
rule applies to each: never reshape one to suit anything else.

**The difference between them is addressing, not domain.** Nearly every `/api`
resource is one `/hq` already serves, so `routers/mobile_resources.py` resolves
the frame and then calls the `/hq` handler function. That is deliberate —
completion in particular has a history (#217, #219, #224) that a second
implementation under a second path would come apart on.

Where the two genuinely differ, the difference lives in exactly one place:

* `serializers_mobile.py` — the frame, device, user, message and task-box
  resources, whose attribute sets are not the frame's.
* `serializers_mobile.as_mobile_statuses` — a chore's `status` is `complete` on
  `/api` and `completed` on `/hq`. Both captures say so, and
  `services.chores.STATUS_SYNONYMS` already recorded the same split on input.

## Signing in

OAuth 2.0 authorization code + PKCE, in a browser. This is a **third** flow
alongside the frame's device grant, and all three share `POST /oauth/token`,
which dispatches on `grant_type`.

```
phone   GET  /oauth/authorize?client_id=skylight-mobile
                             &redirect_uri=skylight-family://welcome
                             &scope=everything
                             &code_challenge_method=S256&code_challenge=…
             → 302 to Keycloak
browser …signs in at the realm…
        GET  /oauth/callback?code=…&state=…
             → 302 skylight-family://welcome?code=…
phone   POST /oauth/token   grant_type=authorization_code&code_verifier=…
             → {access_token, token_type: "Bearer", expires_in: 86400,
                refresh_token, scope, created_at}
```

The redirect target is a **custom scheme**, not https. The authorize endpoint
has to be willing to send a browser there; the allowlist in
`SKYLIGHT_MOBILE_REDIRECT_URIS` (matched exactly, never by prefix) is what keeps
that from being an open redirect that hands out authorization codes.

### There is no second account store

The person authenticates at Keycloak — the same realm, the same roles
(`skylight-parent` / `skylight-member`) the web app uses. We are a broker:
`/oauth/authorize` sends the browser to the realm, `/oauth/callback` exchanges
the code, verifies the token with `oidc.verify` and reads roles from it, and
only then mints *our* authorization code for the app.

`models.User` is a **projection** of that identity, not a credential store. It
has no password column and never should: it exists so the identity has a stable
numeric id for `/api/user` and `sender_id` to hang off. Deleting a row logs
somebody out; it does not delete an account, because we do not hold one.

That is the answer to #245. The phone app did not need a third auth system, it
needed an adapter onto the one that was already there.

The captured flow shows `GET /auth/session/new` and `POST /auth/session` (a
server-rendered Rails login page) between authorize and the redirect. **Those
are not part of the contract** — the app opens the authorize URL in a browser
and waits for the custom-scheme redirect, and never reads what happens in
between. So we send it to Keycloak instead.

### Keycloak setup

One change to the realm: add

```
https://skylight.example.com/oauth/callback
```

to the **redirect URIs** of the `skylight-web` client. That client is public and
this leg uses PKCE, so no secret is involved.

Reusing the SPA's client is the default and is not laziness — `oidc.verify`
checks `azp` against a closed set, so a *different* client would also have to be
named in `SKYLIGHT_OIDC_EXTRA_CLIENT_IDS` or every sign-in would be rejected as
"issued to a different client". Set `SKYLIGHT_MOBILE_OIDC_CLIENT_ID` only if you
want a separate one, and then set that too.

### Development, and the tests

With `SKYLIGHT_WEB_AUTH=static`, `/oauth/authorize` redirects to a small
server-rendered form at `/auth/session/new` that takes `SKYLIGHT_WEB_TOKEN` as
the password. It exists so the whole PKCE flow can be driven end to end without
a realm, which is what makes it testable — `tests/conftest.py`'s `phone` fixture
signs in through it for real rather than inserting a token row.

**Under `SKYLIGHT_WEB_AUTH=oidc` that form 404s.** It would otherwise be a
password field on the public origin accepting the break-glass credential.

## Settings

| Variable | Default | What it is |
|---|---|---|
| `SKYLIGHT_MOBILE_CLIENT_IDS` | `skylight-mobile` | `client_id` values `/oauth/authorize` serves |
| `SKYLIGHT_MOBILE_REDIRECT_URIS` | `skylight-family://welcome` | where a code may be delivered, matched exactly |
| `SKYLIGHT_MOBILE_OIDC_CLIENT_ID` | `SKYLIGHT_OIDC_CLIENT_ID` | the realm client the browser leg uses |
| `SKYLIGHT_MOBILE_OIDC_CLIENT_SECRET` | — | only if that client is confidential |
| `SKYLIGHT_MOBILE_OIDC_SCOPES` | `openid profile email` | |
| `SKYLIGHT_MOBILE_TOKEN_TTL` | `86400` | access-token lifetime, as captured |
| `SKYLIGHT_MOBILE_CODE_TTL` | `300` | how long an authorization code stays redeemable |

`SKYLIGHT_PUBLIC_BASE` is what `/oauth/callback` is built from — the origin a
**browser** reaches us on, never `SKYLIGHT_ASSET_BASE`.

## Pointing a phone at it

The app has a hardcoded base URL of `https://app.ourskylight.com`, so it needs
the same DNS override the frame uses, and a certificate the phone trusts. There
is **no certificate pinning** — a CA in the system store is enough, which is
what made the original capture possible without patching the APK.

## `/api` never reaches the passthrough

Anything with no local handler is normally forwarded to the real
`app.ourskylight.com`, which is this project's migration model and is right for
`/hq`: a frame holds credentials the real service would accept.

`/api` is guarded instead. A phone signed in here holds a bearer token **we**
minted, so upstream can only 401 — the forwarded request cannot succeed, while
still handing Skylight the token, the path and the body of whatever the app was
doing. And an unexpected 401 is the answer most likely to convince a client its
session is dead, so the fallback fails in the shape of broken auth.

An unknown `/api/…` therefore answers **501** with the passthrough's own error
body, which is exactly what it already answered under `SKYLIGHT_PASSTHROUGH=0`
— the flag does not change this surface's contract either way.

## The write surface

The capture recorded five writes, because driving an app through its screens is
mostly reading. The rest were established by **asking the real service** over
this same OAuth flow, against a throwaway test account — see
`reference/MOBILE-API-WRITES.md` for the method and every measurement.

That is a weaker claim than the capture and worth holding in mind: it proves
what the server *accepts*, not what the app *sends*.

Two things from it that no amount of care would have guessed:

**"Done" has two spellings on one API.** A chore is `"complete"`; a list item is
`"completed"`, and sending a list item `"complete"` is a 500 upstream. Only
chores are remapped (`serializers_mobile.as_mobile_statuses`), and only chores
have ever needed it — `services.lists.update_item` already speaks the phone's
vocabulary exactly.

**One domain object, several resource types.** A frame is `frame` in the
collection, `approved_viewer_frame` from an update and `authenticated_frame` on
`/hq`; a profile is `category` in the collection and `category_detail` from an
update. `serializers_mobile.retype` stamps the name the surface uses rather than
each serialiser growing a mode argument.

Smaller ones, all reproduced: `POST /rewards` answers **201** where every other
create answers 200 and requires `category_ids`; `DELETE …/task_box/items/{id}`
answers **204**; sittings are addressed only by instance; `chores/search` and
`calendar_events/search` take **`search_query`**, not `q`; countdowns require
`timezone` and nudges require both `after` and `before`.

Reward authoring is deliberately **not** gated on `device_can_edit_rewards`.
That flag asks whether the *panel* may author rewards and is off by default
precisely because upstream keeps authoring in the phone app (#114) — applying it
here would reproduce the restriction in the one place it was never meant to.

## Coverage

`reference/MOBILE-API-CLIENT.md` is the app's own API client, extracted from the
Expo **web** build of the same codebase — 134 method+path pairs, with the body
keys it actually sends. It is the authority, and the strongest of the three
sources: a capture only sees the screens somebody drove, and a probe only sees
what the server tolerates.

**102 of 134 served. Every read is served; all 32 gaps are writes.** That split
is the rule, not a coincidence:

* **A read** we do not serve hits the `/api` guard and answers 501, and an app
  that reads a 501 as a dead session is the failure this surface exists to
  avoid. So every read is answered — with the empty collection where the
  feature does not exist here, which is what the real service returns for an
  account with none.
* **A write** we have no domain for is *supposed* to 501. One that accepted a
  body and did nothing would show the household success and let them find out
  later that the edit never happened.

`tests/test_mobile_more.py` holds that line: it reads the inventory and fails if
any read goes unserved, or if coverage drops.

## What is not implemented

All writes, all for features this server has no domain for. Named here rather
than left to be discovered:

* **The AI-draft workflow** — `auto_creation_intents` and its `created_*`
  approvals. We have a cousin: Magic Import (#138) builds `ImportBatch` /
  `DraftItem` rows through the same propose-then-approve shape. Wiring one onto
  the other is a piece of design, not an adapter, and a guess would put a
  half-working approve button in front of somebody's calendar.
* **Device provisioning** — `devices` create/delete/reset, and alarms. A
  `Frame` row *is* the device here, so creating or deleting one from a phone is
  a design question rather than an endpoint. **Pairing is served**, though:
  minting an activation code and approving a device grant by `user_code` both
  work, because both already existed — `frames.bind` consumes the one and
  #177's "Add a Device" approval is the other.
* **Sharing and multi-user** — `users` invite/approve/remove,
  `transfer_to_new_user`, `share_token_redemptions`, `copy_to_frames`. Reading
  the household's users *is* served; inviting is not, because there is no
  invitation concept here.
* **Sidekick** (`assistant_household`), **nudges** writes, **photo comments**,
  **buddy characters**, **Apple calendar linking** (#59 — the `caldav` provider
  is not yet CalDAV), `purchase_metadata`.
* **The AI-draft workflow**, above — skipped deliberately in favour of Magic
  Import rather than for want of a contract.

* **The redeem body** is now known and is **nothing**: `redeemReward` posts no
  body at all. We still accept `/hq`'s `category_id` for a reward that names no
  owner, which is a superset rather than a guess.
* **`month_in_review`, `nudges`, `auto_creation_intents`, `webcal_accounts`.**
  Routed upstream and served here as the empty collection (or `null`) the real
  service returns for an account with none — which is every account here,
  because none of those subsystems exists. That is the true answer, not a stub,
  and it keeps the app's screens off the `/api` guard where a 501 could read as
  a broken session.
* **Anything that would need billing.** `/api/user` reports
  `plus_billing_provider: null` rather than the capture's `"stripe"`. Safe, and
  not a guess: that string is absent from the app bundle, so nothing branches
  on it.
* **Confirmed absent upstream**, so not gaps at all: `alarms`, `comments`,
  `likes`, `notifications`, `family_members`, `users`, `purchases`,
  `subscriptions`, `share_token_redemptions`, `linked_task_groups`,
  `habit_trackers`, `buddy_character`, the `created_*` drafts. The
  bundle-derived list in `reference/MOBILE-API-bundle-extract.md` overstates the
  gap — those strings are screen paths or other prefixes.

## Three fields the app never reads

Worth recording, because they are in the capture and their absence here looks
like an oversight otherwise. `bulk_features`, `trial_days_remaining` and
`ab_test_group` — the entire `meta` block the real service puts on
`GET /api/frames` — **do not appear anywhere in the app's 18 MB Hermes bundle**,
in either snake_case or camelCase. A raw byte search settles that conclusively
for an absence, however the string table packs.

`bulk_features` had only its key name captured and never a value, so
reproducing it would have meant inventing a shape for a key nothing looks at.
The whole block is omitted instead.

To repeat the check:

```bash
unzip -p ~/Downloads/com.skylightframe.mobile_2.18.0-*.apkm base.apk > base.apk
unzip -p base.apk assets/index.android.bundle > bundle
grep -c bulk_features bundle          # 0
```
