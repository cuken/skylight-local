# Notes for AI agents

skylight-local is a self-hosted server for the Skylight Calendar frame app. Most of it was written by AI
agents, and these rules come from what went wrong. Read the [README](README.md), then
[CONTRIBUTING.md](CONTRIBUTING.md) before changing code.

## Ask the person first

Don't assume these:

- **What device runs the frame, and its Android version.** The app needs Android 11–13. On Android 16
  it kills itself every few seconds. Whether the device is rooted decides how the CA is installed.
- **Their network**: how DNS is served and whether they can scope it to one device, and the server's
  LAN address. Don't guess IPs.
- **Whether they have the APK.** You can't download it for them, and must not try to fetch it from
  Skylight's servers. It must be `com.skylight` 26.20.0 (versionCode 22909), pulled from a frame they own.
- **Which signing keystore they used before**, if the app is already installed. A different key
  forces an uninstall, which un-pairs the frame.

## Get a clear yes before

- **`adb uninstall com.skylight` or `pm clear com.skylight`.** Either one un-pairs the frame.
- **Deleting or replacing `data/`** (the database). The frame's credentials live there; losing them
  means re-pairing and losing everything in the household.
- **A network-wide DNS override** for `app.ourskylight.com`. It breaks the real Skylight phone app for
  everyone else on that network.
- **Turning on `SKYLIGHT_PASSTHROUGH`.** It forwards unknown requests, including the frame's
  credentials, to Skylight's real servers.
- **Exposing the server to the internet.** Read `docs/exposure.md` together with them first.

## Don't

- **Reshape `/hq` or `/api` to suit the web app.** Both are reverse-engineered from clients nobody here
  controls. Every oddity is load-bearing. Web-app needs go in `webapi/`.
- **Invent wire formats.** Field names, types and nullability come from `reference/API-REFERENCE.md`
  (captured) and `reference/api-schemas.json` (the app's serializers). If neither covers it, say so.
- **Send `null` for an optional field the serializer says is non-nullable.** Leave the key out. One bad
  field blanks a whole screen on the frame, and the server still logs a 200.
- **Write to the database directly to change what the frame shows.** Pushes fire from the HTTP layer,
  so a direct write never reaches the panel. Use `/api/v1` (see `docs/agents.md`).
- **Commit Skylight's APK, decompiled code, fonts or artwork**, or anything containing a real account's
  tokens, ids or personal data.

## Where things are

| Task | Where |
|---|---|
| A frame endpoint (`/hq/...`) | `skylight_local/routers/<group>.py`, auto-discovered |
| A phone-app endpoint (`/api/...`) | `skylight_local/routers/mobile_*.py`; differences in `serializers_mobile.py` |
| The web app's API (`/api/v1/...`) | `skylight_local/webapi/` |
| Business rules (chore rollover, stars, recurrence) | `skylight_local/services/` |
| Pairing (OAuth device grant) | `routers/oauth_device.py`; approval in `webapi/frames.py` |
| Push to the frame | `refresh.py`, `routers/pushy.py`, `deploy/mosquitto.conf` |
| Plus / feature bundles | `entitlement.py` |
| Settings | `skylight_local/config.py` (all `SKYLIGHT_*` env vars) |
| Web app | `web/src/`; TypeScript types come from `openapi.json` |

## Easy to get wrong

- **"Something Went Wrong. Try checking your Wi-Fi network" on the frame is never about Wi-Fi.**
  It's any failed request during setup. Check the server log, DNS (`adb shell ping app.ourskylight.com`),
  and a stale `settings get global http_proxy` first.
- **`curl` from `adb shell` ignores Android's global HTTP proxy; the app doesn't.** A working curl
  proves nothing.
- **The frame caches the calendar per month** and never refetches a month on its own. Only a push
  (`calendar_refresh`) invalidates it.
- **Request bodies on `/hq` are form-encoded**, not JSON, and updates use `PUT`.
- **IDs are strings on `/hq` and `/api`**, integers on `/api/v1`.
- **Another household's id is a 404**, never a 403.
- **Run `./.venv/bin/pytest`** from a venv made by `tools/dev-venv.sh` (Python 3.12), not
  `python -m pytest`, and use one venv per checkout or worktree.
- **After changing a route or model**, run `tools/dump_openapi.py` and `cd web && bun run codegen`.
