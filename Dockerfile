# skylight-local. Used by docker-compose.yml; see docs/SETUP.md.
#
# Two things make this image less trivial than "pip install and run uvicorn":
#
#   * `adb`. The fallback push transport (SKYLIGHT_REFRESH_COMMAND, see
#     skylight_local/refresh.py) shells out to it when MQTT isn't configured.
#     Refresh failures are deliberately swallowed so they cannot fail the write
#     that triggered them, so a missing adb would be a SILENT loss of function.
#
#   * `tzdata`. Debian slim ships without the zoneinfo database and Python's
#     `zoneinfo` has no bundled fallback. Chore rollover, countdowns and event
#     expansion all use the household's time zone, and chores.py catches the
#     lookup failure and falls back to UTC -- so without tzdata the frame would
#     quietly roll chores over at the wrong hour, with nothing in the logs. Explicit dependency, not an accident of the base image.
#
# Build stage keeps pip and the build backend out of the runtime layer.

# ---------------------------------------------------------------------------
# The web app. Built with Bun rather than Node, so one toolchain builds it in
# development and here, and the lockfile stays meaningful. Bun is a BUILD dependency only -- the runtime stage below stays
# python + adb, and ships static files.
# ---------------------------------------------------------------------------
FROM oven/bun:1-alpine AS web

WORKDIR /web
# Manifest first, so a source-only change reuses the cached install layer.
COPY web/package.json web/bun.lock* ./
RUN bun install --frozen-lockfile || bun install
COPY web/ ./
RUN bun run build


FROM python:3.12-slim AS build

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# A venv rather than the system site-packages: it makes the COPY into the
# runtime stage a single self-contained directory.
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /src
COPY pyproject.toml ./
COPY skylight_local ./skylight_local
RUN pip install .


FROM python:3.12-slim

# `adb` is Debian's android-platform-tools client (the package was called
# android-tools-adb before bullseye). tzdata as above. No recommends: adb pulls
# in a desktop's worth of them otherwise.
RUN apt-get update \
    && apt-get install -y --no-install-recommends adb tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /opt/venv /opt/venv

# The SPA. `skylight_local` is installed into site-packages, so the repo's
# `web/dist` is nowhere near it in the image -- SKYLIGHT_WEB_DIST points at
# this instead. Without it `main.web_app_dir()` finds nothing and /app
# answers 503 rather than serving.
COPY --from=web /web/dist /opt/web
COPY reference/flags.json /opt/skylight/flags.json
# The celebration records. Like the flags above, `reference/` is not installed
# with the package, so the default path resolves inside the repo and finds
# nothing here -- which serves `reward_animations: []` and loses the
# celebration silently, exactly the failure this data exists to fix.
COPY reference/reward-animations.json /opt/skylight/reward-animations.json
# The bundled US holidays calendar, for the same reason: data/ isn't installed
# with the package, so ingest.py's default path doesn't exist in the image.
COPY data/us_holidays.ics /opt/skylight/us_holidays.ics

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SKYLIGHT_DB=sqlite+aiosqlite:////data/skylight.db \
    SKYLIGHT_MEDIA_DIR=/media \
    SKYLIGHT_AVATAR_DIR=/avatars \
    SKYLIGHT_WEB_DIST=/opt/web \
    SKYLIGHT_FLAGS_FILE=/opt/skylight/flags.json \
    SKYLIGHT_REWARD_ANIMATIONS_FILE=/opt/skylight/reward-animations.json \
    SKYLIGHT_HOLIDAYS_FILE=/opt/skylight/us_holidays.ics \
    HOME=/home/skylight

# Non-root, with a FIXED uid/gid because the bind mounts' ownership has to be
# set from the host side -- see docs/SETUP.md. 10001 is out of the way of
# anything a host allocates locally.
RUN groupadd --gid 10001 skylight \
    && useradd --uid 10001 --gid 10001 --home-dir /home/skylight --create-home skylight \
    && mkdir -p /data /media /avatars /home/skylight/.android \
    && chown -R 10001:10001 /data /media /avatars /home/skylight

# The database lives here. Declared as a volume so an operator who forgets the
# bind mount at least keeps it across a container restart.
VOLUME ["/data"]

USER skylight
WORKDIR /home/skylight

EXPOSE 8000

# urllib rather than curl/wget so the runtime layer stays at python + adb.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status == 200 else 1)"]

# --forwarded-allow-ips: we are always behind a reverse proxy (Caddy in
# docker-compose.yml), so the peer address is the proxy, never the device.
# Nothing in the app trusts the client IP for auth, but logging needs it.
# Last on purpose: this changes every commit, so anything below it would be
# rebuilt every time. Everything expensive is already above (#213).
ARG SKYLIGHT_BUILD=dev
ENV SKYLIGHT_BUILD=$SKYLIGHT_BUILD

CMD ["uvicorn", "skylight_local.main:app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
