"""GET /hq/frames/timezone — the device's geo-IP lookup during setup."""


async def test_requires_no_credentials(client):
    """
    Captured going out with NO Authorization header and returning 200. A
    freshly-reset device has no credentials yet, so requiring auth here makes
    the device report "no internet" and blocks activation entirely.
    """
    r = await client.get("/hq/frames/timezone")
    assert r.status_code == 200, r.text


async def test_payload_satisfies_the_client_model(client):
    """
    TimeZoneData declares 7 required, non-nullable fields; lat/lng are Float
    (`k0`), so they must be numbers -- null or absent fails the response.
    """
    a = (await client.get("/hq/frames/timezone")).json()["data"]["attributes"]
    for key in ("id", "lat", "lng", "country_code", "city",
                "state_prov", "country_name"):
        assert key in a, f"{key} is required by TimeZoneData"
        assert a[key] is not None, f"{key} is non-nullable on the client"
    assert isinstance(a["lat"], (int, float)) and not isinstance(a["lat"], bool)
    assert isinstance(a["lng"], (int, float)) and not isinstance(a["lng"], bool)
    assert isinstance(a["id"], str) and "/" in a["id"], "id is the IANA zone name"
