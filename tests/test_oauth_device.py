"""
The modern activation flow: OAuth 2.0 device authorization (RFC 8628).

App 26.20.0 does NOT use /hq/frames/bind. Its Activation2Api calls
/oauth/authorize_device immediately after network selection; our 501 there is
what produced the "Something Went Wrong -- check your Wi-Fi" screen for hours.

Field names and types come from the client's kotlinx serializers:
  ok.b                  user_code, verification_uri_complete, interval, device_code
  OauthTokenResponse    access_token, token_type, expires_in, refresh_token,
                        scope, created_at   -- ALL required
  interval / expires_in DurationSecondsSerializer -> integer seconds
  created_at            InstantSecondsSerializer  -> integer EPOCH seconds

Grants start UNAPPROVED (#177). These used to auto-approve, which meant any
device that could reach the server minted itself a frame; the helpers below
approve through the web API because that is now the only way through.
"""
import datetime as dt

#: Why these assert the whole body rather than "is the word in there somewhere".
#: The first cut of these tests used `"authorization_pending" in str(r.json())`,
#: which passes for `{"detail": {"error": ...}}` just as happily as for
#: `{"error": ...}` -- so a green suite shipped a body the client cannot read.
#: `OAuthErrorBody` takes `error` from the TOP LEVEL; nested, the client maps it
#: to UNKNOWN, gives up, and shows "Something Went Wrong -- check your Wi-Fi".
_SHAPE = "RFC 8628 error must be top-level {'error': ...}, not FastAPI's {'detail': ...}"


async def _grant(client, **extra):
    """Start a device grant and return the authorize_device payload."""
    data = {"client_id": "x"}
    data.update(extra)
    return (await client.post("/oauth/authorize_device", data=data)).json()


async def _approved(client, web, **extra):
    """A grant a human has approved — what pairing now requires."""
    a = await _grant(client, **extra)
    r = await client.post("/api/v1/device_authorizations/approve",
                          json={"user_code": a["user_code"]}, headers=web)
    assert r.status_code == 200, r.text
    return a


async def _tokens(client, web):
    """Approved grant, exchanged for tokens."""
    a = await _approved(client, web)
    r = await client.post("/oauth/token", data={"device_code": a["device_code"]})
    assert r.status_code == 200, r.text
    return r.json()


async def test_authorize_device_returns_every_required_field(client):
    """All four are non-optional on `ok.b`; a missing one fails the whole parse."""
    r = await client.post("/oauth/authorize_device", data={
        "client_id": "skylight", "scope": "frame",
        "skylight_api_client_device_platform": "skylight_device",
        "skylight_api_client_device_fingerprint": "",
        "skylight_api_client_device_os_version": "13",
        "skylight_api_client_device_app_version": "26.20.0",
        "skylight_api_client_device_hardware": "rpi5"})
    assert r.status_code == 200, r.text
    d = r.json()
    for k in ("device_code", "user_code", "verification_uri_complete", "interval"):
        assert k in d and d[k] is not None, f"{k} is required and non-null"
    assert isinstance(d["interval"], int), "DurationSeconds -> integer seconds"


async def test_token_poll_is_pending_until_a_human_approves(client):
    """
    The security property #177 exists for: a device that merely asks gets
    nothing. It polls, and keeps polling, until someone approves it.
    """
    a = await _grant(client)
    r = await client.post("/oauth/token", data={
        "device_code": a["device_code"], "grant_type":
        "urn:ietf:params:oauth:grant-type:device_code", "client_id": "x"})
    assert r.status_code == 400
    assert r.json() == {"error": "authorization_pending"}, _SHAPE


async def test_nothing_is_approved_on_creation(client):
    """
    Regression guard for the original defect: `approved_at` was stamped inside
    authorize_device, so the row was born approved and the first poll succeeded.
    """
    from skylight_local import db as dbmod
    from skylight_local.models import DeviceAuthorization
    from sqlalchemy import select

    await _grant(client)
    async with dbmod.sessionmaker()() as s:
        rows = (await s.execute(select(DeviceAuthorization))).scalars().all()
    assert rows, "the grant should exist"
    assert all(r.approved_at is None for r in rows), \
        "a freshly created grant must not be approved"


async def test_token_poll_succeeds_once_approved(client, web):
    """After approval the client's next poll returns a full token document."""
    a = await _approved(client, web)
    r = await client.post("/oauth/token", data={
        "device_code": a["device_code"], "grant_type":
        "urn:ietf:params:oauth:grant-type:device_code", "client_id": "x"})
    assert r.status_code == 200, r.text
    t = r.json()
    for k in ("access_token", "token_type", "expires_in", "refresh_token",
              "scope", "created_at"):
        assert k in t and t[k] is not None, f"{k} is required and non-null"
    assert isinstance(t["expires_in"], int)
    assert isinstance(t["created_at"], int), "InstantSeconds -> epoch int, NOT iso"
    assert t["created_at"] > 1_600_000_000, "looks like epoch seconds"


async def test_token_is_stable_across_polls(client, web):
    """The client may poll more than once; it must not get a new token each time."""
    a = await _approved(client, web)
    t1 = (await client.post("/oauth/token", data={"device_code": a["device_code"]})).json()
    t2 = (await client.post("/oauth/token", data={"device_code": a["device_code"]})).json()
    assert t1["access_token"] == t2["access_token"]


async def test_unknown_device_code_is_invalid_grant(client):
    r = await client.post("/oauth/token", data={"device_code": "nope"})
    assert r.status_code == 400
    assert r.json() == {"error": "invalid_grant"}, _SHAPE


async def test_device_activate_creates_a_frame(client, web):
    """
    `hq/device/activate` is @Unauthenticated on the client -- it carries the
    bearer token from the grant, not Basic credentials.
    """
    t = await _tokens(client, web)

    r = await client.post("/hq/device/activate",
                          headers={"Authorization": f"Bearer {t['access_token']}"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert "data" in d and "meta" in d, "both required on ok.a"
    assert d["data"]["attributes"]["name"], "name is required"
    assert d["data"]["attributes"]["notification_email"], "required"
    assert d["meta"]["watchdog_token"], "watchdog_token is required and non-null"


async def test_device_activate_returns_the_frames_token(client, web):
    """
    The frame app (26.20.0, ok/a$e$a.smali) stores `meta.watchdog_token` as its
    HTTP Basic *password* and ignores `data.attributes.token`. So both must be
    the frame's real token, or every Basic-authenticated endpoint
    (calendar_events, categories, albums, messages) 401s while the Bearer ones
    keep working -- which reads as "some data loads and some doesn't", not as an
    auth failure. (#177 handled `data.attributes.token`; the device grant also
    has to put the token in `meta.watchdog_token`.)
    """
    import base64
    from skylight_local import db as dbmod
    from skylight_local.models import Frame
    from sqlalchemy import select

    t = await _tokens(client, web)
    r = await client.post("/hq/device/activate",
                          headers={"Authorization": f"Bearer {t['access_token']}"})
    assert r.status_code == 200, r.text
    body = r.json()
    attrs = body["data"]["attributes"]

    assert attrs.get("token"), "the frame must be told its own token"
    async with dbmod.sessionmaker()() as s:
        frame = (await s.execute(select(Frame))).scalars().first()
    assert attrs["token"] == frame.token, \
        "the token handed to the device must be the one we stored"
    assert body["meta"]["watchdog_token"] == frame.token, \
        "the app uses meta.watchdog_token as its Basic password; it must be real"

    # Prove it end-to-end: a client that authenticates exactly as the app does
    # -- Basic, with watchdog_token as the password -- must reach a Basic endpoint.
    wd = body["meta"]["watchdog_token"]
    hdr = {"Authorization": "Basic " + base64.b64encode(f"x:{wd}".encode()).decode()}
    probe = await client.get("/hq/calendar_events", headers=hdr,
                             params={"after": "2026-01-01T00:00:00Z",
                                     "before": "2026-02-01T00:00:00Z"})
    assert probe.status_code == 200, \
        f"watchdog_token must work as the Basic password, got {probe.status_code}"

    # And the token actually authenticates, which is the whole point.
    import base64
    hdr = {"Authorization": "Basic " + base64.b64encode(
        f"x:{attrs['token']}".encode()).decode()}
    ok = await client.get(f"/hq/frames/{attrs['name']}/albums", headers=hdr)
    assert ok.status_code == 200, ok.text


async def test_device_activate_is_idempotent(client, web):
    """Re-activating the same grant must not mint a second frame."""
    t = await _tokens(client, web)
    h = {"Authorization": f"Bearer {t['access_token']}"}
    n1 = (await client.post("/hq/device/activate", headers=h)).json()["data"]["id"]
    n2 = (await client.post("/hq/device/activate", headers=h)).json()["data"]["id"]
    assert n1 == n2


async def test_device_activate_rejects_a_bad_token(client):
    r = await client.post("/hq/device/activate",
                          headers={"Authorization": "Bearer nonsense"})
    assert r.status_code == 401


async def test_onboarding_reports_complete(client):
    r = await client.get("/hq/onboarding")
    assert r.status_code == 200
    assert r.json()["onboarding_complete"] is True


async def test_activation_seeds_the_frame_timezone(client, web):
    """
    A frame minted by the device grant must carry a timezone.

    Leaving it NULL is not neutral: the device falls back to a built-in default
    (`America/Los_Angeles` in practice) and every clock on the frame is then
    wrong by that offset — it does *not* fall back to the Android system
    timezone. Seen on the Pi 2026-08-07, which showed 7:28 PM at 22:28 EDT
    while `persist.sys.timezone` was correctly `America/New_York`.

    `frames.bind` has always seeded this; the device-auth path did not.
    """
    t = await _tokens(client, web)
    r = await client.post("/hq/device/activate",
                          headers={"Authorization": f"Bearer {t['access_token']}"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["timezone"]


# ---- approval, the other half of pairing (#177) -----------------------------

async def test_approve_lets_the_next_poll_through(client, web):
    """The end-to-end shape: pending, a human approves, the poll succeeds."""
    a = await _grant(client)
    pending = await client.post("/oauth/token", data={"device_code": a["device_code"]})
    assert pending.status_code == 400
    assert pending.json() == {"error": "authorization_pending"}, _SHAPE

    ok = await client.post("/api/v1/device_authorizations/approve",
                           json={"user_code": a["user_code"]}, headers=web)
    assert ok.status_code == 200, ok.text
    assert ok.json()["already_approved"] is False

    after = await client.post("/oauth/token", data={"device_code": a["device_code"]})
    assert after.status_code == 200, after.text
    assert after.json()["access_token"]


async def test_approve_echoes_the_hardware_so_you_can_see_what_you_approved(client, web):
    a = await _approved(client, web,
                        **{"skylight_api_client_device_hardware": "lineage_rpi4"})
    r = await client.post("/api/v1/device_authorizations/approve",
                          json={"user_code": a["user_code"]}, headers=web)
    assert r.json()["hardware"] == "lineage_rpi4"


async def test_approve_is_idempotent(client, web):
    """Pressing it twice is not an error -- the operator cannot tell."""
    a = await _approved(client, web)
    again = await client.post("/api/v1/device_authorizations/approve",
                              json={"user_code": a["user_code"]}, headers=web)
    assert again.status_code == 200, again.text
    assert again.json()["already_approved"] is True


async def test_approve_accepts_the_code_as_typed(client, web):
    """People type it off a screen: lowercase, no dash, stray spaces."""
    a = await _grant(client)
    sloppy = a["user_code"].replace("-", "").lower()
    r = await client.post("/api/v1/device_authorizations/approve",
                          json={"user_code": f"  {sloppy} "}, headers=web)
    assert r.status_code == 200, r.text


async def test_approve_rejects_an_unknown_code(client, web):
    r = await client.post("/api/v1/device_authorizations/approve",
                          json={"user_code": "ZZZZ-ZZZZ"}, headers=web)
    assert r.status_code == 404


async def test_approve_requires_authentication(client):
    """Anonymous approval would put the hole straight back."""
    a = await _grant(client)
    r = await client.post("/api/v1/device_authorizations/approve",
                          json={"user_code": a["user_code"]})
    assert r.status_code in (401, 403), r.text


async def test_a_stale_grant_cannot_be_redeemed(client, web):
    """
    An unapproved user_code that never ages out is a standing invitation: it
    sits in the table indefinitely, waiting for someone to approve it by
    mistake. Aged against created_at rather than a new column, so no migration.
    """
    from skylight_local import db as dbmod
    from skylight_local.models import DeviceAuthorization
    from skylight_local.routers.oauth_device import GRANT_TTL_SECONDS
    from sqlalchemy import select

    a = await _grant(client)
    async with dbmod.sessionmaker()() as s:
        row = (await s.execute(select(DeviceAuthorization))).scalars().first()
        row.created_at = (dt.datetime.now(dt.timezone.utc)
                          - dt.timedelta(seconds=GRANT_TTL_SECONDS + 60))
        await s.commit()

    poll = await client.post("/oauth/token", data={"device_code": a["device_code"]})
    assert poll.status_code == 400
    assert poll.json() == {"error": "expired_token"}, _SHAPE

    nope = await client.post("/api/v1/device_authorizations/approve",
                             json={"user_code": a["user_code"]}, headers=web)
    assert nope.status_code == 410, nope.text
