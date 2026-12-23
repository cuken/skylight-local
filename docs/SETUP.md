# Setting up skylight-local

This guide takes you from nothing to the Skylight frame app running on your own
hardware, talking only to your own server. Expect an afternoon if you've used
Docker and adb before.

> **Read this first.** This isn't affiliated with or endorsed by Skylight. You need
> your own copy of the Skylight frame app (this repo can't give you one), and you
> run a modified copy of it on hardware of your choosing. Nothing here touches
> Skylight's servers or anyone else's account.

- [How it fits together](#how-it-fits-together)
- [What you need](#what-you-need)
- [1. Get the APK](#1-get-the-apk)
- [2. Run the server](#2-run-the-server)
- [3. Point DNS at the server](#3-point-dns-at-the-server)
- [4. Prepare the device](#4-prepare-the-device)
- [5. Pair the frame](#5-pair-the-frame)
- [6. Day to day](#6-day-to-day)
- [Optional features](#optional-features)
- [Troubleshooting](#troubleshooting)

---

## How it fits together

```
 Android device running the Skylight app (patched to install on non-Skylight hardware)
   │
   │  DNS: app.ourskylight.com, skylight-us-east-1.pushy.me,
   │       clientsdk/clientstream.launchdarkly.com  ──►  your server
   ▼
 Caddy :443  (TLS, with certificates from your own CA)
   │
   ├──►  skylight-local :8000   FastAPI + SQLite: the API, the web app, the CLI
   │
 mosquitto :8883  (MQTT: tells the frame "something changed")
```

The app only knows how to talk to Skylight's hostnames, and only over HTTPS.
Three things make it talk to you instead, and each one fails in a different way:

| | if it's missing |
|---|---|
| **DNS** sends Skylight's hostnames to your server | the app talks to the real Skylight and nothing *looks* broken |
| **the app trusts your CA** | "Something Went Wrong. Try checking your Wi-Fi network." |
| **push** (the pushy.me name + mosquitto) | edits only show up on the frame after the app restarts |

---

## What you need

**A server.** Anything that runs Docker: a NAS, a mini PC, a Raspberry Pi. It
needs ports 443 and 8883 reachable from the frame.

**A device for the frame.** **Android 11 to 13** works with no extra steps.
**Android 14, 15 and 16** also work, but only once the app can schedule exact
alarms — otherwise it appears to kill itself every few seconds (see below).
`patch-apk.sh` now bakes in the `USE_EXACT_ALARM` permission, which fixes this
at install with no root or adb; the device-side `appops` commands in the
[Android 14+](#android-14-and-up-the-every-few-seconds-self-kill) section are an
alternative if you install an unpatched APK. It ships `arm64-v8a` and
`armeabi-v7a` code. What has been used:

| Device | Notes |
|---|---|
| **A generic Android 11 tablet** (Allwinner A133, sold as a "digital calendar") | What the author's frame runs today. `/system` was locked, so it uses the bundled-CA patch. |
| **Raspberry Pi 4 or 5 with LineageOS 20** (Android 13, [KonstaKANG's builds](https://konstakang.com/devices/)) | Ran for weeks. Rooted, so either CA option works. The Pi 5's onboard Wi-Fi was flaky; the Pi 4 was solid. |
| **Android 13 emulator** (AVD, `google_apis` image, API 33) | Good for trying things out before you buy hardware. |
| **Apolosign 21.5" (Android 16)** | Reported working by [u/iAmSpaceman](https://www.reddit.com/user/iAmSpaceman/) once the exact-alarm permission is granted (`USE_EXACT_ALARM`, now in the patch). |

A real Skylight frame **won't** work as the target: its app is signed with
Skylight's key and you can't change what it trusts.

**Tools on your computer.** `adb`, plus for patching: [apktool](https://apktool.org),
a JDK, Android build-tools (`zipalign`, `apksigner`), Python 3 and OpenSSL.

**A way to override DNS for the frame.** Pi-hole, AdGuard Home, dnsmasq, a router
that lets you add local DNS records, or root on the device (`/system/etc/hosts`).

**Internet access for the frame.** The app won't finish starting up without it,
even though it only talks to your server.

---

## 1. Get the APK

You need **`com.skylight` version 26.20.0 (versionCode 22909)**. That's the build the
patch and the server were written against. This repo doesn't include it and can't:
it's Skylight's copyrighted software. You supply your own copy, from a frame you own.

The frame is a locked-down Android kiosk, but adb can be enabled once it's activated:

1. Activate the frame normally against your Skylight account. (Before activation it
   runs in lock-task mode and none of this works.)
2. Get out of the kiosk to Android's Settings. On the 27" Calendar Max the route was
   to crash SystemUI: hold the power button until the "Power off / Restart" dialog
   appears, then pull down from the top with two fingers repeatedly until a *"System
   UI keeps stopping"* error pops up. Tap **App info** — that drops you into the
   system menu → About tablet → tap *Build number* 7 times → Developer options →
   USB debugging. This route is documented in
   [dinewby88/SkylightMaxCalendarADB](https://github.com/dinewby88/SkylightMaxCalendarADB).
   Once debugging is on, `adb shell am start -a android.settings.SETTINGS` gets you
   back to Settings any time the Skylight app traps you again.
3. Connect USB and pull it:

   ```bash
   adb pull "$(adb shell pm path com.skylight | cut -d: -f2 | tr -d '\r')" com.skylight.apk
   ```

The frame keeps working as a Skylight afterward; you've only copied a file off it.

Check the version: `aapt dump badging com.skylight.apk | head -1`, or just run the
patch script, which refuses anything but 22909.

If your frame has updated past 26.20.0, the patch won't apply. The Wi-Fi check it edits
lives in an obfuscated class whose name changes between builds. Porting it means finding
the same code in the new build. See
[HOW-IT-WAS-DONE.md](HOW-IT-WAS-DONE.md#the-apk-patch), and please send a PR.

---

## 2. Run the server

```bash
git clone https://github.com/ttufts/skylight-local.git
cd skylight-local
cp .env.example .env            # set SKYLIGHT_WEB_HOST, time zone, location
```

**Certificates.** One private CA, and certificates for each name the app uses:

```bash
tools/make-certs.sh ./certs skylight.home.arpa     # use your SKYLIGHT_WEB_HOST
sudo chown 1000:1000 certs/server/skylight-us-east-1.pushy.me.*   # mosquitto's uid
```

Keep `certs/ca/ca.key` safe. It can sign a certificate for any website your devices
would trust. Only `certs/server/` is mounted into the containers.

**Secrets and data directories:**

```bash
mkdir -p secrets state/data state/media state/avatars state/mosquitto
openssl rand -base64 32 | tr -d '\n' > secrets/web_token     # your web-app password
openssl rand -base64 32 | tr -d '\n' > secrets/mqtt_password
python3 -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())' > secrets/secret_key
sudo chown -R 10001:10001 state/data state/media state/avatars   # the app's uid
sudo chown -R 1000:1000 state/mosquitto                          # mosquitto's uid
```

**Start it and create the household.** Run `init-household` before the frame ever
connects. It creates the household with the starter lists, meal categories,
recipes and task ideas the app expects. Without it, some screens show up blank.

```bash
docker compose up -d --build
docker compose exec skylight-local python -m skylight_local.cli init-household "Home" America/New_York
curl -s http://127.0.0.1:8000/healthz          # {"ok":true,...}
```

Open `https://<SKYLIGHT_WEB_HOST>/app/` and sign in with the contents of
`secrets/web_token`. Your browser will warn about the certificate until you
install `certs/ca/ca.crt` on that computer, or until you give the web app a real
certificate (see the comments in `deploy/Caddyfile`).

---

## 3. Point DNS at the server

The frame has to resolve these names to your server's LAN address
(`192.168.1.10` in the examples):

| Name | Why | Needed |
|---|---|---|
| `app.ourskylight.com` | the API | **yes** |
| `skylight-us-east-1.pushy.me` | push: registration on 443, MQTT on 8883 | strongly recommended |
| `clientsdk.launchdarkly.com`, `clientstream.launchdarkly.com` | feature flags | optional |

**Scope it to the frame if you can.** If the whole network resolves
`app.ourskylight.com` to you, the real Skylight phone app on everyone's phone
breaks too.

**dnsmasq** (or Pi-hole, which uses it underneath). To scope by device, tag it by MAC:

```
dhcp-host=aa:bb:cc:dd:ee:ff,set:frame
address=/app.ourskylight.com/192.168.1.10
address=/skylight-us-east-1.pushy.me/192.168.1.10
address=/clientsdk.launchdarkly.com/192.168.1.10
address=/clientstream.launchdarkly.com/192.168.1.10
```

**AdGuard Home**: Filters → DNS rewrites, one per name. Its per-client settings can
limit them to the frame. **Pi-hole**: Local DNS → DNS Records, with Group Management
to scope them.

**Or, on a rooted device**, skip the network entirely:

```bash
adb root && adb remount        # or: adb shell su -c 'mount -o rw,remount /'
adb shell "cat >> /system/etc/hosts" <<'EOF'
192.168.1.10 app.ourskylight.com
192.168.1.10 skylight-us-east-1.pushy.me
192.168.1.10 clientsdk.launchdarkly.com
192.168.1.10 clientstream.launchdarkly.com
EOF
```

Check from the device: `adb shell ping -c1 app.ourskylight.com` must answer with
your server's address. An answer starting `104.` or `172.` is Skylight's
Cloudflare, so the override isn't working.

Android devices randomize their Wi-Fi MAC per network. If you scope DNS by MAC,
read the MAC after joining the network the frame will live on, or turn off
randomization for that network.

---

## 4. Prepare the device

### Option A: any Android 11–13 device, no root (recommended)

Bundle your CA into the app so it doesn't need the system store:

```bash
tools/patch-apk.sh --ca certs/ca/ca.crt -o skylight-patched.apk com.skylight.apk
```

[What the patch changes](HOW-IT-WAS-DONE.md#the-apk-patch). It signs with
`~/.android/debug.keystore` unless you pass `--keystore`. **Back up whichever key you
use.** Android only accepts an update signed with the same key. Otherwise you have
to uninstall, which wipes the app's data and un-pairs the frame.

### Option B: rooted Android 13 (e.g. LineageOS on a Pi)

Option A works here too. Alternatively, patch without `--ca` and install the CA as a
system certificate. Android looks it up by a hash of its subject, so the filename
matters:

```bash
tools/patch-apk.sh -o skylight-patched.apk com.skylight.apk
HASH=$(openssl x509 -inform PEM -subject_hash_old -noout -in certs/ca/ca.crt)
adb root && adb remount
adb push certs/ca/ca.crt /system/etc/security/cacerts/$HASH.0
adb shell "chmod 644 /system/etc/security/cacerts/$HASH.0; \
  chcon u:object_r:system_security_cacerts_file:s0 /system/etc/security/cacerts/$HASH.0"
adb reboot
```

That's for Android 13 and older. Android 14 moved the store into an APEX
module, which needs a different procedure.

### Install

```bash
adb shell setprop pm.dexopt.install verify      # optional, see below
adb install -g --no-incremental skylight-patched.apk
```

- `-g` grants the app's runtime permissions. If you ever `pm clear` the app,
  reinstall or re-grant them.
- `--no-incremental`: on one tablet an incremental install "succeeded", and the app
  then couldn't read its own code after a reboot.
- `pm.dexopt.install verify` skips ahead-of-time compilation at install. On a
  slow tablet, compiling this app froze the device for about 40 minutes.

**Make it the home screen**, so it comes back after a reboot and the Home button
returns to it:

```bash
adb shell cmd package set-home-activity com.skylight/odesk.johnlife.skylight.activity.MainActivity
```

**Screen density.** The app's layout is designed for a landscape screen
about 1280 dp wide (the 27" Max is 2560×1440 at 320 dpi). For a 1920×1200 panel,
`adb shell wm density 240` gives 1280×800 dp. On a 1920×1080 tablet, try 240 too.

**Wi-Fi.** Connect through Android's own Settings. The patched app can't manage
Wi-Fi itself; that needs Skylight's system signature.

**Rotation (optional).** `tools/frame-orientation.sh portrait` rotates over adb, and
the small **Rotate Frame** app in `frame-rotate/` (build it with
`tools/build-frame-rotate.sh`, install with `tools/install-frame-rotate.sh`) puts
four rotate buttons on the frame itself.

---

## 5. Pair the frame

Launch the app. It shows a pairing code. In the web app, click the household name at
the top, then **Add a Device**, and type the code. Within a couple of seconds the
frame finishes setup and loads your household.

Behind the scenes that's the OAuth 2.0 device-authorization flow:
`/oauth/authorize_device` → `/oauth/token` → `/hq/device/activate` → `/hq/onboarding`.
Watch it with `docker compose logs -f skylight-local`. Codes expire after 15 minutes.
Nothing pairs without someone typing the code, so a device on your network
can't pair itself.

To start pairing over: `adb shell pm clear com.skylight` then
`adb shell monkey -p com.skylight 1` (and re-grant permissions).

**Check push.** Change something in the web app; the frame should update within a
second or two. In `adb logcat | grep -i pushy` a healthy frame shows
`Pushy registration success`, `Broker: ssl://skylight-us-east-1.pushy.me`,
`Connected successfully`, then `Received push for package com.skylight` on each edit.
The app only re-registers for push when it starts, so restart it after changing
DNS: `adb shell am force-stop com.skylight`, then relaunch it.

---

## 6. Day to day

- **Web app**: `https://<SKYLIGHT_WEB_HOST>/app/`. Calendar, chores, lists, meals,
  rewards, photos and settings, all live on the frame.
- **Photos**: upload them in the web app, or drop files into `state/media/`. The folder is
  re-scanned when the server starts and whenever the frame checks its albums.
- **Backups**: `state/` (the database and photos), plus `certs/` and `secrets/`. Losing
  `state/data/` means re-pairing and starting over.
- **Upgrades**: `git pull && docker compose up -d --build`. The frame app never
  updates itself: the server tells it no update is available.
- **CLI**: `docker compose exec skylight-local python -m skylight_local.cli frames`
  lists frames; `seed` restores missing starter data; `remove-frame <id>` forgets one.
- **Automation**: scripts and agents use the `/api/v1` web API. See
  [agents.md](agents.md).

---

## Optional features

| Feature | Needs | Docs |
|---|---|---|
| Accounts per person (parent/kid roles) | an OIDC provider, e.g. Keycloak | [webapp.md](webapp.md) |
| Google Calendar two-way sync | a Google Cloud OAuth client | [webapp.md](webapp.md) |
| ICS calendar subscriptions, holidays | nothing (add in the web app) | |
| Magic Import (photos, PDFs and emails of flyers or schedules into events, lists and meals) | an LLM: a Claude or OpenAI key in the web app's Settings, or a local Ollama | |
| Import by email | a mailbox (IMAP/SMTP), set up in the web app's Settings | |
| Import and questions over Signal | signal-cli-rest-api and a phone number | [signal.md](signal.md) |
| Shopping list → Amazon cart | nothing | [amazon.md](amazon.md) |
| Shopping list → Kroger-family cart | a free Kroger developer account | [harristeeter.md](harristeeter.md) |
| Weather per event | `SKYLIGHT_GEOCODER_CONTACT` | `.env.example` |
| The phone app | experimental: DNS + CA trust on the phone | [mobile.md](mobile.md) |
| Character reward celebrations and avatars | the artwork files (you supply them) | [below](#character-avatars-and-celebrations) |
| Reaching it from outside your home | read this first | [exposure.md](exposure.md) |

Skylight Plus features that run in the app itself (meal planning, rewards,
countdowns, Magic Import's entry points) are switched on by the server
(`SKYLIGHT_PLUS=1`). The server-side parts are implemented here, so you're not just
unlocking empty menus.

### Character avatars and celebrations

Skylight's product includes some kid-friendly extras from licensed character
partnerships: premium character avatars, and a reward "celebration" — a short
animation the frame plays, instead of the plain dialog, when a profile on one of those
avatars redeems a reward. The server supports the mechanism, but ships **no licensed
content**: no character roster, no messages, and no artwork.

`reference/reward-animations.json` contains a small *generic* example of the record the
frame expects (a couple of made-up characters, placeholder messages and file names), so
you can see the shape and the code has something to serve. Everything is matched by file
name, so to wire up your own:

- Put animation files into `SKYLIGHT_ANIMATION_DIR` and avatar pictures into
  `SKYLIGHT_AVATAR_DIR`, named to match the records you define.
- When a file is missing, the server leaves that celebration out and the frame shows its
  plain reward dialog. Nothing breaks, so the whole add-on is safe to ignore.

What characters and artwork you use is up to you; this project neither provides nor
points at any specific licensed set.

---

## Troubleshooting

**"Something Went Wrong. Try checking your Wi-Fi network."** This screen appears for
*any* failed request during setup. It's almost never Wi-Fi. In order:

1. **A leftover HTTP proxy.** If the device was ever used with mitmproxy or similar:
   `adb shell settings get global http_proxy` should be `:0` or `null`. Fix it with
   `settings put global http_proxy :0`. `curl` from adb ignores this setting and the
   app doesn't, so curl working proves nothing.
2. **DNS.** `adb shell ping -c1 app.ourskylight.com` must show your server.
3. **TLS.** Run `docker compose logs caddy`. A handshake error means the app doesn't
   trust your CA: re-patch with `--ca`, or check the system-cert filename.
4. **Our bug.** If the request reached the server, `docker compose logs skylight-local`
   shows it. A 4xx/5xx there is worth an issue.

**Stuck on "Connected, Checking…"** The device has no route to the internet. The app
checks for real connectivity before it starts, even though everything it uses is
local.

**"Connected, no internet" in Android Settings** while curl works: that's the proxy
problem above. Android may also turn off auto-connect for that network, so re-enable it
afterward. Setting `settings put global captive_portal_mode 0` stops Android's
connectivity probe from flapping the network on devices whose probe server is
unreachable.

**Edits don't show up until the app restarts.** Push isn't working:
- does `skylight-us-east-1.pushy.me` resolve to your server *from the frame*?
- is port 8883 open? `openssl s_client -connect 192.168.1.10:8883 -servername skylight-us-east-1.pushy.me`
- `docker compose logs mosquitto`: a "Permission denied" on the key means the cert
  files aren't readable by uid 1000.

If the pushy name isn't overridden, the frame quietly connects to Skylight's real push
service. It looks healthy and never receives anything.

**A blank Lists or Meals screen after pairing.** The household wasn't seeded. Run
`docker compose exec skylight-local python -m skylight_local.cli seed`.

**"Your device needs to be reset to connect to Skylight."** Usually appears after the
server was unreachable for a while. Force-stop and relaunch the app. **Don't** press
reset, which un-pairs it.

**`INSTALL_FAILED_UPDATE_INCOMPATIBLE`.** The installed copy was signed with a
different key. Uninstall it (which un-pairs the frame), install, and pair again. Then
keep that key.

#### Android 14 and up: the "every few seconds" self-kill

**The app closes itself every few seconds (no crash dialog).** On Android 14+
the `SCHEDULE_EXACT_ALARM` permission is denied by default for sideloaded apps.
The app calls `AlarmManager.setExact()` during cache prewarm right after the
calendar opens; the `SecurityException` is caught and turned into a silent
`Process.killProcess`, so it looks like the OS is SIGKILLing the app for no
reason. (Diagnosed by [u/iAmSpaceman](https://www.reddit.com/user/iAmSpaceman/)
on an Android 16 device — thank you.)

The patch now adds the `USE_EXACT_ALARM` permission, so a freshly patched APK
just works. If you installed an **unpatched** APK, grant it by hand instead:

```bash
adb shell cmd appops set com.skylight SCHEDULE_EXACT_ALARM allow
# Recommended on 14–16 so Doze doesn't freeze the Pushy MQTT connection:
adb shell dumpsys deviceidle whitelist +com.skylight
adb shell cmd appops set com.skylight RUN_IN_BACKGROUND allow
adb shell cmd appops set com.skylight RUN_ANY_IN_BACKGROUND allow
```

**Android 16 and Private DNS.** If you point the frame at the server with static
DNS, also turn off opportunistic encrypted DNS, or Android 16 may quietly
upgrade the DHCP resolver to DNS-over-TLS and bypass your override:

```bash
adb shell settings put global private_dns_mode off
```
