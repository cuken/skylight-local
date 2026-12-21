# The web app

A browser front end for the household, served at `/app` from the same container
as the device API, behind `skylight.example.com`.

It talks to `/api/v1` — a household-scoped, plain-JSON surface that is **not**
`/hq`. `/hq` is the reverse-engineered device contract and must not be reshaped
to suit a browser; see CONTRIBUTING.

## Signing in

Two providers, selected by `SKYLIGHT_WEB_AUTH`:

| | |
|---|---|
| `static` | one shared secret in `SKYLIGHT_WEB_TOKEN` (or `_FILE`). Development, and the break-glass path when the identity provider is down. Everyone who has it is a parent. |
| `oidc` | Keycloak. Real accounts, and the parent/member split actually means something. |

**Empty means closed.** The `static` provider with no secret rejects every
request rather than admitting everyone.

The browser asks `GET /api/v1/auth/config` — the one unauthenticated route on
`/api/v1` — to learn which mode is running. That is why the same bundle works
in both, and why switching is a redeploy rather than a rebuild.

## Setting up Keycloak

Only the `master` realm exists on a fresh install. Do **not** build against it.

### 1. Realm

Use a realm of your own, called `home` in these examples. If you already run
one for other self-hosted apps, add a client to it rather than standing up a
second realm to keep in step.

### 2. Client

Create a client:

- **Client ID**: `skylight-web`
- **Client authentication**: **off** — this is a public client. A browser
  cannot keep a secret, so it does not get one; PKCE is what protects the flow.
- **Standard flow**: on. Direct access grants: off. Service accounts: off.
- **Valid redirect URIs**: `https://skylight.example.com/app/`
  (add `http://localhost:5173/` for local development)
- **Valid post logout redirect URIs**: the same
- **Web origins**: `https://skylight.example.com` (and `http://localhost:5173`)

PKCE with `S256` is already supported by the realm — confirmed against the
discovery document — and the front end always sends a challenge.

### 3. Roles

Create two **realm** roles:

- `skylight-parent` — everything
- `skylight-member` — read, calendar/tasks/lists/meals writes, and redeeming
  rewards, but **not** authoring rewards, adjusting star balances, or managing
  profiles, frames and activation codes

That split is not invented for the web app. It is the same boundary the two
device flags already encode (`device_can_edit_rewards`,
`device_can_adjust_points`), which exist because a wall panel has no per-user
identity — whoever walks past it is "the device".

A user with **neither** role gets a 403 explaining which role is missing, not a
read-only session: authenticated-but-entitled-to-nothing is nearly always a
misconfigured realm, and showing an empty app invites the conclusion that the
data is gone.

### 4. Users

Create a user per person and assign one of the two roles.

### 5. Automation (optional)

Scripts and agents get their own identity rather than borrowing a person's:

```bash
python3 tools/setup-keycloak.py --service-account          # skylight-parent
python3 tools/setup-keycloak.py --service-account member   # or less
```

That creates **`skylight-automation`** — a *confidential* client with client
authentication **on**, service accounts **on**, and standard flow and direct
access grants **off** — grants its service account the role, and prints the
client id and secret. Tokens come from the `client_credentials` grant:

```bash
TOKEN=$(curl -s https://auth.example.com/realms/home/protocol/openid-connect/token \
  -d grant_type=client_credentials \
  -d client_id=skylight-automation -d client_secret=… | jq -r .access_token)
curl -H "Authorization: Bearer $TOKEN" https://skylight.example.com/api/v1/lists
```

The alternative — enabling the password grant on `skylight-web` and giving
automation a user account — was rejected: it makes every user in the realm
reachable by password from anywhere, to solve a problem that is not about
users. A service account has no password to phish and rotates without anyone
changing their login.

Its `azp` is its own client id, so the server has to be told to accept it
(next step); the run also skips re-pushing the `skylight-web` definition, so
minting a credential can never revert a redirect URI and log the household out.

### 6. Point the server at it

```yaml
SKYLIGHT_WEB_AUTH: oidc
SKYLIGHT_OIDC_ISSUER: https://auth.example.com/realms/home
SKYLIGHT_OIDC_CLIENT_ID: skylight-web
SKYLIGHT_OIDC_EXTRA_CLIENT_IDS: skylight-automation   # omit if you skipped 5
```

`SKYLIGHT_OIDC_EXTRA_CLIENT_IDS` is a comma-separated allowlist checked against
`azp` alongside `SKYLIGHT_OIDC_CLIENT_ID`. It cannot turn the check *on* by
itself: with no `SKYLIGHT_OIDC_CLIENT_ID` there is no check at all, which is
the pre-existing "not configured" behaviour.

`SKYLIGHT_OIDC_AUDIENCE` is optional. Keycloak realms differ on whether the
client id lands in `aud`; leave it unset unless the realm is configured to put
a specific audience there, because `azp` is checked regardless and is the claim
that actually identifies the client that obtained the token.

## How verification works

Locally, on every request — signature against the realm's JWKS, then the
registered claims. There is no introspection round trip, because that would put
Keycloak on the critical path of every API call and turn a hiccup into a
household-wide outage.

Two things are pinned rather than inferred:

- **RS256.** Never read from the token's own header. That is how `alg: none`
  and "HS256 signed with the public key" work, and both have tests.
- **`azp`, not just `aud`.** A token minted for a different client in the same
  realm can carry an acceptable audience.

JWKS is cached for `SKYLIGHT_OIDC_JWKS_TTL` (default 15 minutes), and an
unknown `kid` forces one immediate refetch — so a key rotation recovers without
waiting out the cache.

## Tokens in the browser

Both the access token and the refresh token are held **in memory only**. Not
`localStorage`, not a cookie — they die with the tab. An XSS that can read
storage steals a credential at rest; one that has to exfiltrate live from a
closure is a meaningfully smaller prize.

Holding a refresh token at all is a deliberate revision. The first version kept
none, reasoning that a long-lived credential does not belong in a browser —
which conflated the credential with *where it is stored*. Without one,
Keycloak's default five-minute access token means a full redirect every five
minutes, and iframe silent-renew is unreliable now that third-party cookies are
restricted across subdomains. In memory it renews cleanly and still dies with
the tab.

Renewal is single-flight: several queries hitting a stale token would otherwise
each start their own refresh, and Keycloak rotates refresh tokens — the losers
would present one already spent. A refresh that is rejected drops the session
rather than retrying, because only a fresh login can fix it.

`sessionStorage` holds only the PKCE verifier and the state parameter, both
single-use and both worthless once the redirect completes.

## Staying signed in

The access token lives in memory and dies with the page, so a reload has nothing
to present. That used to land on the sign-in screen — whose only button asked
for nothing and bounced straight through, because Keycloak's own session was
still alive.

`auth.loginSilently` now asks with **`prompt=none`**: answer from the existing
session, or refuse outright and never render a form. A refusal comes back as
`login_required` and is treated as an outcome, not an error, so it falls through
to the sign-in screen rather than a red banner. A per-tab flag stops a refusal
looping, and is cleared as soon as a session exists.

Nothing new is stored to make this work. That is the point: the alternative is
keeping a refresh token in `localStorage`, where an XSS can read it. Here the
credential stays in Keycloak's own httpOnly cookie, which script cannot touch.

**How long it lasts is a realm setting.** `ssoSessionIdleTimeout` and
`ssoSessionMaxLifespan` on the realm were raised here to **7 days** from the
defaults of 30 minutes and 10 hours. Each silent re-auth also resets the idle timer, so ordinary use
keeps the session alive indefinitely; the seven days is what covers coming back
after a break.

> **Remember me does not work here, and it is worth writing down why.**
>
> The obvious narrower fix is to leave the realm defaults alone and raise only
> `ssoSessionIdleTimeoutRememberMe`, so one app opts in and the rest of the realm
> is untouched. It cannot work when sign-in is brokered to Google: Keycloak's **Remember me**
> checkbox lives on its own username/password form, and sign-in here is brokered
> to Google. The social button bypasses that form, so the session is never
> flagged remember-me and the remember-me timeouts are never consulted. The
> values are set to 7 days as well, purely so the two schemes cannot disagree —
> nothing reaches them.

So this is realm-wide, and that is a real cost: every other app that
authenticates against the same realm now holds week-long sessions too.
Chosen over keeping a refresh token in `localStorage`, which would have scoped
the change to this app at the price of putting a long-lived credential where
script can read it. Previous values were `1800` / `36000` if they need
restoring.

## If Keycloak is down

Nobody can sign in to the web app. **The frame is unaffected** — it
authenticates through `current_frame`, which none of this touches.

To get back in, set `SKYLIGHT_WEB_AUTH=static` with a token and redeploy. That
is the reason the static provider still exists.

## Building

```bash
cd web && bun install && bun run dev     # proxies /api to 127.0.0.1:8791
bun run build                            # static files into web/dist
```

Bun rather than Node. The
image builds the same way in an `oven/bun` stage; the runtime layer ships only
the static output.

---

# External calendar accounts

Connecting a real Google account, rather than pasting a secret `.ics` URL.
Issues #56, #57 and #60.

## What is stored, and what is not

Their Google **password is never seen by this server**. The connect flow sends
the browser to `accounts.google.com`; we receive an authorization code back and
exchange it.

What *is* stored is a **refresh token** — a long-lived, standing grant to read
and (for a two-way source) change that calendar. That is unavoidable: syncing at
3am with nobody logged in *is* acting on someone's behalf while they are absent,
and that needs a stored credential by definition.

So it is encrypted at rest with Fernet, keyed from `SKYLIGHT_SECRET_KEY` — which
lives in the environment, **not** on the data volume. Without a key the connect
flow refuses rather than falling back to plaintext: a database that is backed up
regularly would hold a plaintext token not once but in every snapshot from
then on. Rotation is a
comma-separated list, newest first: decrypt with any, encrypt with the first.

Keycloak does not remove this. It answers "who is this browser"; it says nothing
to Google. Brokering the Google tokens through Keycloak's identity provider is
possible but ties calendar sync to Keycloak being up and scopes the token to a
login session — the wrong shape for a job that runs when nobody is logged in.

## Google Cloud setup

Do these in order. Step 1 gates step 6, and step 4 is the one that silently
breaks things weeks later.

**1. Verify your domain (`example.com` here) in Google Search Console.** Add a
*Domain* property, take the TXT record it offers, add it at your DNS provider,
verify. This is needed
because the consent screen only accepts redirect URIs under an **authorized
domain**, and authorized domains must be verified. The hostname resolving
LAN-only does not matter — TXT verification reads the record, it never connects.

**2. New project**, then **APIs & Services → Library → Google Calendar API →
Enable**.

**3. Google Auth Platform → Branding**: app name, support email, authorized
domain `example.com`, developer contact.

**4. Audience → External**, then **Publish app → In production.**

> A project left in *Testing* issues refresh tokens that **expire after seven
> days**. Sync works perfectly, then dies weekly, and it looks like a bug here.
> The publishing status must read **In production**.

Expect a "Google hasn't verified this app" interstitial on first consent —
correct for an unverified app with sensitive scopes, and clicked through with
**Advanced → Go to …**. It does not affect refresh-token lifetime.

**5. Data Access → Add scopes:**

| scope | why |
|---|---|
| `.../auth/calendar.events` | read **and write** events — `two_way` writes back |
| `.../auth/calendar.readonly` | `calendarList.list`, for the calendar picker |

We deliberately do **not** request `openid`/`email`. The primary calendar's `id`
*is* the account's address, so the account can be labelled without widening the
consent screen for nothing.

**6. Clients → Create client → Web application**, with two redirect URIs:

```
https://skylight.example.com/api/v1/calendar_accounts/callback
http://localhost:8000/api/v1/calendar_accounts/callback
```

The localhost one allows local verification before deploying; localhost is
exempt from both the HTTPS and authorized-domain rules. Leave **Authorized
JavaScript origins** empty — this is a server-side code flow and the browser
never holds the client secret.

## Environment

```
SKYLIGHT_SECRET_KEY=...            # or _FILE; generate below
SKYLIGHT_GOOGLE_CLIENT_ID=...
SKYLIGHT_GOOGLE_CLIENT_SECRET=...  # or _FILE
SKYLIGHT_PUBLIC_BASE=https://skylight.example.com
SKYLIGHT_SYNC_ENABLED=1
SKYLIGHT_SYNC_INTERVAL_MINUTES=15
```

```bash
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

`SKYLIGHT_PUBLIC_BASE` is the origin the **browser** uses. Not `asset_base` —
that one is `app.ourskylight.com`, the name the *device* resolves to us through
a DNS override, and handing it to Google would be rejected.

## Two sync buttons, on purpose

`POST /api/v1/source_calendars/{id}/sync` takes `?full=true`, and the UI needs
both:

- **Sync now** — incremental. Honours only *stated* deletions, because a page
  saying "these three changed" is not a claim that the calendar holds three
  events. Cheap, and the everyday case.
- **Resync from scratch** — drops the cursor and re-enumerates. Slower, briefly
  rewrites every event, and is **the only mode that repairs drift**.

Without the second one, a calendar that has gone wrong stays wrong however many
times you press the first, and people reasonably conclude the app is broken.

## `410 GONE` is not an error

Google expires sync cursors routinely. The server drops the cursor and
re-enumerates, which self-heals. It must never surface as a failure and
**never** as *needs reauth* — otherwise people disconnect and reconnect healthy
accounts and lose their calendar-to-profile mappings. Genuine reauth is a dead
*refresh* token, which flips the account to `needs_reauth` and stops retrying.

## What `two_way` means now

It used to mean "mark the imported events editable" with nothing writing
anything back — you could edit an event and watch the next sync revert it. Now:

- It is accepted **only** on a linked account whose provider implements
  write-back, and only for a calendar you actually have write access to.
  `ics`, `webcal` and `caldav` are refused with a message saying why.
- Edits queue in `calendar_writebacks` and are pushed by the scheduler. Queued,
  not inline: an edit on a wall panel must not fail because Google is
  unreachable, and must not be lost because the internet is down.
- A pending row **blocks the inbound path** for that event, so a poll landing
  between the edit and the push cannot revert it.
- A `412` means someone changed it in Google since we last read it. **Upstream
  wins** — the local change is dropped and recorded on the source's `last_error`.
- **Deleting a two-way event deletes it from the real Google calendar.** That is
  outward-facing and irreversible.

`default_for_new_events` finally does something: an event created on the frame
or in the web app joins that source and is pushed to it.

## The zero-integration path still works

Google, Apple and Outlook all publish a secret iCal URL, and the `ics` provider
takes one with no OAuth, no console setup and no credentials at rest. It is
read-only and refreshes on Google's schedule (hours), and the URL is itself a
secret granting read access — so it is not "nothing stored", just something
weaker. It remains the honest fallback if the console work turns out to be more
trouble than it is worth.

## Who a linked account belongs to

`services.profiles.may_manage` established the rule; linked calendar accounts
are the case it was written in anticipation of, and they follow it exactly.

A `calendar_account` records the profile that connected it, and
`services.calendar_accounts.may_manage` resolves three cases in order:

1. **It is theirs** — the person who connected it, whatever their role.
2. **Nobody claimed it** — connected before profiles were linked, so it belongs
   to the household and ordinary `manage_household` applies.

Anything else is refused, **including for a parent and including the
break-glass credential** — the one place this is stricter than the profile rule.

The `static` override exists so a broken *profile* link can be repaired, and a
profile is household data. A linked account is not: it is a standing grant to
one person's calendar, and the operations it guards spend that grant. Discovery
in particular enumerates the calendars its owner deliberately chose *not* to
import, which a shared secret has no business reading.

That would leave no recovery path for an account whose owner is gone — so there
is no such account. **Deleting a profile disconnects the calendar accounts it
owned**: revoked upstream, credentials dropped, imported events removed. Not
reassigned to whoever inherits the chores, because a refresh token is a grant to
*that person's* calendar and moving it is not a transfer anybody consented to.

So connecting a calendar needs `write`, not `manage_household`. Requiring a
parent would mean either nobody else can sync their own calendar, or a parent
ends up holding everybody's credentials — and the second is precisely what the
rule exists to prevent.

**Visibility and authority are separate.** Everyone in the household sees that
an account exists and reads the events it imports — the calendar on the wall is
shared, that is the entire point. `manageable: false` on the listing is what
tells the UI to show it without offering the buttons. Hiding it instead would
make its events appear to come from nowhere.

The same rule reaches `source_calendars`: `GET` is open to the household,
`PATCH` / `DELETE` / `sync` follow the owner of the account behind the calendar.
