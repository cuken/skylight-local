# How this was done

People asked how I got the Skylight calendar app running against my own server.
This is the long answer: what I tried, what worked, what didn't, and how AI coding agents did most of the work.

If you just want to run it, see [SETUP.md](SETUP.md).

- [The idea](#the-idea)
- [How the work got done](#how-the-work-got-done)
- [Step 1: Getting into a Skylight frame](#step-1-getting-into-a-skylight-frame)
- [Step 2: Watching it talk](#step-2-watching-it-talk)
- [Step 3: Reading the app's own contract](#step-3-reading-the-apps-own-contract)
- [Step 4: Building the server](#step-4-building-the-server)
- [Step 5: Getting it onto real hardware](#step-5-getting-it-onto-real-hardware)
- [The APK patch](#the-apk-patch)
- [Push: impersonating Pushy](#push-impersonating-pushy)
- [Feature flags](#feature-flags)
- [Plus](#plus)
- [The celebration add-ons](#the-celebration-add-ons)
- [The phone app](#the-phone-app)
- [Things that went nowhere](#things-that-went-nowhere)
- [Lessons](#lessons)
- [Timeline](#timeline)
- [Protocol cheat sheet](#protocol-cheat-sheet)

---

## The idea

I started out wanting to pull Skylight's firmware apart and build a similar calendar for home use.
A few hours in, I asked my agent a different question:

> "What about patching the APK to point to a self hosted API? Then we just build out a
> matching API that is compatible with their API."

That became the whole project: **keep their client, replace their server.** Skylight's frame app is a polished,
well-tested landscape touch UI. Rebuilding it would have been most of the work and come out worse.
Rebuilding the backend is "just" an API. Once the app is talking to you, you own the data, you decide
which features are on, and you can add your own (Google Calendar sync, importing flyers with an LLM,
shopping lists into a grocery cart, a Signal bot).

It's standing on their shoulders. That's also why this repo can't include their app (see [SETUP.md](SETUP.md#1-get-the-apk)).

---

## How the work got done

Almost all of the code, and most of the reverse engineering, was done by AI coding agents (mostly
Claude Code, some OpenAI Codex), with me directing. I handled the hardware, made the decisions, tested
on the real device and said when something was wrong. It's worth describing, because it's the reason
this went from "can I get the firmware?" to a working frame in about 28 hours.

**What I did:**

- Set the direction. The pivot above was mine, and so was the call not to open the case.
- Did all the physical work: USB cables, flashing SD cards, moving the frame between networks, tapping
  the screen.
- Tested on the real device and reported what I saw ("tasks are assigned to the wrong person",
  "weekly events vanish after two months").
- Pushed back when an agent was confidently wrong, or wandering off scope. A lot.
- Granted access one step at a time (the git server, a Linux box with Ghidra, the homelab) as the work
  needed it.

**What the agents did:**

- Device forensics over adb, the traffic capture, decompiling, and reading the decompiled code.
- Wrote the wiki and the issue tracker. On night one: *"push the current research into the repo wiki,
  then start creating a phased plan with git issues."* That turned into 16 issues across 7 milestones.
  It ended up at 145 issues and 150 PRs.
- Wrote the server and the tests. On night one I said *"tackle milestones 0-4 overnight ... use sub
  agents for each issue in phase 2, 3 and 4, have each sub agent create a feature branch with a worktree
  and then create an MR"*. By morning lists, chores, meals, rewards, calendar events with recurrence,
  countdowns and ICS import were merged as separate PRs, with 194 tests passing.

**What made the parallel agents work:**

- **Routers are auto-discovered.** Each agent dropped a new module into `skylight_local/routers/`
  instead of editing a shared `main.py`, so parallel PRs didn't conflict.
- **One git worktree per agent.** I learned this the hard way when two agents shared a checkout and one
  moved the other's HEAD.
- **Ground rules in `CONTRIBUTING.md`**: never invent the wire format, every endpoint needs an
  ownership-isolation test, and so on. Agents follow written rules much better than ones you said once.
- **Agents coordinated through issue comments.** The web-app agent and the device-API agent left each
  other notes on the tracker.

**Where agents went wrong:**

- **Mistaking busy for done.** The worst example was a side project: a fully de-obfuscated, rebuildable
  copy of the app (see [below](#things-that-went-nowhere)). The agent spent weeks renaming members
  *inside* third-party libraries that were about to be deleted anyway. Every check stayed green, because
  wasted work isn't broken work. I raised it five times. The real job turned out to be 631 renames, out
  of more than 2,600 made.
- **Concluding "impossible" too early.** *"Keep trying, this isn't impossible, stop trying to say it is"*
  is a real thing I typed. That one ended with Skylight's Android phone-app bundle signing in and
  rendering inside an iOS shell.
- **Unverified claims.** *"Please verify your assertion about communicating with LaunchDarkly directly,
  I don't think that's accurate."* It wasn't.

---

## Step 1: Getting into a Skylight frame

I borrowed a 27" Skylight Calendar Max for this. It has a Rockchip RK3566, 4 GB of RAM, and runs
Android 13 locked down as a kiosk.

**The kiosk only lets go after activation.** Before you activate the frame, the setup screen runs in
Android's lock-task mode. A USB keyboard wasn't detected and gestures did nothing. So the frame went on
an isolated network, activated against a throwaway Skylight account, and *then* got out of the kiosk
to Android's Settings. The trick that worked: hold the power button until the "Power off / Restart"
dialog shows, then pull the shade down with two fingers over and over until SystemUI falls over with
*"System UI keeps stopping."* That error dialog has an **App info** button, and App info lands you in
the real system menu — About tablet → Build number seven times → Developer options → USB debugging.
Someone else had already written this exact sequence up for the Calendar Max
([dinewby88/SkylightMaxCalendarADB](https://github.com/dinewby88/SkylightMaxCalendarADB)); it saved a
lot of poking. After that, `adb shell am start -a android.settings.SETTINGS` reopens Settings whenever
the Skylight app grabs the foreground again.

**What adb could and couldn't do.** It's a `user` build, so `adb root` is refused. The shell user could:

- pull the APKs (`adb pull $(adb shell pm path com.skylight)`)
- read logcat, take screenshots, and dump the UI tree with `uiautomator`
- record `getprop` and `dumpsys`, which later became the emulator profile

It couldn't read the app's data directory (the app runs as the system user) or any block device.

**There are three APKs and nothing else.**

| Package | What it is |
|---|---|
| `com.skylight` | The calendar app. Kotlin and Jetpack Compose, `sharedUserId="android.uid.system"`, platform-signed |
| `skylight.watchdog` | Kiosk enforcement, and the updater |
| `skylight.keyboard` | The on-screen keyboard |

**The firmware dump failed, and it didn't matter.** `adb reboot loader` drops the RK3566 into Rockchip's
loader mode with no hardware access, and `rkdeveloptool` can talk to it. But the eMMC reports
`Read Secure Mode: enabled`: only the bootloader region is readable. `boot`, `super` and `userdata` all
come back as `0xCC` filler. (`file(1)` will cheerfully describe filler as a device tree or text. Count the
distinct bytes before you believe a dump.) Unlocking the bootloader would have wiped the device, and I
wasn't going to open the case.

It turned out not to matter. **`/system` contains zero Skylight files**: it's stock Android 13 plus one
Rockchip overlay. Skylight doesn't ship OS images in practice. The frame reports its status to an API
endpoint every few minutes, and the reply names the next version of each APK to install, which the
privileged app installs silently. The APKs *are* the product.

That update check also told us something about how exposed the distribution is. `POST /hq/status_reports`
is unauthenticated — it takes a serial number and no password — and its reply carries a time-limited
download link (a Cloudflare R2 URL) for the current build. In other words a serial number alone, with no
account and no device in hand, is enough to be handed the APK, which is how we pulled builds to compare
without a frame tethered to a cable. Poking at it also mapped the update logic: whether `os_build_version`
is present is the only thing that decides whether the current build or the legacy one comes back (its
value is ignored), and reporting an older version code doesn't walk back through a chain of older builds —
there are only ever two on offer. (The setup guide deliberately doesn't lean on this; it has you copy the
app off a frame you own instead.)

---

## Step 2: Watching it talk

**No certificate pinning, anywhere.** That's the fact that made the whole project possible. If the app
trusts your CA, you can read and answer its traffic.

The real frame wouldn't take a CA (no root), so the capture ran on an **Android 13 emulator** on a Mac.
I used an arm64 `google_apis` image, which allows `adb root`:

```bash
emulator -avd skylight -writable-system -gpu swiftshader_indirect   # -gpu host crashes on macOS
adb root && adb remount
cp ~/.mitmproxy/mitmproxy-ca-cert.pem "$(openssl x509 -subject_hash_old -noout -in ~/.mitmproxy/mitmproxy-ca-cert.pem).0"
adb push <hash>.0 /system/etc/security/cacerts/
adb shell settings put global http_proxy 10.0.2.2:8080   # the -http-proxy flag is ignored
```

The stock emulator won't install the app as it ships (the platform signature again), so it was
re-signed with `sharedUserId` removed. That also made the app's private data readable with `run-as`.

The emulator was activated against the throwaway account, filled with data in every section, and driven
through every screen with `uiautomator dump` and `input tap`. A free Plus trial covered the paid
features. Two quirks of driving the UI that way: Compose reports every element as
`clickable="false"`, so you trust coordinates, and opening the keyboard shifts element bounds.

Result: **144 request/response pairs across 27 endpoints**, plus the app's LaunchDarkly flags and
the two feature bundles, free and Plus.

---

## Step 3: Reading the app's own contract

Captures only show the cases that happened to occur. The decompiled app shows every case it will accept.

`jadx` turns the 26.20.0 APK into about 16,300 Java files. It's R8-obfuscated (packages like `nk/` and
`ns/`), but Kotlin metadata keeps the source file names, and **kotlinx.serialization's generated
`$$serializer` classes survive intact**. Those are the contract:

- In the descriptor, `.k("field", true)` means **optional** and `.k("field", false)` means **required**.
  (`k` is the obfuscated `addElement(name, isOptional)`.)
- In `childSerializers()`, a field wrapped in `ev.a.c(...)` is **nullable**. That's the obfuscated
  `BuiltinSerializers.nullable`. A bare serializer is non-nullable.

The trap is that **optional and nullable are different things.** A field can be allowed to be missing
yet not allowed to be `null`. So "no value" has to be an *absent key*, never `"field": null`.

It matters more than you'd think, because **one bad field fails the whole list.** The server returns
200, the write is committed, and the frame shows a blank screen, "Tasks failed to load" or "Couldn't save
changes". Reading the serializers fixed a whole class of those bugs at once.

The other things that came out of the decompiled code:

- 154 request and response schemas ([`reference/api-schemas.json`](../reference/api-schemas.json))
- the push status vocabulary, confirmed by sending each value to a real frame and watching what it
  re-fetched
- requests are **form-encoded** (Retrofit `@FormUrlEncoded`), not JSON
- `InstantSecondsSerializer` means one timestamp in the whole API is epoch seconds rather than ISO 8601

---

## Step 4: Building the server

The first version was a mitmproxy addon (`skyproxy/`, still here for the record). It answered endpoints
I'd implemented and passed everything else to Skylight, so the app kept working while I took it over
one endpoint at a time. Its first and only handler answered the update check with "no updates", which
**pins the app on its current version forever**.

Sixteen minutes later that idea moved into a real service: **FastAPI, async SQLAlchemy and SQLite.**
The pass-through survived as a setting (`SKYLIGHT_PASSTHROUGH`, off by default now), and by the end of
the first day every screen was served locally.

There are three API surfaces in one app:

| | `/hq` | `/api` | `/api/v1` |
|---|---|---|---|
| client | the frame app | Skylight's phone app | my web app and scripts |
| shape | JSON:API, string ids, form bodies | JSON:API | plain JSON |
| can change? | **no**: reverse-engineered | **no** | yes, it's ours |

The rule in [CONTRIBUTING.md](../CONTRIBUTING.md) is **never invent the wire format.** The capture wins,
then the serializers, then nothing. And because the frame and the web app must agree on things like who
has how many reward stars, the domain logic lives in `services/` and both APIs are thin adapters over it.

**Tests weren't enough.** At one point there were 274 green tests, and three real bugs that only showed
up when I drove the actual app. The tests encoded *our understanding* of the client. After that, response
shapes were pinned to models, and anything that touched the wire got tested against the real app.

---

## Step 5: Getting it onto real hardware

The plan from day one was a Raspberry Pi behind a 16" touch panel. Waydroid was on the original plan,
but it was never used: the app runs on a real Android build.

**Android version matters.** On LineageOS 23.2 (Android 16) the app is killed every 2–5 seconds: signal
9, no crash log, plenty of free memory. On **LineageOS 20 (Android 13)**, the same version the Max
runs, it's fine. I used KonstaKANG's builds, first on a Pi 5, then on a Pi 4, whose Wi-Fi was much more
reliable.

So I stuck to Android 11–13 and assumed 14+ was a dead end. It isn't — [u/iAmSpaceman](https://www.reddit.com/user/iAmSpaceman/)
later ran it down. On Android 14+, `SCHEDULE_EXACT_ALARM` is denied by default for a sideloaded app, and the app's
cache-prewarm calls `AlarmManager.setExact()` right after the calendar opens. The `SecurityException`
is caught and handed to a release build's no-op logger, which immediately calls
`Process.killProcess(myPid())` — so the "signal 9, no crash log" I'd blamed on the OS was the app
quietly shooting itself. Declaring `USE_EXACT_ALARM` in the manifest (now part of `patch-apk.sh`), or
granting it at runtime with `adb shell cmd appops set com.skylight SCHEDULE_EXACT_ALARM allow`, makes
14, 15 and 16 work. A good reminder that "the OS is killing it" is sometimes an app catching its own
exception and lying about it.

**Then came seven hours of "Wi-Fi" problems.** The app sat on *"Something Went Wrong. Try checking your
Wi-Fi network."* We chased power supplies, overheating, a Wi-Fi driver crash, a USB Wi-Fi dongle, a ROM
rebuild and three Android versions. The message was lying. There were two real causes:

1. **A missing endpoint.** App 26.20.0 doesn't activate with the old six-digit code (`/hq/frames/bind`,
   which the emulator capture had used). It uses an **OAuth 2.0 device-authorization grant**:
   `/oauth/authorize_device` → `/oauth/token` → `/hq/device/activate` → `/hq/onboarding`. The server
   didn't have those yet, and *any* failed setup request produces that same Wi-Fi screen.
2. **A redacted API.** Since Android 10, `WifiInfo.getNetworkId()` returns `-1` to any app that isn't
   privileged, and the app checks for exactly that. So once it was no longer running as the system user,
   it could never believe it was connected. That one is fixed with a one-constant patch (next section).

When both were fixed, the frame activated against my server. A day later, *"Connected, no internet"*
turned out to be a global HTTP proxy left over from the capture setup. `curl` ignores that setting and
the app's HTTP library (OkHttp) honours it, so every hand-run test passed while the app reached nothing.

**Trust and DNS on the Pi** were straightforward with root: the CA went into
`/system/etc/security/cacerts/<subject_hash_old>.0`, and a DNS rewrite on the frame's network sent
`app.ourskylight.com` to the server.

**Then a cheap tablet.** The frame on my wall now is a generic Android 11 tablet sold as a "digital
calendar". Its `/system` is locked by dm-verity, so the CA couldn't go in the system store. Instead the
APK was repacked with a `network_security_config` that trusts the CA directly. That's now
`tools/patch-apk.sh --ca`, and it's why **you don't need root** to run this. Two more things the tablet
taught us: install with `--no-incremental`, and the app needs real internet access before it will finish
starting, even though it only talks to your server.

---

## The APK patch

[`tools/patch-apk.sh`](../tools/patch-apk.sh) makes four changes, plus an optional fifth:

1. **Remove `android:sharedUserId="android.uid.system"`** from the manifest. Skylight's app runs as the
   system user, which requires being signed with the platform key of the ROM it's on. Nobody else can do
   that, and without this change the APK won't install at all (`INSTALL_FAILED_SHARED_USER_INCOMPATIBLE`).

2. **Defeat the network-id check.** In `ns/h.smali` (an obfuscated `WifiConnectionStatusSource`), the
   compiled code is:

   ```smali
   invoke-virtual {v1}, Landroid/net/wifi/WifiInfo;->getNetworkId()I
   move-result v1
   const/4 v3, -0x1
   if-ne v1, v3, :cond_0     # networkId != -1  ->  connected
   ```

   Changing `-0x1` to `-0x2` makes "connected" always win. This is needed even when Wi-Fi works
   perfectly, because the value is redacted, not wrong.

3. **Force `isWifiEnabled()` to true** in the same class.

4. **Drop the `TRANSPORT_WIFI` requirement** from its network request, so Ethernet counts as connected.

5. **With `--ca`: bundle your CA** in `res/raw` and add a `network_security_config` that trusts it,
   alongside the system store.

Then it rebuilds with apktool, zipaligns and signs. **Keep the signing key.** Android won't accept an
update signed with a different key. Uninstalling wipes the app's data, and that un-pairs the frame. I
lost my first key when a temporary directory got cleaned up, and paid for it with a re-pairing.

What the patch costs you: the app can no longer manage Wi-Fi (use Android's Settings), can't use true
kiosk lock-task mode, can't read the device serial, and can't run Skylight's watchdog. Setting the app as
the home screen covers most of the kiosk behaviour.

What it deliberately **doesn't** do is touch features or entitlements. Those come from the server.

---

## Push: impersonating Pushy

The frame caches aggressively. It stores the calendar **one month at a time** and never re-fetches a
month it already has. No HTTP response can fix that. Only a push can.

The first push transport was `adb shell am broadcast` from the server to the frame. It was silently dead
for weeks: the receiver isn't exported, so the shell user can't deliver to it, and `am broadcast` reports
success anyway.

The real one: the app embeds the **Pushy** SDK and configures it on every launch with Skylight's
dedicated instance, `skylight-us-east-1.pushy.me`. So skylight-local plays Pushy:

- DNS sends that hostname to the server. Caddy answers the SDK's two HTTPS calls: `POST /register`
  returns `{token, auth}`, and `POST /devices/auth` returns `{success}`.
- **Mosquitto** with the `mosquitto-go-auth` plugin listens on 8883 with a certificate for the Pushy name.
  It asks skylight-local whether each connection and topic is allowed.
- The SDK connects with its token as username and client ID, and subscribes to a topic named after the
  token. Publishing `{"status": "calendar_refresh"}` there delivers it to the app as an intent.

Gotchas: the auth key must be **at least 45 characters**, because the SDK logs `authKey.substring(0, 45)`
before connecting. And if you forget the DNS override, the frame happily connects to Skylight's real
Pushy instance and simply never gets your updates.

The statuses that do something when sent bare: `calendar_refresh`, `chore_refresh`, `categories_changed`,
`meal_sitting_refresh`, `albums_changed`, `settings_updated`. Lists and rewards need the incremental
`action`/`data` form.

---

## Feature flags

The app reads feature flags from LaunchDarkly at `clientsdk.launchdarkly.com` (the bootstrap) and
`clientstream.launchdarkly.com` (a Server-Sent Events stream). Redirecting both names and serving a
local flag document turned on features that were built into the app but switched off. The Whiteboard
on the home screen was the fun one.

**You have to serve the stream too.** Overriding only the bootstrap works until the real stream
patches the flags back.

Related trap: **mitmproxy buffers SSE by default.** During the phone-app capture, that stalled
LaunchDarkly's stream, and the app sat on its login screen as if sign-in had failed. Set
`flow.response.stream = True` for hosts you aren't recording.

---

## Plus

Skylight Plus is decided by the server. The frame payload carries a `feature_bundle`, and
`bundle_name: "cal_plus"` (with its 24 keys) turns the Plus features on. The real work was elsewhere,
because the expensive Plus features (Magic Import, meal ideas, the AI assistant) run on Skylight's
servers. Patching the app to "unlock Plus" would give you menus with no kitchen behind them.

skylight-local implements the server side itself: Magic Import runs against your own choice of LLM, a
local model or a hosted one with your own API key.

One amusing inversion: `bundle_entitlement.available` means *"a bundle is available to buy"*, not "you
are entitled". Get it backwards and the frame shows a Plus upsell with a purchase QR code while every Plus
feature works.

---

## The celebration add-ons

Skylight's product includes some kid-friendly extras built around licensed character partnerships: a set
of premium character avatars, and a reward "celebration" — a short character animation the frame plays
instead of the plain "nice job" dialog when a profile on one of those avatars redeems a reward. The thing
my kids actually wanted. ("My kids would LOVE this feature.") Serving it meant answering two questions:
what does the frame expect in its responses, and where does the artwork come from. The first is interface
data; the second is licensed creative content, which this project does not redistribute.

**Working out the interface was the interesting part, because these records are deliberately not listed
anywhere.** The obvious endpoint, the avatars index (`/hq/avatars` and `/api/avatars`), returns only the
stock avatars no matter what you ask it. A premium character's record exists only in the `included` block
of `GET /api/frames/{frame}/categories`, and *only* while an avatar is actually assigned to it. There's
no "list them all" call. But that turned out to be a trivial obstacle: on an emulator bound to a throwaway
account, assign the avatar to a profile (`PATCH /api/.../categories/{id}`), read the categories response
back, and the whole record is right there in `included` — an id, two on-screen layout fields, a cache key,
a message, and a file name. Do that once per avatar and you have the lot. Each is small and entirely
interface data; the only subtlety is that the app matches a character by its exact name string.

[`reference/reward-animations.json`](../reference/reward-animations.json) carries a generic, non-branded
example of that record shape — enough to show the structure and drive the code, with none of the licensed
content.

**The artwork is the part this project doesn't touch.** The images are large animated WebP, served from
Skylight's own storage under signed URLs that expire within hours, so there was never a stable link to
point at — you'd grab each one while it was valid. It's licensed art, so it isn't in this repo any more
than the app itself is. The server matches animations and avatar pictures by file name out of
`SKYLIGHT_ANIMATION_DIR` / `SKYLIGHT_AVATAR_DIR`, and when a file is missing it just leaves that
celebration out and the frame shows the plain dialog. The optional "cinematic" screensaver album works the
same way — metadata and mechanism here, art supplied by whoever runs it.

---

## The phone app

Skylight's phone app (`com.skylightframe.mobile`) is React Native with Expo and Hermes, and shares no
code with the frame app. It uses the same host but a different path space: `/api/frames/{id}/...`
instead of `/hq/...`.

There were three sources, from weakest to strongest:

1. **A capture** (only 33 endpoints, few of them writes).
2. **Probing the real API** with a test account. Unrouted paths answer a generic 404, while routed
   ones answer with their own errors. That maps the surface without changing anything.
3. **The web build.** ourskylight.com serves an Expo *web* build of the same app: one big, readable
   JavaScript file with 134 method-and-path pairs and their request bodies. In hindsight this
   *"should have been the first stop, not the third."*

The server answers all of its reads, and 102 of its 134 calls overall. Pointing a phone at it needs the
same DNS and CA tricks as the frame, which is much harder on a phone you carry around, so it's
experimental (see [mobile.md](mobile.md)). Everyone in my house uses iPhones, so there's also a separate,
unreleased experiment running Skylight's Android JavaScript bundle unmodified inside an iOS React Native
shell. It works, and it isn't part of this repo.

---

## Things that went nowhere

| Attempt | What happened |
|---|---|
| Dumping the firmware | The loader can only read the bootloader region, and there was nothing of Skylight's in `/system` anyway |
| Collecting old app versions from the update check | Only two builds are ever offered (current and legacy). Claiming an older version doesn't walk a chain |
| Waydroid | Planned, never needed. The app runs on a native Android build |
| Android 16 (and 14/15) | The app self-kills every few seconds — a swallowed exact-alarm `SecurityException`, not the OS. Add `USE_EXACT_ALARM` (now in the patch) or grant it with `appops` |
| adb as the push transport | Silently dead for weeks; replaced by MQTT |
| Patching the app to unlock Plus | Pointless: it's server-decided, and the work is server-side |
| Overriding only the flag bootstrap | The live stream reverted it |
| **A fully de-obfuscated, rebuildable app** | About a month of agent time undoing R8: identifying ~1,100 renamed library packages, renaming Skylight's calls into them, then swapping in the real Maven libraries so the app could be edited like a normal project. It was paused unfinished. The frame never ran it; it still runs the stock APK with the small patch above |
| Signal on a Google Voice number | Registration returns success and never delivers the code. A real SIM works |
| Instacart | No API key available to individuals. Amazon and Kroger hand-offs instead |

---

## Lessons

1. **"Something Went Wrong. Try checking your Wi-Fi network" is never about Wi-Fi.** It appears for
   any failed request during setup. Read the server log first.
2. **Look for a stale global HTTP proxy first.** It cost more time than anything else in the project.
3. **Read the serializers instead of guessing.** Optional isn't nullable. One bad field blanks a whole
   screen behind a 200.
4. **Tests of your model of the client prove nothing about the client.** Drive the real app, and
   compare whole response bodies, not substrings.
5. **Silent failures need loud health checks.** Push records every outcome, and "published to nobody"
   counts as a failure.
6. **Keep your signing key.**
7. **Check whether the client caches before blaming the server.** The calendar caches per month, and
   avatars only refresh on push.
8. **With agents, write the rules down, give each agent its own worktree, and check "done" against
   the actual goal.** Green checks only mean nothing broke.

---

## Timeline

All in 2026.

| When | What |
|---|---|
| Aug 6, afternoon | "Where can I download the firmware?" Researched the phone app and UI |
| Aug 6, evening | Borrowed a Calendar Max. Kiosk escape after activation, adb, APKs pulled, firmware dump attempted |
| Aug 6, ~23:20 | The pivot: keep their app, replace their server |
| Aug 6, ~23:40 | Emulator capture of every screen |
| Aug 7, 00:12 | Capture, schemas and flags committed. `skyproxy` written |
| Aug 7, 00:28 | FastAPI server, "phase 0+1": auth, device lifecycle, Plus, update pinning |
| Aug 7, overnight | Parallel agents: lists, chores, meals, rewards, calendar + recurrence, countdowns, ICS. 194 tests |
| Aug 7, day | Real-app bugs fixed. Pi 5 on LineageOS. Seven hours of "Wi-Fi" |
| Aug 7, 19:54 | OAuth device-grant activation. **The Pi activates against the server** |
| Aug 7–8 | Dockerized, deployed behind Traefik, private CA, DNS rewrite |
| Aug 8–10 | Web app and `/api/v1`. Keycloak sign-in. Google Calendar sync |
| Aug 10 | Pushy-compatible MQTT push replaces adb |
| Aug 11–12 | Recipe import, holidays, Amazon cart, Magic Import (HTTP, email, PDF), LLM providers, Kroger |
| Aug 14 | Frame moves to a Pi 4. Pairing now needs approval in the web app |
| Aug 15 | Local LaunchDarkly flags: Whiteboard, Day View |
| Aug 18–21 | Phone app: captured, probed, served |
| Aug 24 | Hardened for exposure to the internet. Magic Import over Signal |
| Sep 14 | Frame moves to a generic Android 11 tablet with a CA-bundling patch |
| Sep 22 | Rebuildable-app experiment paused |

---

## Protocol cheat sheet

For anyone extending this. The details are in [`reference/`](../reference/) and the router modules.

- **Hosts:** `app.ourskylight.com` (API), `skylight-us-east-1.pushy.me` (push, HTTPS and MQTT on 8883),
  `clientsdk.launchdarkly.com` and `clientstream.launchdarkly.com` (flags). Analytics and OpenWeatherMap
  are called directly and can be left alone.
- **Auth:** HTTP Basic, with the frame name as the user and its 36-character token as the password.
  skylight-local also accepts Bearer.
- **Activation:** OAuth 2.0 device grant (RFC 8628). OAuth errors must be **top-level**
  `{"error": "authorization_pending"}`. FastAPI's default `{"detail": ...}` makes the app restart the
  grant. `device/activate` must return the frame's real token, or the app falls back to a different
  credential and half the endpoints return 401.
- **Format:** JSON:API (`data` / `included` / `meta`), string ids, form-encoded request bodies, `PUT`
  for updates. Collections must match their serializer exactly: the lists collection has no `meta` key.
- **Recurrence:** RFC 5545 `RRULE` for calendar events *and* meal sittings.
- **Caching:** `ETag` / `If-None-Match` and `304`s. The calendar is cached per month on the device and
  only a push invalidates it.
- **Photos:** a sync channel (`/hq/messages?sync_token=`). The per-item `sync_token` must be numeric,
  because the app runs `Long.parseLong` on it.
- **Updates:** the status-report reply's `next_*` fields name APKs to install. Returning `null` pins the
  app on its current version.
- **Entitlement:** `feature_bundle.bundle_name = "cal_plus"`. `basic` *omits* keys rather than setting
  them false.
- **Chores:** "one chore for three kids" is three rows sharing a `group`/`series`. Status is `completed`
  on `/hq` but `complete` on `/api`.
- **New households:** upstream seeds two lists and four meal categories. An empty household renders
  blank screens.
