# The phone app's API

What Skylight's **phone app** asks for, captured from the real service. This is
a different surface from `API-REFERENCE.md`, which documents what the **frame**
asks for — same product, same domain objects, two APIs.

## How this was captured

Phone app **2.18.0** (`com.skylightframe.mobile`), React Native / Expo running
Hermes bytecode v98, on a throwaway Android emulator behind mitmproxy, signed
in to a real Skylight Plus account and driven through all nine sections
(Calendar, Tasks, Rewards, Lists, Meals, Recipes, Photos, Profiles, Sidekick).

**There is no certificate pinning.** A CA in the system store is enough; no
patching of the APK was needed.

Two things that will bite anyone repeating this:

- **mitmproxy buffers response bodies, which breaks Server-Sent Events.** The
  app holds an SSE stream open to LaunchDarkly for feature flags and *awaits it
  before rendering the post-login screen*. With a default mitmproxy the app
  authenticated perfectly and then sat on the login page, looking for all the
  world like broken auth. Set `flow.response.stream = True` for hosts you are
  not recording. The only clue was one line of JS log:
  `[LaunchDarkly] identify timed out after 5 seconds`.
- **The login POST is a form body, so it contains the password in plaintext.**
  Redact at write time, not afterwards.

## The shape of it

Everything is **JSON:API** — `data` / `included` / `relationships` / `meta` —
the same envelope the frame gets. Resources are addressed as
`/api/frames/{numeric_frame_id}/<resource>`, where the frame API uses
`/hq/frames/{frame_name}/…` or a bare `/<resource>` with the frame implied by
the credential. That difference in *addressing* is most of the gap; the domain
objects behind it are the ones skylight-local already serves.

Auth is OAuth 2.0 **authorization code + PKCE** (`S256`) in a browser:

```
GET  /oauth/authorize   client_id=skylight-mobile
                        redirect_uri=skylight-family://welcome
                        scope=everything
                        code_challenge_method=S256
GET  /auth/session/new  → a server-rendered Rails login page
POST /auth/session      → sets a session cookie, 302 back to authorize
POST /oauth/token       grant_type=authorization_code
                        → access_token (Bearer, expires_in 86400), refresh_token
```

The token request also carries `skylight_api_client_device_fingerprint` (a
UUID the app generates and keeps) and
`skylight_api_client_device_platform=android`.

**PKCE is started but never completed.** The app sends `code_challenge` and
`code_challenge_method=S256` on the authorize request and then exchanges the
code *without* `code_verifier` — its bundle carries expo-auth-session's internal
`codeVerifier` field, but the string `code_verifier` appears nowhere in it, so
the value is never serialised into the token request. Upstream issues tokens
anyway. Verified against the real app on 2026-08-20, when a strict check here
refused it with `invalid_grant`; `services.mobile_auth.verify_pkce` now accepts
a missing verifier and still rejects a wrong one.

The frame's device-authorization grant (`/oauth/authorize_device`) is a
*different* flow. Both exist; the phone uses the browser one.

## Endpoints

Generated from the capture. Attribute lists are the real keys observed, so an
absent key means the app never saw it, not that it cannot exist.

### `GET /api/frames`

Observed status: 200, 304

Response `data.attributes`:

```json
{
  "name": "skylight-emu-0000",
  "open_to_public": false,
  "message_viewability": "only_viewable_to_owner",
  "apps": [
    "calendar"
  ],
  "timezone": null,
  "destroyed_at": null,
  "household_name": "skylight-emu",
  "locale": "en",
  "brightness": 255,
  "slideshow_speed": 10,
  "slideshow_style": 0,
  "sleeps_at": null,
  "wakes_at": null,
  "currently_sleeping": false,
  "sleep_mode_on": false,
  "start_sound": false,
  "show_caption": true,
  "show_heart": true,
  "blur_effect": true,
  "current_album_id": null,
  "side_by_side": false,
  "notification_email": "<redacted>",
  "gift_status": "not_a_gift",
  "activated": false,
  "share_token": "<redacted>",
  "activated_at": "2026-08-15T04:10:30.136Z",
  "mine": true,
  "plus": true,
  "trialing": false,
  "trial_expires_at": null,
  "user_created_at": "2026-08-07T01:43:17.905Z",
  "access": "approved",
  "gift_recipient_name": null,
  "feature_bundle": {
    "chores": {
      "enabled": true
    },
    "dinner_plans": {
      "enabled": false
    },
    "lists": {
      "enabled": true
    },
    "countdowns": {
      "enabled": true
    },
    "albums": {
      "enabled": true
    },
    "character_customization": {
      "enabled": true
    },
    "character_accessories": {
      "enabled": true
    },
    "captions": {
      "enabled": true
    },
    "doodles": {
      "enab
```

`relationships`: user, event_notification_setting, devices

`included` types: device

`meta` keys: bulk_features, trial_days_remaining

### `GET /api/frames/calendar`

Observed status: 200, 304

Response `data.attributes`:

```json
{
  "name": "skylight-emu-0000",
  "open_to_public": false,
  "message_viewability": "only_viewable_to_owner",
  "apps": [
    "calendar"
  ],
  "timezone": null,
  "destroyed_at": null,
  "household_name": "skylight-emu",
  "locale": "en",
  "brightness": 255,
  "slideshow_speed": 10,
  "slideshow_style": 0,
  "sleeps_at": null,
  "wakes_at": null,
  "currently_sleeping": false,
  "sleep_mode_on": false,
  "start_sound": false,
  "show_caption": true,
  "show_heart": true,
  "blur_effect": true,
  "current_album_id": null,
  "side_by_side": false,
  "notification_email": "<redacted>",
  "gift_status": "not_a_gift",
  "activated": false,
  "share_token": "<redacted>",
  "activated_at": "2026-08-15T04:10:30.136Z",
  "mine": true,
  "plus": true,
  "trialing": false,
  "trial_expires_at": null,
  "user_created_at": "2026-08-07T01:43:17.905Z",
  "access": "approved",
  "gift_recipient_name": null,
  "feature_bundle": {
    "chores": {
      "enabled": true
    },
    "dinner_plans": {
      "enabled": false
    },
    "lists": {
      "enabled": true
    },
    "countdowns": {
      "enabled": true
    },
    "albums": {
      "enabled": true
    },
    "character_customization": {
      "enabled": true
    },
    "character_accessories": {
      "enabled": true
    },
    "captions": {
      "enabled": true
    },
    "doodles": {
      "enab
```

`relationships`: user, event_notification_setting, devices

`included` types: device

### `GET /api/frames/photo`

Observed status: 200, 304

### `GET /api/frames/{id}`

Observed status: 200, 304

Response `data.attributes`:

```json
{
  "name": "skylight-mini-0000",
  "open_to_public": false,
  "message_viewability": "only_viewable_to_owner",
  "apps": [
    "calendar"
  ],
  "timezone": "America/New_York",
  "destroyed_at": null,
  "household_name": "skylight-mini",
  "locale": "en",
  "brightness": 255,
  "slideshow_speed": 10,
  "slideshow_style": 0,
  "sleeps_at": "21:00",
  "wakes_at": "06:00",
  "currently_sleeping": false,
  "sleep_mode_on": false,
  "start_sound": false,
  "show_caption": true,
  "show_heart": true,
  "blur_effect": true,
  "current_album_id": -1,
  "side_by_side": false,
  "notification_email": "<redacted>",
  "gift_status": "not_a_gift",
  "activated": true,
  "share_token": "<redacted>",
  "activated_at": "2026-08-07T03:09:36.973Z",
  "mine": true,
  "plus": true,
  "trialing": false,
  "trial_expires_at": null,
  "user_created_at": "2026-08-07T01:43:17.905Z",
  "access": "approved",
  "gift_recipient_name": null,
  "feature_bundle": {
    "chores": {
      "enabled": true
    },
    "dinner_plans": {
      "enabled": false
    },
    "lists": {
      "enabled": true
    },
    "countdowns": {
      "enabled": true
    },
    "albums": {
      "enabled": true
    },
    "character_customization": {
      "enabled": true
    },
    "character_accessories": {
      "enabled": true
    },
    "captions": {
      "enabled": true
    },
    "doodle
```

`relationships`: user, event_notification_setting, devices, profile

`included` types: device

`meta` keys: bulk_features, trial_days_remaining, ab_test_group

### `GET /api/frames/{id}/albums`

Observed status: 200

### `GET /api/frames/{id}/calendar_events`

Observed status: 200, 304

**Query parameters — `date_min` / `date_max` / `timezone`, not `after` /
`before`.** The frame and the phone ask for the same window in different words,
and until 2026-08-21 the phone's words were not parameters at all. Read out of
the app bundle (`Function` at `/calendar_events?date_min=`), which builds:

```
frames/{frameId}/calendar_events?date_min={ISO date}&date_max={ISO date}&timezone={IANA}&include={…}
```

`date_min` and `date_max` are plain calendar dates — `DateTime.toISODate()`,
so `2026-08-16`, with no time and no offset — and `timezone` is the zone they
are meant in. That last part matters: reading `date_min` as an instant is wrong
by the UTC offset, which is enough to move a midnight all-day event into the
previous day.

Because they were unrecognised, every request fell through to the server's
default `now-30d … now+400d` window. The current month sits inside that, so the
calendar looked correct while any month outside it rendered empty — a 200
answering a question about the wrong dates, which is the hardest kind of bug to
see from either end.

`after`/`before` still work and still win if both spellings arrive; the frame
is unchanged.

Response `data.attributes`:

```json
{
  "uid": "from-app-0123456789abcdef0123456789abcdef",
  "summary": "Weekly Event 1",
  "invited_emails": [],
  "status": "approved",
  "all_day": false,
  "timezone": "America/New_York",
  "starts_at": "2026-08-24T00:00:00.000-04:00",
  "ends_at": "2026-08-24T01:00:00.000-04:00",
  "recurring": true,
  "recurring_config": true,
  "rrule": [
    "RRULE:FREQ=WEEKLY;INTERVAL=1;UNTIL=20261121T235959Z;WKST=SU;BYDAY=MO"
  ],
  "master_event_id": null,
  "description": "",
  "location": "",
  "lat": null,
  "lng": null,
  "source": "skylight",
  "kind": "standard",
  "editable": true,
  "countdown_enabled": false,
  "owner_email": "<redacted>",
  "calendar_id": null,
  "supports_notification_settings": true
}
```

`relationships`: categories, calendar_account, event_notification_setting

`included` types: category

### `GET /api/frames/{id}/categories`

Observed status: 200, 304

Response `data.attributes`:

```json
{
  "id": 10000003,
  "color": "#cb434c",
  "label": "Casey",
  "selected_for_chore_chart": true,
  "linked_to_profile": true,
  "profile_picture_urls": {
    "original": "https://skylight-frame-res.cloudinary.com/image/upload/v1759948691/avatars/avatar_raccoon.png",
    "xl": "https://skylight-frame-res.cloudinary.com/image/upload/w_336,h_336,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png",
    "large": "https://skylight-frame-res.cloudinary.com/image/upload/w_112,h_112,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png",
    "medium": "https://skylight-frame-res.cloudinary.com/image/upload/w_80,h_80,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png",
    "small": "https://skylight-frame-res.cloudinary.com/image/upload/w_48,h_48,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png"
  }
}
```

`relationships`: family_member, source_calendars, source_calendar_categorizations, avatar, hat

`included` types: avatar

### `GET /api/frames/{id}/categories/{id}`

Observed status: 200

Response `data.attributes`:

```json
{
  "id": 10000003,
  "color": "#cb434c",
  "label": "Casey",
  "selected_for_chore_chart": true,
  "linked_to_profile": true,
  "profile_picture_urls": {
    "original": "https://skylight-frame-res.cloudinary.com/image/upload/v1759948691/avatars/avatar_raccoon.png",
    "xl": "https://skylight-frame-res.cloudinary.com/image/upload/w_336,h_336,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png",
    "large": "https://skylight-frame-res.cloudinary.com/image/upload/w_112,h_112,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png",
    "medium": "https://skylight-frame-res.cloudinary.com/image/upload/w_80,h_80,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png",
    "small": "https://skylight-frame-res.cloudinary.com/image/upload/w_48,h_48,c_thumb,r_max,f_png/v1759948691/avatars/avatar_raccoon.png"
  }
}
```

`relationships`: family_member, source_calendars, source_calendar_categorizations, avatar, hat

`included` types: avatar, family_member

### `GET /api/frames/{id}/chores`

Observed status: 200, 304

Response `data.attributes`:

```json
{
  "id": "10000005-2026-08-18",
  "group": "10000005",
  "series": "10000005",
  "summary": "A simple task",
  "description": "Finish a task",
  "status": "pending",
  "start": "2026-08-18",
  "recurring_until": "2026-08-29",
  "recurrence_set": [
    "RRULE:FREQ=DAILY;INTERVAL=1;UNTIL=20260829"
  ],
  "completed_on": null,
  "completed_at": null,
  "reward_points": null,
  "emoji_icon": null,
  "routine": false,
  "position": 1,
  "timer_seconds": null,
  "renewal_unit": null,
  "renewal_interval": null,
  "origin": "user",
  "start_time": "13:00",
  "up_for_grabs": false,
  "recurring": true
}
```

`relationships`: category, completed_category, linked_task_group, habit_tracker

`included` types: category

### `POST /api/frames/{id}/chores/create_multiple`

Observed status: 200

Request body:

```json
{
  "start": "2026-08-18",
  "up_for_grabs": false,
  "routine": false,
  "start_time": null,
  "recurrence_set": null,
  "renewal_interval": null,
  "renewal_unit": null,
  "recurring_until": null,
  "summary": "zz-capture-test",
  "category_ids": [
    "10000003"
  ]
}
```

Response `data.attributes`:

```json
{
  "id": 100331232,
  "group": "100331232",
  "series": "100331232",
  "summary": "zz-capture-test",
  "description": null,
  "status": "pending",
  "start": "2026-08-18",
  "recurring_until": null,
  "recurrence_set": null,
  "completed_on": null,
  "completed_at": null,
  "reward_points": null,
  "emoji_icon": null,
  "routine": false,
  "position": 2,
  "timer_seconds": null,
  "renewal_unit": null,
  "renewal_interval": null,
  "origin": "user",
  "start_time": null,
  "up_for_grabs": false,
  "recurring": false
}
```

`relationships`: category, completed_category, linked_task_group, habit_tracker

`included` types: category

### `DELETE /api/frames/{id}/chores/{id}`

Observed status: 200

### `PUT /api/frames/{id}/chores/{id}/completions`

Observed status: 200

Request body:

```json
{
  "status": "complete",
  "completed_on": "2026-08-18"
}
```

Response `data.attributes`:

```json
{
  "id": 100331232,
  "group": "100331232",
  "series": "100331232",
  "summary": "zz-capture-test",
  "description": null,
  "status": "complete",
  "start": "2026-08-18",
  "recurring_until": null,
  "recurrence_set": null,
  "completed_on": "2026-08-18",
  "completed_at": "2026-08-18T16:00:00.000Z",
  "reward_points": null,
  "emoji_icon": null,
  "routine": false,
  "position": 2,
  "timer_seconds": null,
  "renewal_unit": null,
  "renewal_interval": null,
  "origin": "user",
  "start_time": null,
  "up_for_grabs": false,
  "recurring": false
}
```

`relationships`: category, completed_category, linked_task_group, habit_tracker

`included` types: category

`meta` keys: reward_points, milestones_achieved

### `GET /api/frames/{id}/devices`

Observed status: 200, 304

Response `data.attributes`:

```json
{
  "name": "Calendar",
  "timezone": "America/New_York",
  "activated": true,
  "category_id": null,
  "role": null,
  "brightness": 255,
  "slideshow_speed": 10,
  "slideshow_style": 0,
  "start_sound": false,
  "show_caption": true,
  "show_heart": true,
  "blur_effect": true,
  "current_album_id": -1,
  "sleeps_at": "21:00",
  "wakes_at": "06:00",
  "currently_sleeping": false,
  "sleep_mode_on": false,
  "side_by_side": false,
  "sleep_mode": "screen_off",
  "sleep_sound": null,
  "sleep_sound_volume": 70,
  "nightlight": false,
  "nightlight_brightness": 65,
  "nightlight_color": "off"
}
```

### `GET /api/frames/{id}/event_notification_settings`

Observed status: 200, 304

Response `data.attributes`:

```json
{
  "early": false,
  "on_time": false,
  "early_minutes_before": null,
  "sound_on": null
}
```

### `GET /api/frames/{id}/lists`

Observed status: 200, 304

Response `data.attributes`:

```json
{
  "label": "Grocery List",
  "color": "#B6E085",
  "kind": "shopping",
  "hide_on_device": false,
  "draft": false,
  "default_grocery_list": true
}
```

`relationships`: list_items

`included` types: list_item

### `GET /api/frames/{id}/lists/{id}`

Observed status: 200, 304

Response `data.attributes`:

```json
{
  "label": "To-Do List",
  "color": "#A8D4D3",
  "kind": "to_do",
  "hide_on_device": false,
  "draft": false,
  "default_grocery_list": false
}
```

`relationships`: list_items

`included` types: list_item

`meta` keys: sections

### `POST /api/frames/{id}/lists/{id}/list_items`

Observed status: 200

Request body:

```json
{
  "label": "zz-capture-item",
  "section": null
}
```

Response `data.attributes`:

```json
{
  "id": 230261480,
  "label": "zz-capture-item",
  "status": "pending",
  "section": null,
  "position": 4,
  "created_at": "2026-08-18T22:04:15.402Z",
  "draft": false
}
```

`relationships`: list

### `DELETE /api/frames/{id}/lists/{id}/list_items/bulk_destroy`

Observed status: 200

Request body:

```json
{
  "ids": [
    "230261480"
  ]
}
```

Response `data.attributes`:

```json
{
  "label": "Grocery List",
  "color": "#B6E085",
  "kind": "shopping",
  "hide_on_device": false,
  "draft": false,
  "default_grocery_list": true
}
```

`relationships`: list_items

`included` types: list_item

`meta` keys: sections

### `GET /api/frames/{id}/meals/categories`

Observed status: 200

Response `data.attributes`:

```json
{
  "color": "#A8D4D3",
  "label": "Breakfast",
  "enabled": true,
  "position": 0
}
```

### `GET /api/frames/{id}/meals/recipes`

Observed status: 200

Response `data.attributes`:

```json
{
  "summary": "Milk & Cereal",
  "description": "Ingredients:\n- ...\n\nInstructions:\n1. ...\n",
  "draft": false,
  "image_url": null,
  "source": null
}
```

`relationships`: meal_category, partner

`included` types: meal_category

### `GET /api/frames/{id}/meals/sittings`

Observed status: 200

Response `data.attributes`:

```json
{
  "summary": "Pizza",
  "description": "Ingredients:\n- ...\n\nInstructions:\n1. ...\n",
  "note": null,
  "rrule": null,
  "draft": false,
  "recurring": false,
  "instances": [
    "2026-08-07"
  ]
}
```

`relationships`: meal_category, meal_recipe, profiles

`included` types: meal_category, meal_recipe

`meta` keys: date_min, date_max

### `GET /api/frames/{id}/messages`

**Ask for it the way the app does** — `?page_token=__START__`. The paginated
form carries a per-item `meta` that the plain call does not, and the app reads
it for every asset:

```json
{"meta": {"plus_gated_content": {"messages": false, "captions": false}, …},
 "data": [{"id": "…", "type": "message_asset", "attributes": {…},
           "meta": {"plus_gated_content": {"caption": false, "message": false}}}]}
```

Plural on the document, singular per item — upstream's own inconsistency. A
boolean in place of either object, or a missing per-item `meta`, blanks the
Photos screen with "Cannot read property 'plus_gated_content' of undefined".


Observed status: 200

Response `data.attributes`:

```json
{
  "id": 1822926617,
  "status": "downloaded",
  "asset_type": "photo",
  "created_at": "2026-08-07T03:57:07.709Z",
  "updated_at": "2026-08-07T03:57:10.750Z",
  "destroyed_at": null,
  "sender_id": 10000007,
  "thumbnail_url": "https://d31bkqsbdz9wty.cloudfront.net/sized/sbopRC6ZYOUozNbnx_r3ZA-0.jpg/330x330.jpg?<signed-query-removed>",
  "asset_url": "https://d31bkqsbdz9wty.cloudfront.net/sbopRC6ZYOUozNbnx_r3ZA-0.jpg?<signed-query-removed>"
}
```

`meta` keys: has_next, next_sync_token, next_page_token, current_page_token, plus_gated_content

### `GET /api/frames/{id}/reward_points`

Observed status: 200, 304

### `GET /api/frames/{id}/rewards`

Observed status: 200

Response `data.attributes`:

```json
{
  "name": "A gold star",
  "emoji_icon": null,
  "description": "You get a gold star for being awesome",
  "point_value": 5,
  "respawn_on_redemption": true,
  "redeemed_at": null,
  "origin": "user"
}
```

`relationships`: category

### `GET /api/frames/{id}/source_calendars`

Observed status: 200, 304

The captured account had **no source calendars**, so the array was always empty
and no attribute set was ever observed. One attribute is nonetheless known to be
required: the app reads `attributes.source_id` and calls
`.toLowerCase().includes("yahoo")` on it with no null check, so a source
calendar served without one crashes the signed-in calendar home — "Cannot read
property 'toLowerCase' of undefined", a white screen with nothing shown. Found
2026-08-20 by running the real app against a household that does have one.

### `GET /api/frames/{id}/task_box/items`

Observed status: 200

Response `data.attributes`:

```json
{
  "id": 53339101,
  "summary": "Laundry",
  "emoji_icon": null,
  "routine": false,
  "reward_points": null
}
```

### `GET /api/frames/{id}/task_notification_settings`

Observed status: 200, 304

### `GET /api/avatars`

Observed status: 200. The built-in avatar catalogue, JSON:API:

```json
{"data": [{"id": "37", "type": "avatar", "attributes": {
  "name": "raccoon",
  "image_url": "https://…/avatars/avatar_raccoon.png",
  "kind": "default", "display_position": null, "reward_animations": []
}}]}
```

Ids are upstream's own (raccoon 37, unicorn 38, lab 39…), which is what makes a
document of ours comparable with a capture.

### `GET /api/colors`

Observed status: 200. **Not a JSON:API document** — `data` is a flat list of
`{name, hex}`, twenty entries, in upstream's own order (the app renders them as
a strip, so the order is the design):

```json
{"data": [{"name": "Deep River", "hex": "#00526D"},
          {"name": "Blue", "hex": "#2178AF"}]}
```

Both captured 2026-08-21 with a real account. Serving 501 for either left the
pickers on "Add a Profile" empty.

### `GET /api/plus_access`

Observed status: 200, 304, 401

**Not a JSON:API document**, despite its neighbours being so — `data` is a plain
object with two arrays and two flags:

```json
{
  "data": {
    "subscriptions": [
      {
        "id": "3266528",
        "type": "subscription",
        "attributes": {
          "status": "active",
          "created_at": "2026-08-07T03:53:54.374Z",
          "billing_provider": "stripe",
          "renewal_cadence": "monthly",
          "plus_type": "cal_plus",
          "purchase_type": "in_store",
          "manageable": true
        }
      }
    ],
    "shares": [],
    "bundle_entitlement": {"available": false},
    "self_serve_trial_eligibility": {"assistant": true}
  }
}
```

Body captured 2026-08-20 by running the real OAuth flow against upstream and
calling this with the resulting token; the original capture recorded only status
codes. The app reads `data.subscriptions` and calls `.some()` on it, so serving
a JSON:API resource here crashes its signed-in layout — "Cannot read property
'some' of undefined", a white screen with nothing shown to the user.

### `GET /api/user`

Observed status: 200, 304

Response `data.attributes`:

```json
{
  "subscription_status": "plus",
  "trial_days_remaining": null,
  "profile": null,
  "agreed_to_marketing": null,
  "phone": null,
  "trial_expires_at": null,
  "notification_preference": null,
  "created_at": "2026-08-07T01:43:17.905Z",
  "plus_billing_provider": "stripe",
  "birthday": null,
  "was_plus_purchaser": true,
  "dunning_since": null,
  "dunning_since_date": null,
  "email": "<redacted>",
  "email_mfa_enabled": false
}
```

### `POST /auth/session`

Observed status: 302

Request body:

```json
"authenticity_token=<redacted>&email=<redacted>&password=<REDACTED>"
```

### `GET /auth/session/new`

Observed status: 200

### `GET /oauth/authorize`

Observed status: 302

### `POST /oauth/token`

Observed status: 200

Request body:

```json
"grant_type=authorization_code&client_id=skylight-mobile&scope=everything&skylight_api_client_device_fingerprint=11111111-2222-4333-8444-555555555555&skylight_api_client_device_platform=android&skylight_api_client_device_name=sdk_gphone64_arm64&skylight_api_client_device_os_version=13&skylight_api_client_device_app_version=2.18.0&skylight_api_client_device_hardware=sdk_gphone64_arm64&source=js-mobile&redirect_uri=skylight-family%3A%2F%2Fwelcome&code=<REDACTED>"
```



## Endpoints the capture missed, found by opening every screen

The capture above was driven by hand through the nine sections, which reaches
what a tab reaches. The app has **226 routes**, and several endpoints are only
requested by screens four or five taps in — a form, a detail page, a job-status
poll. Those were found later by opening every route by deep link
(a small route-sweeping script, not published here) and watching what each asked for.

**Read the provenance differently from the rest of this file.** Above, both the
request *and* the response were captured from the real service. Here only the
**request** is observed — the path, the method, and which screen asks. The
response shapes are ours: chosen to satisfy the screen, not copied from
upstream. If a capture of the real service ever becomes available, it wins.

| endpoint | asked by | what we answer |
|---|---|---|
| `GET /api/activities` | Activity | empty document — this server keeps no audit trail |
| `GET /api/month_in_reviews` | Activity | empty document — no recap cards to generate |
| `GET /api/frames/{f}/albums/{id}` | opening an album, and adding photos to it | the album, narrowed from the collection so the counts stay one implementation |
| `GET /api/frames/{f}/albums/{id}/messages` | opening an album | its photos, same rows and hidden-album filter as `/messages` |
| `GET /api/frames/{f}/messages/{id}/comments` | photo detail | empty document — no comment model here, and `all_likes` next door already answers this way |
| `GET /api/frames/{f}/meals/sittings/{id}/instances` | opening a planned meal to edit it | that sitting's occurrences; `/hq` had the handler all along |
| `GET /api/frames/{app}` | frame pickers | frames running that app. The app filters by **path** — `calendar`, `photo`, `tv` — not a query parameter |

**Still unanswered:** `GET /api/reminder_profile`, requested when Notifications
opens. It 501s. The screen renders without it and the shape is not pinned down,
so guessing one risks breaking a screen that currently works.

Two lessons from that sweep worth carrying:

- **Use real ids.** A made-up one returns 404, which reads like a bad parameter
  and gets dismissed. It was using a real sitting id that turned
  `meals/sittings/{id}/instances` from a shrug into the 501 it actually was.
- **A screen that needs navigation state cannot be judged from a cold deep
  link.** `devices/{id}/activate`, `.../import/status` and the profile editor
  all read route params the link cannot supply and throw on undefined. Check the
  payload against this file before believing the server is at fault.
