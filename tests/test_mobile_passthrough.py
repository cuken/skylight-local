"""
`/api` must never reach the passthrough.

The catch-all forwards anything unhandled to Skylight's real API with the
caller's headers and body. For `/hq` that is the migration model and is
deliberate — a frame holds credentials the real service would accept. For `/api`
it cannot work: a phone signed in here holds a bearer token **we** minted, which
upstream can only 401.

So the fallback can never succeed, and pays for that with the token, the path
and the body of whatever the app was doing. Worse, an unexpected 401 is the
answer most likely to convince a client its session is dead, so it fails in the
shape of broken auth.

**Nothing here touches the network.** An earlier version pointed the upstream at
an unroutable host and inferred "the request did not escape" from a status code.
That is two things wrong: it made the suite depend on how a particular resolver
answers a reserved domain, and it only ever proved something about the response.
The stub below records what the passthrough actually tried to send, so the
assertion is the real property — *was an outbound request attempted at all* —
and it is the same answer on every machine.
"""
from __future__ import annotations

import httpx
import pytest

from skylight_local.config import settings


class Upstream:
    """
    Stands in for `app.state.client`, which the lifespan normally creates and
    the ASGI transport never runs.

    Records every attempt and then fails the connection, so a request that
    escapes is both *visible* (in `calls`) and harmless (it goes nowhere).
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def request(self, method, url, **kwargs):
        self.calls.append((method, str(url)))
        raise httpx.ConnectError("the test upstream is not reachable")


@pytest.fixture
def upstream(app):
    """Passthrough on, aimed at the recorder rather than at Skylight."""
    previous = settings.passthrough, settings.upstream_base
    settings.passthrough = True
    settings.upstream_base = "https://upstream.test"
    recorder = Upstream()
    app.state.client = recorder
    yield recorder
    settings.passthrough, settings.upstream_base = previous


@pytest.mark.parametrize("path", [
    "/api/nonsense",
    "/api/frames/1/nonsense",
    "/api/user/extra",
    "/api/purchases",              # a real upstream resource we do not serve
    "/api/share_token_redemptions",
])
async def test_unknown_api_paths_are_answered_locally(client, upstream, path):
    r = await client.get(path)
    assert r.status_code == 501, r.text
    assert r.json()["errors"] == [f"Not implemented locally: {path}"]
    assert upstream.calls == [], "the request escaped to the upstream"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_writes_do_not_escape_either(client, upstream, method):
    """
    A write is the case that matters: the forwarded body is the content of
    somebody's chore or list item.
    """
    r = await client.request(method, "/api/frames/1/nonsense",
                             json={"summary": "private"})
    assert r.status_code == 501, r.text
    assert upstream.calls == []


async def test_a_bearer_token_is_not_forwarded(client, phone, upstream):
    """The token is ours and means nothing upstream, so sending it is pure cost."""
    headers, frame_id = phone
    r = await client.get(f"/api/frames/{frame_id}/nonsense", headers=headers)
    assert r.status_code == 501
    assert upstream.calls == []
    assert "x-skylight-local" not in r.headers        # never proxied


async def test_the_answer_does_not_depend_on_the_flag(client, phone, app):
    """
    501 with the passthrough's own body, on purpose: it is what this path
    already answered when `SKYLIGHT_PASSTHROUGH=0`, which is how production
    runs. `/api` behaves the same whichever way the flag is set.
    """
    headers, _frame_id = phone
    off = await client.get("/api/nonsense", headers=headers)

    previous = settings.passthrough, settings.upstream_base
    settings.passthrough = True
    settings.upstream_base = "https://upstream.test"
    app.state.client = Upstream()
    try:
        on = await client.get("/api/nonsense", headers=headers)
    finally:
        settings.passthrough, settings.upstream_base = previous

    assert off.status_code == on.status_code == 501
    assert off.json() == on.json()


async def test_real_api_routes_still_win(client, phone, upstream):
    """The guard is declared after every router, so it can shadow nothing."""
    headers, frame_id = phone
    for path in ("/api/user", "/api/plus_access", "/api/frames",
                 "/api/frames/calendar", f"/api/frames/{frame_id}",
                 f"/api/frames/{frame_id}/chores"):
        assert (await client.get(path, headers=headers)).status_code == 200, path
    assert upstream.calls == []


async def test_api_v1_keeps_its_own_envelope(client, upstream):
    """
    Declared first, so a typo'd web route still gets the web app's error shape
    rather than the phone's — two surfaces, two contracts.
    """
    r = await client.get("/api/v1/nonsense")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"
    assert upstream.calls == []


async def test_hq_still_falls_through(client, upstream):
    """
    The frame's surface keeps the fallback deliberately, and this is the test
    that gives the ones above their meaning: without it they only prove `/api`
    returns 501, not that anything else still forwards.

    Here the outbound attempt is exactly what is being asserted — the 502 is
    the passthrough catching the stub's connection failure.
    """
    r = await client.get("/hq/something-we-have-not-implemented")
    assert r.status_code == 502
    assert "Upstream unreachable" in r.json()["errors"][0]
    assert upstream.calls == [
        ("GET", "https://upstream.test/hq/something-we-have-not-implemented")]
