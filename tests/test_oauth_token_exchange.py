"""The token exchange: 422 for an anonymous caller, a token for a known frame."""


async def test_returns_422_with_the_captured_body(client):
    """
    Upstream answers 422 {"errors": ["Fingerprint is required."]} because the
    device sends an empty fingerprint. The STATUS is what matters: 501 (our
    old catch-all) is a retryable server fault, so the client's
    AuthenticationInterceptor spins on it and never issues the requests behind
    it -- 9 of 11 requests in one session were this call, and Lists stayed
    blank. 422 is terminal, so the client moves on with Basic auth.
    """
    r = await client.post("/hq/oauth_legacy_token_exchange", json={
        "skylight_api_client_device_fingerprint": "",
        "skylight_api_client_device_platform": "skylight_device",
        "skylight_api_client_device_name": "skylight-local-2222",
        "skylight_api_client_device_os_version": "13",
        "skylight_api_client_device_app_version": "26.20.0",
    })
    assert r.status_code == 422, "must NOT be 5xx -- the client retries those"
    assert r.json() == {"errors": ["Fingerprint is required."]}


async def test_an_anonymous_caller_still_gets_the_captured_422(client):
    """
    The 422 fallback is the safety property of making this endpoint succeed:
    anything that cannot prove which frame it is sees exactly the old behaviour.
    """
    r = await client.post("/hq/oauth_legacy_token_exchange", json={})
    assert r.status_code == 422


# ---- the success path --------------------------------------------------------

async def test_a_known_frame_gets_a_token_despite_an_empty_fingerprint(client, bound):
    """
    We stop mimicking upstream's rejection once we know who is asking.

    Upstream refuses because it wants a real device fingerprint for its fleet;
    the app cannot produce one here because it is not platform-signed and
    `Build.getSerial()` is denied (#33). Refusing costs a permanent "Your device
    needs to be reset to connect to Skylight" banner, so a frame we recognise
    gets a token with the fingerprint left empty.
    """
    _n, _t, hdr = bound
    r = await client.post("/hq/oauth_legacy_token_exchange", headers=hdr, json={
        "skylight_api_client_device_fingerprint": "",
        "skylight_api_client_device_platform": "skylight_device",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "Bearer"
    assert body["access_token"]
    assert body["refresh_token"]
    # DurationSeconds / InstantSeconds are integers on the wire, not ISO strings
    # -- the same trap as /oauth/token.
    assert isinstance(body["expires_in"], int)
    assert isinstance(body["created_at"], int)


async def test_the_issued_token_actually_authenticates(client, bound):
    """
    The point of the exchange: the client may start sending this token instead
    of Basic. If it did not authenticate, the frame would go dark at that moment.
    """
    _n, _t, hdr = bound
    tok = (await client.post("/hq/oauth_legacy_token_exchange", headers=hdr,
                             json={})).json()["access_token"]
    r = await client.get("/hq/categories", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200, r.text


async def test_repeated_exchanges_are_idempotent(client, bound):
    """The client calls this on a timer; it must not mint a grant every time."""
    _n, _t, hdr = bound
    a = (await client.post("/hq/oauth_legacy_token_exchange", headers=hdr,
                           json={})).json()["access_token"]
    b = (await client.post("/hq/oauth_legacy_token_exchange", headers=hdr,
                           json={})).json()["access_token"]
    assert a == b
