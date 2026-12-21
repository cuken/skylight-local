# The phone app's API — the write half

`MOBILE-API.md` is a **capture**: mitmproxy watching app 2.18.0 driven through
its nine screens. Driving screens is mostly reading, so it recorded 33 pairs of
which only five were writes.

This file is the other half, and it was gathered a different way: by **asking
the real service directly**, over the same OAuth flow the app uses, against a
throwaway test account. No
emulator, no proxy. Every line below is a measured response, on 2026-08-20.

Not a capture, and the distinction matters: this proves what the **server**
accepts, not what the **app sends**. Where the two could differ — a field the
server tolerates but the app never sets — this is the looser statement.

## How a route is told from a non-route

An unrouted path answers

```json
404 {"status":404,"error":"Not Found"}
```

while a routed one answers 200/201/204, or 400/422 with its own error body.
That discriminator is what makes the whole method work: the surface can be
mapped without mutating anything, and only the confirmed-routed paths need a
real write to pin down.

## Two spellings of "done", on one surface

The single most dangerous finding here, and not inferable from anything:

| resource | value | wrong value |
|---|---|---|
| chore | `"complete"` | `"completed"` |
| list item | `"completed"` | `"complete"` → **500** |

`PATCH …/list_items/{i} {"status":"complete"}` is an Internal Server Error.
The chore endpoint wants exactly the value the list-item endpoint rejects.

The list-item body is **flat**: `{"list_item": {...}}` is accepted and silently
ignored, as are `{"checked": true}` and `{"completed": true}` — they return 200
and change nothing, which is worse than an error.

## Writes

### Chores

```
PATCH|PUT /api/frames/{f}/chores/{id}          200   meta: [reward_points]
```

Note the `meta` on a plain edit carries `reward_points` only. The captured
*completion* response carries `reward_points` **and** `milestones_achieved`.

### List items

```
POST   /api/frames/{f}/lists/{l}/list_items                 200
PATCH  /api/frames/{f}/lists/{l}/list_items/{i}             200   {"status":"completed"} | {"label":…}
PUT    /api/frames/{f}/lists/{l}/list_items/{i}             200
DELETE /api/frames/{f}/lists/{l}/list_items/{i}             200   returns the deleted list_item
DELETE /api/frames/{f}/lists/{l}/list_items/bulk_destroy    200   returns the parent list
PATCH  /api/list_items/{i}                                  —     NO ROUTE
```

**`MOBILE-API.md` says "deletion is bulk-only — there is no single-item
DELETE". That is true of what the app was seen to send, and false of the
service**: the single-item route exists and returns the deleted item. Items are
addressable only through their list; the flat `/api/list_items/{i}` does not
exist.

### Lists, profiles, frames, devices

```
PATCH /api/frames/{f}/lists/{l}          200   type=list
PATCH /api/frames/{f}/categories/{id}    200   type=category_detail   <- not `category`
PATCH /api/frames/{f}                    200   type=approved_viewer_frame
PUT   /api/frames/{f}/settings           —     NO ROUTE  (that is the /hq spelling)
PATCH /api/frames/{f}/devices/{id}       200   type=device
```

Three different resource types for a frame across this API — `frame` in the
collection, `approved_viewer_frame` from an update, `authenticated_frame` on
`/hq`. Do not assume one.

### Calendar events

```
POST      /api/frames/{f}/calendar_events        200   type=calendar_event
PATCH|PUT /api/frames/{f}/calendar_events/{id}   200
DELETE    /api/frames/{f}/calendar_events/{id}   200
```

### Rewards

```
POST   /api/frames/{f}/rewards              201   requires category_ids
PATCH  /api/frames/{f}/rewards/{id}         200
DELETE /api/frames/{f}/rewards/{id}         200
POST   /api/frames/{f}/rewards/{id}/redeem  400   routed; body not yet pinned down
```

`POST /rewards` answers **201**, where every other create here answers 200.
Without `category_ids` it is `422 {"errors":["Category ids is required."]}` — a
reward belongs to somebody.

### Meals

```
POST   /api/frames/{f}/meals/sittings                        200   requires meal_category_id
DELETE /api/frames/{f}/meals/sittings/{id}/instances/{date}  200
DELETE /api/frames/{f}/meals/sittings/{id}                   —     NO ROUTE
```

Sittings are addressed **by instance**, never by id alone — the same shape `/hq`
uses. `POST` returns `data` as a **list**, not an object, unlike every other
create on this surface.

### Task Box

```
GET    /api/frames/{f}/task_box/items        200
POST   /api/frames/{f}/task_box/items        200   {"summary": …}  type=task_box_item
DELETE /api/frames/{f}/task_box/items/{id}   204
```

The write `MOBILE-API.md` records as uncaptured. The JSON:API type really is
`task_box_item`.

**The Task Box ships seeded**, which is why the captured account had "Laundry"
in it. A fresh account carries 17 defaults:

```
Laundry, Dishes, Clean room, Vacuum, Take out trash, Clean bathroom,
Set the table, Clear the table, Put away toys
Make bed 🛏️, Brush teeth 🪥, Shower 🚿, Bath 🛁, Homework 📝,
Skincare 🧴, Wash face 🧽, Do hair 🪞
```

The nine chores carry no emoji and `routine: false`; the eight personal-care
ones carry an emoji and `routine: true`.

## Reads the capture missed

Routed, and not in `MOBILE-API.md`:

```
GET /api/frames/{f}/calendar_events/countdowns   422   (/hq implements this)
GET /api/frames/{f}/chores/search                422   (/hq implements this)
GET /api/frames/{f}/calendar_events/search       422
GET /api/frames/{f}/household_config             200   (/hq implements this)
GET /api/frames/{f}/month_in_review              200
GET /api/frames/{f}/nudges                       422
GET /api/frames/{f}/auto_creation_intents        200
GET /api/frames/{f}/webcal_accounts              200
GET /api/plus_permissions                        200
```

## Correction: "confirmed absent" was wrong

An earlier revision of this file listed a dozen paths as **confirmed absent**,
on the strength of `GET /api/frames/{f}/<name>` answering `404 Not Found`. That
conclusion does not follow, and `MOBILE-API-CLIENT.md` — extracted from the
app's own web build — shows why: **they exist at a different depth.**

```
comments, likes, all_likes   →  /frames/{f}/messages/{id}/comments|likes|all_likes
alarms                       →  /frames/{f}/devices/{id}/alarms
family_member                →  /frames/{f}/categories/{id}/family_member
buddy_character              →  /frames/{f}/categories/{id}/buddy_character
users, share_token_redemptions → /frames/{f}/users, /frames/{f}/share_token_redemptions
created_events / created_items / created_lists / created_recipes
                             →  /frames/{f}/auto_creation_intents/{id}/…
```

Probing proves a path is not routed **at the shape you asked for**. It cannot
prove a feature is absent, because it cannot tell you where else to look. The
absence results in this file are sound for the exact paths tested and were
over-read into a claim about the product.

The bundle-derived list in `MOBILE-API-bundle-extract.md` was closer to right
than the probe was: those strings were real, and the probe's failure to route
them was a failure of guessing the nesting.

## Repeating this

Use the credentials of a Skylight account you own (a throwaway one is best).
Sign in with the flow in `docs/mobile.md`, then call `/api/…` with the bearer
token.

**Send a real `User-Agent`.** With urllib's default the edge answers 403 before
Rails sees the request — the same kind of edge filter `oidc.py` documents
for an identity provider behind Cloudflare. That 403 looks exactly like a permissions problem and
is not one.

Name scratch objects `zz-probe-*`, and sweep for them afterwards: a create whose
response shape surprises you will leave one behind.
