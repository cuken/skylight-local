# Driving skylight-local from a script or an agent

Written for an LLM agent, or anyone automating against a running deployment.
It answers, in order: which API, how to authenticate, what you are allowed to
do, what exists, and the four ways this system will surprise you.

## There are two APIs. Use `/api/v1`.

| | `/hq/...` | `/api/v1/...` |
|---|---|---|
| Who it is for | the Skylight wall panel | humans in a browser, and you |
| Auth | HTTP Basic, a frame's bind token | `Authorization: Bearer …` |
| Shape | JSON:API (`data`/`included`/`meta`) | plain JSON objects |
| Stability | fixed by the shipped app — cannot change | ours |

`/hq` exists to satisfy an app we do not control; its request and response
shapes are transcriptions of captured traffic. Automating against it means
holding a device credential and reproducing JSON:API by hand, for no benefit.

**Use `/api/v1`.** Everything below is that API.

## Authenticating

The provider is chosen by `SKYLIGHT_WEB_AUTH` on the server. Both forms end as
the same header: `Authorization: Bearer <token>`.

**`oidc` — Keycloak, how a deployment runs.** Automation gets its own
confidential client with a service account (see [webapp.md](webapp.md#5-automation-optional)),
never a person's login, and exchanges its secret for a token:

```bash
TOKEN=$(curl -s "$ISSUER/protocol/openid-connect/token" \
  -d grant_type=client_credentials \
  -d client_id="$CLIENT_ID" -d client_secret="$CLIENT_SECRET" \
  | jq -r .access_token)

curl -s -H "Authorization: Bearer $TOKEN" "$BASE/api/v1/lists"
```

`$ISSUER` is the realm URL (`https://<keycloak>/realms/<realm>`), `$BASE` the
app origin. Supply the client id and secret from wherever that deployment keeps
its secrets; never hard-code them into a script or a commit.

Tokens are short-lived — mint one per run rather than caching across sessions,
and re-mint on a `401` before concluding anything is wrong.

**`static` — one shared token in `SKYLIGHT_WEB_TOKEN`.** Local development and
break-glass. Send it as the bearer directly; there is no exchange step.

`GET /api/v1/auth/config` is unauthenticated and tells you which mode a
deployment is in, and the issuer and client id if it is `oidc`.

## What you are allowed to do

Ask, rather than inferring it from your credential:

```bash
curl -s -H "Authorization: Bearer $TOKEN" "$BASE/api/v1/me"
# {"subject": "...", "roles": [...], "capabilities": [...],
#  "household_id": 1, "profile": null}
```

| Capability | Covers |
|---|---|
| `read` | every `GET` |
| `write` | calendar, tasks, lists, meals, photos |
| `redeem` | spend stars a profile has already earned |
| `manage_rewards` | author or delete a reward |
| `adjust_points` | mint or destroy stars outright |
| `manage_household` | frames, activation codes, unclaimed profiles |
| `manage_any_profile` | act on a profile belonging to somebody else |

The `skylight-parent` realm role grants all but the last; `skylight-member`
grants `read`, `write` and `redeem`. `manage_any_profile` is deliberately not a
parent power — a profile carries that person's connected calendar credentials,
and seniority is not ownership. Only the break-glass `static` credential holds
it.

`profile: null` is ordinary. A service account is nobody: it has no "you" to
default a task's assignee or a reward's recipient to, so pass those explicitly.

## Errors

Every `/api/v1` failure is the same shape:

```json
{"error": {"code": "forbidden", "message": "…", "field": "ends_at"}}
```

`field` appears on validation failures and names the offending input. Read the
distinction between the two auth failures rather than retrying blindly:

- **401** — the credential is missing, malformed, expired, or from a client the
  server does not accept. Re-mint the token once; if it persists, the
  deployment's configuration is wrong, not your request.
- **403** — the credential is real and lacks the capability. Retrying will
  never work. `GET /api/v1/me` will tell you what you are short of.

A `403` on *every* endpoint including reads usually means an authenticated
account with neither realm role, which the API reports rather than degrading to
an empty read-only session — an empty app invites the conclusion that the data
is gone.

## What exists

`GET /openapi.json` is the authoritative, always-current list — 73 operations —
and `/docs` renders it. The map below is for orientation.

| Domain | Endpoints |
|---|---|
| identity | `/me`, `/auth/config`, `/household` |
| calendar | `/calendar_events` (`?after=&before=`), `/source_calendars`, `/calendar_accounts`, `/sync_status` |
| tasks | `/chores` (`?after=&before=`), `/chores/{id}/status` |
| lists | `/lists`, `/lists/{id}/items`, `/lists/items/{id}` |
| meals | `/recipes`, `/recipes/import`, `/recipes/{id}/add_to_grocery_list`, `/meals/sittings`, `/meals/categories` |
| rewards | `/rewards`, `/rewards/{id}/redeem`, `/reward_points`, `/reward_points/adjust`, `/reward_points/{profile}/history` |
| people | `/profiles`, `/profiles/{id}/avatar`, `/profiles/reorder` |
| photos | `/albums`, `/photos` |
| devices | `/frames`, `/activation_codes`, `/frames/{id}/release` |
| ops | `/admin/refresh`, `/status_reports` |

Dates and times are ISO 8601 strings; `Z` is accepted and normalised. An event
is `{"summary", "starts_at", "ends_at", "all_day", "location", "description",
"rrule", "category_ids"}` — recurrence is RFC 5545, the same as the device
speaks.

## Worked example: add items to a list

```bash
AUTH="Authorization: Bearer $TOKEN"

# Find it. `kind` is "shopping" or "to_do"; the grocery list the panel treats
# as special is the one with "default_grocery_list": true.
curl -s -H "$AUTH" "$BASE/api/v1/lists" | jq '.[] | {id, label, kind}'

LIST=$(curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -X POST "$BASE/api/v1/lists" \
  -d '{"label": "Kindergarten Supplies", "kind": "shopping"}' | jq -r .id)

# One request per item. `section` is optional and free text; items without one
# sort first.
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -X POST "$BASE/api/v1/lists/$LIST/items" \
  -d '{"label": "4 boxes of crayons - 24 count"}'

# Checking an item off is a status change, not a delete — a delete loses it.
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -X PATCH "$BASE/api/v1/lists/items/$ITEM" -d '{"status": "completed"}'
```

## The four things that will surprise you

**1. Write through the API or the panel will not notice.**

The device caches aggressively and does not poll: it refetches a domain only
when pushed. Every successful `POST`/`PATCH`/`PUT`/`DELETE` through `/api/v1`
sends that push — a middleware in `main.py` maps the path to a status, and
lists and rewards send richer incremental payloads from their own routers.

So: **never write the SQLite file directly.** A row inserted behind the API is
invisible on the panel until the app restarts, and the symptom ("my change did
not show up") points nowhere near the cause. If you have already done it,
`POST /api/v1/admin/refresh` will push, and `GET /api/v1/admin/refresh` reports
whether the last delivery actually succeeded.

**2. Nothing here is scratch data.**

A deployment is somebody's household: the lists are their groceries, the
calendar is their week, the star balances are a child's. Deleting a list
deletes its items with it, and `reward_points/adjust` mints or destroys stars
that were earned. Prefer additive operations, name what you create so a human
can recognise it, and confirm before deleting or renaming anything you did not
create in the same run.

**3. Time-ranged reads are windowed, and the window is silent.**

`GET /calendar_events` and `GET /chores` without `after`/`before` return a
default window of the last 7 days and the next 45 — not everything. Nothing in
the response says so, so "the calendar is empty after October" is a question
you asked badly, not an answer. Pass both bounds whenever the range matters.
Recurring series are expanded into occurrences inside the window, so an event
appears once per occurrence rather than once with an `rrule`.

**4. The household is implicit.**

There is no household id in any path or body: every request acts on the one
your credential resolves to, and an id belonging to another household is a
`404`, never someone else's data. So ids are only meaningful within a
household — do not carry them between deployments, and re-read `/lists` (or
whichever collection) at the start of a run rather than reusing an id you
learned earlier.

## Locally

```bash
SKYLIGHT_WEB_AUTH=static SKYLIGHT_WEB_TOKEN=local-dev-token \
  uvicorn skylight_local.main:app --reload
curl -H "Authorization: Bearer local-dev-token" localhost:8000/api/v1/lists
```

Point a scratch database at `SKYLIGHT_DB` and seed it (`python -m
skylight_local.cli init-household`, then `seed`) rather than developing against
a household. `SKYLIGHT_REFRESH_COMMAND` unset means the push layer is inert, so
nothing you do locally reaches a real panel.
