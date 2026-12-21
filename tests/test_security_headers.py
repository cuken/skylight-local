"""
The headers and the schema gate.

Both exist because this server stopped being a LAN-only thing. Neither
authorises anything -- they remove free wins from anyone poking at a published
origin, which is the whole of what they are for.
"""
from __future__ import annotations

import pytest

from skylight_local.config import settings
from skylight_local.main import create_app


async def test_every_response_carries_the_security_headers(client):
    r = await client.get("/healthz")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["strict-transport-security"].startswith("max-age=")


async def test_media_responses_send_no_referrer(client):
    """
    Media URLs are capability URLs, so the referrer must never carry one.

    A photo opened in a browser that then follows a link would otherwise hand
    the capability to whatever it navigated to.
    """
    r = await client.get("/media/%s/nope.png" % ("a" * 16))
    assert r.headers["referrer-policy"] == "no-referrer"


def test_the_schema_is_not_served_by_default(monkeypatch):
    monkeypatch.setattr(settings, "api_docs", False)
    paths = {getattr(r, "path", None) for r in create_app().routes}
    assert "/openapi.json" not in paths
    assert "/docs" not in paths
    assert "/redoc" not in paths


def test_the_schema_is_available_when_asked_for(monkeypatch):
    """Development still wants it; it is a flag, not a removal."""
    monkeypatch.setattr(settings, "api_docs", True)
    paths = {getattr(r, "path", None) for r in create_app().routes}
    assert "/openapi.json" in paths
    assert "/docs" in paths
