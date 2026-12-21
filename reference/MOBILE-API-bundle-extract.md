# Skylight **phone** app — extracted reference

Derived from `com.skylightframe.mobile` **2.18.0** (vc 67126), APKMirror, by an
extraction script built on hermes-dec (not published here). Regenerate rather than edit by hand.

The app is **React Native + Expo running Hermes** — bytecode version **98**,
119,193 strings, 73,201 functions. Its UI and logic are one portable JS artifact
(`assets/index.android.bundle`, 18.4 MB), not native code, which is why the
string table can be read at all.

## The headline: it is one API, not two

The phone app talks to **`https://app.ourskylight.com`** — the same host the
frame uses, already impersonated by DNS for the frame.

It does **not** use the `/hq/` prefix; that path space appears nowhere in the
bundle. But the resources underneath are the same ones, and the giveaway is the
idiosyncratic endpoint names, which are identical in both clients:

```
chores/create_multiple          chores/destroy_multiple      chores/search
list_items/bulk_destroy         list_items/bulk_update_section
meals/sittings/migrate          meals/recipes/…/add_to_grocery_list
calendar_events/countdowns      calendar_events/search
source_calendars/set_default_for_new_events
```

Those are not generic REST. `set_default_for_new_events` and
`bulk_update_section` appearing in both the frame's captured traffic and the
phone bundle means one backend with two clients, which is the sane thing for
Skylight to have built.

**30 of the 88 path segments the phone app uses are already implemented here**,
including every one listed above.

## Auth

OAuth 2.0 with Bearer tokens, and the same endpoint family the frame uses:

```
oauth/authorize      oauth/token      oauth/revoke      oauth/legacy_token_exchange
```

`oauth/legacy_token_exchange` is notable — `routers/oauth.py` already implements
`POST /hq/oauth_legacy_token_exchange`, and `auth.py` accepts Bearer
preemptively because the frame periodically tries it. The phone app is the
client that flow was built for.

Unknown from the string table alone: the exact path prefix the phone app puts in
front of these resources. The base URL is a single string and paths are appended
at runtime, so a capture is still needed to see one assembled request.

## What is already implemented (30 segments)

```
add_to_grocery_list   albums                bulk_destroy       bulk_update_section
calendar_events       categories            chores             completions
countdowns            create_multiple       destroy_multiple   devices
event_notification_settings                 frames             household_config
instances             list_items            lists              meals
messages              migrate               recipes            reward_points
rewards               search                set_default_for_new_events
sittings              source_calendars      sync               task_notification_settings
```

## What is new (58 segments), by theme

**Accounts and identity** — the real gap. The frame has no concept of a user.
```
users  transfer_to_new_user  family_member  activation_code  authorize
```

**Subscription and in-app purchase**
```
plus  plus_permissions  share_plus  purchases  purchase_metadata
subscribe  subscriptions  success  link
```

**Sharing**
```
share_token_redemptions
```

**Social layer**
```
comments  likes  all_likes  notifications  nudges
```

**Drafts awaiting approval** — an AI-suggestion workflow, the same shape as this
project's own Magic Import (#138).
```
created_events  created_items  created_lists  created_list_items
created_meals   created_recipes
bulk_approve    approve_draft   retry_draft   auto_creation_intents
```

**Features the frame build does not have**
```
alarms  buddy_character  assistant_household  task_box  items
month_in_review  copy_to_frames  linked_task_groups
```

**Calendar extras**
```
calendars  apple  webcal_accounts  source_calendar_categorizations
recent_invited_emails
```

**Albums**
```
add_to  remove_from  all_ids  all
```

**Already impersonated elsewhere** — LaunchDarkly, served from `main.py`:
```
msdk  meval  evalx  context  contexts
```

## Native modules, for anyone considering an iOS shell

43 native libraries, all but two of them stock cross-platform RN/Expo and
therefore installable on iOS: `reanimated`, `gesture-handler`, `screens`, `svg`,
`skia`, `rive`, `mmkv`, `op-sqlite`, `sentry`, `expo-modules-core`,
`QuickCrypto`, `RNCSlider`.

The two that are **not** stock, and would have no iOS counterpart to install:

```
libappmodules.so       their own codegen'd module
libNitroModules.so     custom Nitro modules
libNitroCompressor.so
```

Whether those are reachable from JS decides whether their bundle can run on an
iOS host. Unresolved.

## Regenerating

```bash
uv venv --python 3.12 /tmp/hermes312
uv pip install --python /tmp/hermes312/bin/python \
    "git+https://github.com/P1sec/hermes-dec.git"

# then run hermes-dec's disassembler over assets/index.android.bundle from
# the app's base APK, and collect the route and endpoint strings.
```

`contract.json` is the artifact to diff between versions — that diff is the
input to the update pipeline, because an agent can act on "these three endpoints
changed" and cannot act on two 18 MB bundles.

## Caveats

- The string table proves a path **exists in the app**, not that it is reachable
  or still in use. Dead code and A/B-gated features are in there too.
- Endpoint/screen separation is a heuristic in the extractor
  (`SCREEN_PREFIXES`/`SCREEN_EXACT`); expo-router screen paths and API paths are
  indistinguishable as strings. 77 were classified as screens.
- `hermes-dec` warns that bytecode 98 is newer than it formally supports. It
  parsed cleanly and the output is coherent, but it is not a guarantee.
