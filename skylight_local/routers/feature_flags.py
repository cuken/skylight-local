"""Local LaunchDarkly bootstrap response for the stock frame app.

The Android SDK fetches its initial flag set from
``clientsdk.launchdarkly.com/msdk/evalx/contexts/{context}``.  The context is
part of LaunchDarkly's cache key, but every frame in this deployment receives
the same local policy, so it is deliberately not interpreted here.

This route only answers on the LaunchDarkly hostname.  The normal Skylight
device hostname must never expose an unrelated vendor-compatible endpoint.
"""
from __future__ import annotations

import json
import asyncio
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..config import settings


@lru_cache(maxsize=1)
def _flags() -> dict:
    path = Path(settings.feature_flags_file)
    with path.open(encoding="utf-8") as source:
        return json.load(source)


async def launchdarkly_flags(context: str, request: Request):
    """Return the LaunchDarkly Android SDK bootstrap document."""
    host = request.headers.get("host", "").partition(":")[0].lower()
    if host != settings.feature_flags_host:
        raise HTTPException(404, detail="Not found")
    return JSONResponse(
        _flags(),
        headers={"Cache-Control": "no-store", "X-Skylight-Local": "flags"},
    )


async def _stream_events():
    # The Android SDK's `put` event accepts the same environment document as
    # the bootstrap endpoint. Keep the stream open so the public LaunchDarkly
    # stream can never patch the local policy back over it.
    yield f"event: put\ndata: {json.dumps(_flags(), separators=(',', ':'))}\n\n"
    while True:
        await asyncio.sleep(30)
        yield ": keep-alive\n\n"


async def launchdarkly_stream(context: str, request: Request):
    """Serve the LaunchDarkly mobile SDK's local EventSource stream."""
    host = request.headers.get("host", "").partition(":")[0].lower()
    if host != settings.feature_flags_stream_host:
        raise HTTPException(404, detail="Not found")
    return StreamingResponse(
        _stream_events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Skylight-Local": "flags-stream"},
    )
