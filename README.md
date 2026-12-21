# skylight-local

Run the **Skylight Calendar frame app** against **your own server**.

Keep Skylight's polished family-calendar UI, on hardware you choose, with no cloud
account behind it. Your calendar, chores, lists, meals, rewards and photos live in a
SQLite file on your network.

> **Not affiliated with Skylight.** This is an independent, personal interoperability
> project. It doesn't include Skylight's app and can't give you one: you supply your own
> copy (see [Get the APK](docs/SETUP.md#1-get-the-apk)). It never contacts Skylight's
> servers. If you like Skylight's product, buy it. This exists for people who want to
> self-host theirs.

## What it is

```
 Android device running the Skylight frame app (lightly patched to install off Skylight hardware)
        │  DNS sends app.ourskylight.com (and push + flags hosts) to your server
        ▼
 Caddy (TLS with your own CA) ──► skylight-local (FastAPI + SQLite) ◄── web app, scripts, agents
        │
 mosquitto (push, so edits appear on the frame instantly)
```

- **The frame API (`/hq`)**: the API the frame app expects, rebuilt from captured traffic and the app's
  own serializers. Calendar with recurrence, countdowns, chores and up-for-grabs, lists, meals and recipes,
  rewards and stars, photos, sleep mode, settings.
- **Live updates** through a Pushy-compatible MQTT broker, so an edit shows up on the frame in about a second.
- **Plus features, served locally**: the app's Plus screens are switched on by the server, and the
  server-side parts (like Magic Import) are implemented here.
- **A web app** (`/app`) for everything, from a phone or a laptop.
- **Extras Skylight doesn't have**: Google Calendar two-way sync, ICS subscriptions, Magic Import from a
  photo, PDF, email or Signal message using your own LLM (local or hosted), shopping lists to an Amazon or
  Kroger-family cart, and a plain JSON API with service accounts for scripts and AI agents.
- **Phone app support (experimental)**: the `/api` surface Skylight's phone app uses.

## Local-first by design

The point of this project is that your family's calendar, chores, lists, photos and the rest live
on **your** network — in a SQLite file and a photo folder you can see, back up and delete — and that
the frame never phones home. Out of the box it talks to nothing but your own server. No Skylight
account, no telemetry, no cloud copy of your household.

Two optional backend services are the honest exceptions, and only if **you** turn them on and point
them at **your own** accounts:

- **Calendars.** Two-way Google Calendar sync and ICS subscriptions are there because that's where
  many people's events already live. They're off until you add an account, and you can run purely on
  the calendar stored locally instead.
- **Magic Import / the AI assistant.** Turning a photo, PDF or email into calendar entries and the
  meal/assistant features need an LLM. You choose the backend: a **local** model via Ollama keeps
  that on your network too, or a hosted one (Claude, etc.) with your own API key if you'd rather trade
  some privacy for quality. Nothing is sent anywhere until you configure a provider.

Everything else — pairing, push, the web app, Plus screens, rewards, photos — is fully local with no
third party involved.

## Getting started

- **[Setup guide](docs/SETUP.md)**: server, certificates, DNS, patching and installing the app, and pairing
- **[How it was done](docs/HOW-IT-WAS-DONE.md)**: the reverse engineering, the dead ends, and how AI
  agents did most of the work
- **Using an AI coding agent?** Have it read [AGENTS.md](AGENTS.md) first

You'll need a Docker host, an **Android 11–13** device for the frame (a cheap tablet works, no root
needed), a way to override DNS for that device, and the Skylight frame app 26.20.0 pulled from a frame you own.

## About the app itself

This repo can't distribute Skylight's APK: it's their copyrighted software. What it ships is
[`tools/patch-apk.sh`](tools/patch-apk.sh), which modifies *your* copy. It removes the system-only
`sharedUserId`, works around a Wi-Fi check that can't pass outside Skylight's own firmware, and optionally
bundles your CA. Features and entitlements are never patched; those come from the server.

## Docs

| | |
|---|---|
| [docs/SETUP.md](docs/SETUP.md) | Installation, start to finish |
| [docs/HOW-IT-WAS-DONE.md](docs/HOW-IT-WAS-DONE.md) | The write-up |
| [docs/webapp.md](docs/webapp.md) | The web app, OIDC/Keycloak sign-in, Google Calendar |
| [docs/agents.md](docs/agents.md) | Driving it from scripts or LLM agents (`/api/v1`) |
| [docs/mobile.md](docs/mobile.md) | Skylight's phone app against this server |
| [docs/exposure.md](docs/exposure.md) | Before you put it on the internet |
| [docs/amazon.md](docs/amazon.md), [docs/harristeeter.md](docs/harristeeter.md) | Shopping-list hand-offs |
| [docs/signal.md](docs/signal.md) | The Signal bot |
| [reference/](reference/) | API reference from captures, request/response schemas, feature bundles |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Code conventions, the three API surfaces, testing |

## Layout

```
skylight_local/     the server
  routers/            /hq (frame) and /api (phone app) endpoints, auto-discovered
  webapi/             /api/v1, the web app's JSON API
  services/           domain logic shared by all three
web/                the web app (React + Vite, built with Bun)
deploy/             Caddyfile and mosquitto.conf for docker-compose.yml
tools/              patch-apk.sh, make-certs.sh, rotation helpers, dev scripts
reference/          observations from captured traffic and the app's serializers
frame-rotate/       a tiny on-device app to rotate the screen
skyproxy/           the original mitmproxy prototype, kept for the record
tests/              pytest suite
```

## Development

```bash
tools/dev-venv.sh
.venv/bin/pytest -q
.venv/bin/python -m uvicorn skylight_local.main:app --reload
```

See [CONTRIBUTING.md](CONTRIBUTING.md). The first rule: **never invent the wire format.**

## Legal

Built for interoperability and personal self-hosting, using a Skylight frame I had access to. No Skylight code,
binaries, fonts or artwork are included. `reference/` contains observations of the API: endpoint shapes,
field names and responses from a test account. Skylight is a trademark of its owner, used here only to
say what this works with.

MIT licensed. See [LICENSE](LICENSE). No warranty: this runs a modified copy of someone else's app, and
an update to that app or its servers could break it at any time.
