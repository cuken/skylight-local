"""
skylight-local — a self-hosted backend for the Skylight Calendar device app.

Endpoints we implement are served locally; everything else proxies upstream so
the app keeps working while the migration is incomplete.
"""
from __future__ import annotations

import asyncio
import contextlib

import importlib
import pkgutil

import logging
import os
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import routers as routers_pkg
from . import webapi as webapi_pkg
from . import refresh
from .services import push_health
from .config import settings
from sqlalchemy.ext.asyncio import AsyncSession

from .db import get_session, init_db
from .webauth import WebError, web_error_handler

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-encoding",
    "content-length", "host",
}


log = logging.getLogger("skylight_local")
# uvicorn configures its own loggers and leaves ours unattached, so without
# this every refresh/media log line is silently discarded -- which cost real
# time debugging the refresh watcher.
if not log.handlers and not logging.getLogger().handlers:
    logging.basicConfig(
        level=os.environ.get("SKYLIGHT_LOG_LEVEL", "INFO").upper(),
        format="%(levelname)s:     %(name)s: %(message)s")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    # Pick up anything dropped in the media folder while we were down, so the
    # slideshow is current without waiting for the device to poll albums.
    try:
        from .routers.photos import sync_all_households
        found = await sync_all_households()
        if found:
            log.info("media: ingested %d new asset(s)", found)
    except Exception:                       # never let photos block startup
        log.exception("media: ingest failed")
    app.state.client = httpx.AsyncClient(timeout=settings.upstream_timeout,
                                         follow_redirects=False)
    # External calendars poll themselves from here. Started, never awaited: a
    # provider being slow or down must not hold up the device's own API.
    from . import scheduler
    scheduler.start()
    # Magic Import over email polls itself from here too, and for the same
    # reason: a mailbox being slow must not hold up the device's own API.
    from . import mailpoll
    mailpoll.start()
    # And over Signal (#287). Its own loop rather than a branch in mailpoll:
    # five-second cadence against a local bridge has nothing in common with a
    # two-minute IMAP poll but the word "inbox".
    from . import signalpoll
    signalpoll.start()
    try:
        yield
    finally:
        await signalpoll.stop()
        await mailpoll.stop()
        await scheduler.stop()
        await app.state.client.aclose()


def discover_routers(package=routers_pkg) -> list[APIRouter]:
    """
    Auto-include every `router` in an endpoint package.

    Deliberate: it means adding an endpoint module needs no edit to this file,
    so parallel work on different endpoints never collides here. Two packages
    use it — `routers` (the device contract) and `webapi` (`/api/v1`).
    """
    found: list[APIRouter] = []
    for mod in pkgutil.iter_modules(package.__path__):
        module = importlib.import_module(f"{package.__name__}.{mod.name}")
        router = getattr(module, "router", None)
        if isinstance(router, APIRouter):
            found.append(router)
    return found


def web_app_dir() -> Path:
    """Where `web/dist` ends up: next to the package in the image, or in the repo."""
    override = os.environ.get("SKYLIGHT_WEB_DIST")
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent.parent / "web" / "dist"


def _mount_web_app(app: FastAPI) -> None:
    """
    Serve the built SPA at `/app`.

    **Registered inside `create_app`, before the catch-all.** Routes match in
    declaration order and `/{full_path:path}` matches everything, so a mount
    added after `create_app()` returns would be shadowed by the passthrough --
    and with passthrough enabled the SPA's own assets would be fetched from
    Skylight's API instead of from disk.

    Absent (nobody ran the frontend build) is not an error: the API is perfectly
    usable on its own, so this says so rather than failing to boot.
    """
    dist = web_app_dir()
    index = dist / "index.html"
    if not index.is_file():
        @app.get("/app", include_in_schema=False)
        @app.get("/app/{rest:path}", include_in_schema=False)
        async def web_app_missing(rest: str = ""):
            return JSONResponse(
                {"error": {"code": "web_app_not_built",
                           "message": "No web app bundle. Run `bun run build` in "
                                      "web/, or set SKYLIGHT_WEB_DIST."}},
                status_code=503)
        return

    app.mount("/app/assets",
              StaticFiles(directory=dist / "assets"), name="web-assets")

    @app.get("/app", include_in_schema=False)
    @app.get("/app/{rest:path}", include_in_schema=False)
    async def web_app(rest: str = ""):
        """
        Serve a real file if there is one, otherwise `index.html`.

        The SPA owns its own routing, so a deep link like `/app/rewards` must
        return the shell rather than 404 -- and must never reach the
        passthrough, which would send it upstream.
        """
        candidate = (dist / rest).resolve() if rest else index
        try:
            candidate.relative_to(dist.resolve())
        except ValueError:                       # traversal attempt
            candidate = index
        if rest and candidate.is_file():
            return FileResponse(candidate)
        # `index.html` must not be cached, or a deploy leaves browsers holding a
        # shell that references hashed assets which no longer exist.
        return FileResponse(index, headers={"Cache-Control": "no-store"})


#: Response headers added to everything. Cheap, and none of them are
#: conditional on the route.
#:
#: * `nosniff` — the media route serves whatever a household dropped in the
#:   folder, typed by extension. Content sniffing is how a mislabelled file
#:   becomes script on our own origin, which is the origin the SPA and its
#:   tokens live on.
#: * `DENY` — nothing here is ever meant to be framed, and the web app holds a
#:   live session.
#: * `no-referrer` — media URLs are capability URLs (`assets.media_path`).
#:   A referrer header would leak one to any host a page links out to, which
#:   hands over the capability along with it.
#: * HSTS — set unconditionally rather than only on https. The deployment is
#:   behind TLS; a plain-http listener would be a mistake in its own right, and
#:   a browser that never sees the header is one downgrade away from sending a
#:   bearer token in clear.
#:
#: No CSP. The SPA's own needs are not catalogued here and a guessed policy
#: either breaks it or is too loose to mean anything -- worth doing properly,
#: separately.
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
}


def create_app() -> FastAPI:
    # `/docs` and `/openapi.json` are off unless asked for -- see
    # `Settings.api_docs`. FastAPI builds these from the same argument, so
    # passing None is what actually removes the route rather than hiding it.
    app = FastAPI(title="skylight-local", lifespan=lifespan,
                  docs_url="/docs" if settings.api_docs else None,
                  redoc_url="/redoc" if settings.api_docs else None,
                  openapi_url="/openapi.json" if settings.api_docs else None)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        for header, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(header, value)
        return response

    for r in discover_routers(routers_pkg):
        app.include_router(r)
    # Registered here rather than after `create_app()` returns: routes match in
    # declaration order and the passthrough at the bottom of this function
    # matches everything, so anything added later is shadowed by it.
    for r in discover_routers(webapi_pkg):
        app.include_router(r)

    # LaunchDarkly's path lives outside both our `/hq` device API and `/api/v1`
    # web API. Register it directly so it remains ahead of the final catch-all;
    # the handler itself also requires the exact LaunchDarkly Host.
    from .routers.feature_flags import launchdarkly_flags, launchdarkly_stream
    app.add_api_route("/msdk/evalx/contexts/{context}", launchdarkly_flags,
                      methods=["GET"], include_in_schema=False)
    app.add_api_route("/meval/{context}", launchdarkly_stream,
                      methods=["GET"], include_in_schema=False)

    # Scoped to `WebError`, never to `HTTPException` itself. `/hq` answers
    # `{"detail": {"errors": [...]}}` and the device parses exactly that, so a
    # handler on the base class would rewrite the device contract as a side
    # effect of adding a web API.
    app.add_exception_handler(WebError, web_error_handler)

    @app.exception_handler(RequestValidationError)
    async def validation_errors(request: Request, exc: RequestValidationError):
        """Web API gets the web envelope; everything else keeps FastAPI's."""
        if not request.url.path.startswith("/api/v1"):
            return await request_validation_exception_handler(request, exc)
        first = (exc.errors() or [{}])[0]
        location = [str(p) for p in first.get("loc", ()) if p not in ("body", "query")]
        return JSONResponse(
            WebError(422, first.get("msg", "Invalid request."),
                     code="unprocessable",
                     field=".".join(location) or None).payload(),
            status_code=422)

    # Any successful write to data the device caches schedules a push. One
    # middleware rather than a call in every handler: a route added later is
    # covered for free.
    #
    # **The status matters.** `calendar_refresh` invalidates the calendar and
    # nothing else, so sending it after a chore write achieved nothing -- and
    # the device does not poll chores on a timer either, so a task edited in
    # the web app stayed invisible on the panel until it changed day or
    # restarted. Each domain gets the status the app actually acts on; see
    # `refresh.py` for how that vocabulary was established.
    #
    # Path substrings, so `/hq/chores` and `/api/v1/chores` are both covered by
    # one entry.
    # **Ordered, first match wins.** Substrings alone are not enough: the
    # device's list paths are `/hq/frames/{name}/lists`, which contains both
    # "lists" and "frames", and matching "frames" there would fire a settings
    # push on every shopping-list edit. Nested resources come first.
    #
    # An empty tuple does not mean "no push". Lists and rewards are handled
    # *explicitly* in their own routers, because every status their handlers
    # understand is incremental and needs the entity in a `data` payload --
    # which a path-sniffing middleware cannot supply. They are listed here
    # anyway so the exception is visible rather than looking like an oversight.
    # See `refresh.py` for the shapes and #67 for how they were established.
    # **A write can touch more than one surface, so this maps to a tuple.** It
    # used to be one status per domain, and deleting a profile proved that too
    # narrow: `DELETE /api/v1/profiles/{id}` matched "profiles", sent
    # `categories_changed`, and stopped -- while the same request had just
    # reassigned 337 calendar events and every chore the profile owned. The
    # frame dropped the profile from its list and went on drawing its events in
    # the deleted profile's colour, because nothing ever told it the calendar
    # had changed (#196). Found live on 2026-08-15.
    #
    # Over-sending is close to free: `refresh.changed` coalesces a burst into
    # one delivery per distinct status, so the cost of naming a surface that did
    # not actually change is one MQTT message the device answers with a 304.
    # Under-sending costs a stale panel nobody can explain.
    _DOMAIN_STATUS: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("list_items", ()),            # explicit, see webapi/lists.py
        ("lists", ()),                 # explicit, see webapi/lists.py
        ("reward_points", ()),         # explicit, see webapi/rewards.py
        ("rewards", ()),               # explicit, see webapi/rewards.py
        ("chores", (refresh.CHORES,)),
        ("meals", (refresh.MEALS,)),
        ("recipes", (refresh.MEALS,)),
        ("sittings", (refresh.MEALS,)),
        ("photos", (refresh.ALBUMS,)),
        ("albums", (refresh.ALBUMS,)),
        # A profile is not just a name in a list: events and chores are drawn in
        # its colour and filed under it, so creating, renaming, recolouring or
        # deleting one changes all three surfaces.
        ("categories", (refresh.CATEGORIES, refresh.CALENDAR, refresh.CHORES)),
        ("profiles", (refresh.CATEGORIES, refresh.CALENDAR, refresh.CHORES)),
        ("calendar_events", (refresh.CALENDAR,)),
        ("countdowns", (refresh.CALENDAR,)),
        ("source_calendars", (refresh.CALENDAR,)),
        ("frames", (refresh.SETTINGS,)),
        ("household", (refresh.SETTINGS,)),
    )

    @app.middleware("http")
    async def refresh_device_after_calendar_writes(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if request.method in ("POST", "PUT", "PATCH", "DELETE") \
                and response.status_code < 400:
            for fragment, statuses in _DOMAIN_STATUS:
                if fragment in path:
                    if statuses:
                        await refresh.changed(*statuses)
                    break
        return response

    _mount_web_app(app)

    @app.get("/healthz", include_in_schema=False)
    async def healthz(session: AsyncSession = Depends(get_session)):
        # `build` is the commit this image was made from (#213). It is here so
        # that "is production on this commit?" is answerable by curl, by
        # anything, without deploy credentials -- see `Settings.build`.
        # `push` is here rather than behind an admin endpoint because this is
        # the page a person already curls, and #195 was invisible precisely
        # because every place anybody looked said "fine". A frame that
        # authenticates and receives nothing belongs in the same breath as
        # whether we are up at all.
        try:
            push = await push_health.summary(session)
        except Exception:                            # never fail the probe
            log.exception("healthz: push summary failed")
            push = None
        return {"ok": True, "build": settings.build,
                "passthrough": settings.passthrough,
                "upstream": settings.upstream_base if settings.passthrough else None,
                "push": push}

    @app.api_route("/api/v1/{rest:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def unknown_web_route(rest: str):
        """
        Stop `/api/v1` ever reaching the passthrough.

        Without this, a typo'd web route falls through to the catch-all below
        and — with `SKYLIGHT_PASSTHROUGH=1` set — is
        forwarded to Skylight's real API with the caller's headers attached.
        A 404 is the only correct answer for a surface that is entirely ours.
        """
        raise WebError(404, f"No such endpoint: /api/v1/{rest}")

    @app.api_route("/api/{rest:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def unknown_mobile_route(rest: str):
        """
        Stop `/api` ever reaching the passthrough either.

        Same hazard as `/api/v1` above, with a different reason for being
        certain. That surface is entirely ours, so a 404 is simply correct.
        This one is **Skylight's** contract, so "we have not implemented it
        yet" is a real state and forwarding it upstream looks superficially
        like the right thing — which is what `/hq` does, deliberately.

        It is not the right thing here, because of one asymmetry: a frame holds
        credentials the real service would accept, and a phone signed in to us
        holds a bearer token **we minted ourselves**. Upstream cannot do
        anything with it but 401. So the forwarded request can never succeed —
        while still handing Skylight the token, the path and the request body
        of whatever the app was trying to do. And an unexpected 401 is the one
        answer most likely to convince a client its session is dead, so the
        fallback does not merely fail, it fails in the shape of broken auth.

        **501, not 404**, and with the passthrough's own error body: that is
        exactly what this path already answers when `SKYLIGHT_PASSTHROUGH=0`,
        which is how production runs. Matching it means `/api` behaves
        identically whichever way the flag is set, rather than the flag
        quietly changing the contract.

        Declared after `/api/v1` so that surface keeps its own envelope, and
        after every router, so a real `/api` route always wins.
        """
        return JSONResponse(
            {"errors": [f"Not implemented locally: /api/{rest}"]},
            status_code=501)

    @app.api_route("/{full_path:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def passthrough(full_path: str, request: Request):
        """Anything without a local handler goes upstream, untouched."""
        if not settings.passthrough or not settings.upstream_base:
            return JSONResponse(
                {"errors": [f"Not implemented locally: /{full_path}"]}, status_code=501)

        url = f"{settings.upstream_base.rstrip('/')}/{full_path}"
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() not in HOP_BY_HOP}
        body = await request.body()
        client: httpx.AsyncClient = request.app.state.client
        try:
            upstream = await client.request(
                request.method, url, headers=headers, content=body,
                params=dict(request.query_params))
        except httpx.HTTPError as exc:
            return JSONResponse({"errors": [f"Upstream unreachable: {exc}"]},
                                status_code=502)
        out = {k: v for k, v in upstream.headers.items()
               if k.lower() not in HOP_BY_HOP}
        out["x-skylight-local"] = "proxied"
        return Response(content=upstream.content, status_code=upstream.status_code,
                        headers=out)

    return app


app = create_app()
