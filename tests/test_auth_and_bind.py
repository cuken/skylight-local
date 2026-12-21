import base64


async def test_bind_issues_token_and_full_frame_payload(client, activation_code):
    r = await client.post("/hq/frames/bind",
                          data={"code": activation_code, "role": "calendar_or_photo_frame"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["data"]["type"] == "authenticated_frame"
    a = body["data"]["attributes"]
    assert len(a["token"]) == 36
    assert a["apps"] == ["calendar"]
    # false because we ARE Plus — `available` = "a bundle is purchasable".
    # See test_entitlement.py for the captured free-vs-Plus evidence.
    assert a["bundle_entitlement"] == {"available": False}
    assert body["meta"]["country_code"] == "US"


async def test_activation_code_is_single_use(client, activation_code):
    first = await client.post("/hq/frames/bind", data={"code": activation_code})
    assert first.status_code == 200
    second = await client.post("/hq/frames/bind", data={"code": activation_code})
    assert second.status_code == 422
    assert "errors" in second.json()["detail"]


async def test_unknown_code_rejected(client, household):
    r = await client.post("/hq/frames/bind", data={"code": "000000"})
    assert r.status_code == 422


async def test_endpoints_require_auth(client):
    r = await client.get("/hq/categories")
    assert r.status_code == 401


async def test_bad_token_rejected(client, household):
    hdr = {"Authorization": "Basic " + base64.b64encode(b"x:nope").decode()}
    r = await client.get("/hq/categories", headers=hdr)
    assert r.status_code == 401


async def test_token_authenticates(client, bound):
    _name, _token, hdr = bound
    r = await client.get("/hq/categories", headers=hdr)
    assert r.status_code == 200
    assert r.json()["data"] == []


async def test_release_keeps_the_token_valid(client, bound):
    """
    Regression: the real client calls release with its *current* token while
    cleaning up a previous binding. Invalidating it here 401s everything
    afterwards and the device shows "needs to be reset". Verified against the
    real client 2026-08-07.
    """
    name, token, hdr = bound
    r = await client.post("/hq/frames/release", headers=hdr)
    assert r.status_code == 200
    again = await client.get("/hq/categories", headers=hdr)
    assert again.status_code == 200, "release must not invalidate the token"


# ---- Bearer alongside Basic --------------------------------------------------

async def test_bearer_from_a_device_grant_authenticates_the_same_frame(client, web):
    """
    A frame minted by the device-auth flow must also authenticate with the
    bearer token that flow issued.

    This exists before anything needs it. The client periodically offers its
    legacy credentials at `oauth_legacy_token_exchange`; if that is ever made to
    succeed the client is likely to switch every request from Basic to Bearer,
    and a Basic-only server would drop a working frame at that instant.
    """
    import base64

    a = (await client.post("/oauth/authorize_device", data={"client_id": "x"})).json()
    # Grants start unapproved (#177); a human approves from the web app.
    assert (await client.post("/api/v1/device_authorizations/approve",
                              json={"user_code": a["user_code"]},
                              headers=web)).status_code == 200
    t = (await client.post("/oauth/token", data={"device_code": a["device_code"]})).json()
    name = (await client.post(
        "/hq/device/activate",
        headers={"Authorization": f"Bearer {t['access_token']}"},
    )).json()["data"]["attributes"]["name"]

    # The bearer token now works on an ordinary authenticated endpoint.
    r = await client.get("/hq/categories",
                         headers={"Authorization": f"Bearer {t['access_token']}"})
    assert r.status_code == 200, r.text

    # …and Basic still works, unchanged.
    from skylight_local import db as dbmod
    from skylight_local.models import Frame
    from sqlalchemy import select
    async with dbmod.sessionmaker()() as s:
        frame = (await s.execute(select(Frame).where(Frame.name == name))).scalars().one()
        token = frame.token
    basic = base64.b64encode(f"x:{token}".encode()).decode()
    r = await client.get("/hq/categories", headers={"Authorization": f"Basic {basic}"})
    assert r.status_code == 200


async def test_an_unknown_bearer_token_is_401(client):
    r = await client.get("/hq/categories", headers={"Authorization": "Bearer nonsense"})
    assert r.status_code == 401


async def test_a_bearer_grant_with_no_frame_is_401(client, web):
    """
    A grant that never completed activation has no frame to authenticate as.

    Approved but not activated: the token exists, `frame_id` is still NULL, and
    `current_frame` must refuse it rather than fall through to some default.
    """
    a = (await client.post("/oauth/authorize_device", data={"client_id": "x"})).json()
    assert (await client.post("/api/v1/device_authorizations/approve",
                              json={"user_code": a["user_code"]},
                              headers=web)).status_code == 200
    t = (await client.post("/oauth/token", data={"device_code": a["device_code"]})).json()
    r = await client.get("/hq/categories",
                         headers={"Authorization": f"Bearer {t['access_token']}"})
    assert r.status_code == 401


# ---- renaming a device must not brick it ------------------------------------

async def test_a_renamed_frame_still_answers_on_its_old_name(client, bound, web):
    """
    The device caches its name at bind time and puts it in the path of every
    `/hq/frames/{name}/...` call. Nothing on the device re-reads it, so if a
    rename made those 403, renaming from the web UI would take the frame off
    the air permanently — which is exactly what happened live on 2026-08-10.
    """
    name, _token, hdr = bound

    frames = (await client.get("/api/v1/frames", headers=web)).json()
    frame_id = next(f["id"] for f in frames if f["name"] == name)

    r = await client.patch(f"/api/v1/frames/{frame_id}",
                           json={"name": "skylight-renamed"}, headers=web)
    assert r.status_code == 200, r.text

    # The device is still using the name it was bound with.
    for path in ("show", "household_config", "event_notification_settings"):
        r = await client.get(f"/hq/frames/{name}/{path}", headers=hdr)
        assert r.status_code == 200, f"{path}: {r.status_code} {r.text}"

    # And it is served its own record, under the new name — which is how it
    # would ever learn about the rename.
    r = await client.get(f"/hq/frames/{name}/show", headers=hdr)
    assert r.json()["data"]["attributes"]["name"] == "skylight-renamed"


async def test_a_write_addressed_to_another_name_still_hits_the_tokens_frame(
        client, bound, web):
    """
    The path name is advisory, so it must not be a way to reach a frame you do
    not hold the token for. Every handler acts on the token's frame; this pins
    that down rather than leaving it to inspection.
    """
    name, _token, hdr = bound

    r = await client.put("/hq/frames/some-other-frame/settings",
                         json={"brightness": 42}, headers=hdr)
    assert r.status_code == 200, r.text
    # It applied to the caller's own frame, not to anything named in the path.
    assert r.json()["data"]["attributes"]["name"] == name

    frames = (await client.get("/api/v1/frames", headers=web)).json()
    assert [f["brightness"] for f in frames if f["name"] == name] == [42]
    assert not any(f["name"] == "some-other-frame" for f in frames)


# ---- household_config: the premium add-on toggles (#192) --------------------
# The `disney_*` attribute names are the upstream wire/DB spelling, kept as-is.

async def test_the_frame_can_turn_the_premium_toggles_on(client, bound):
    """
    Only the GET existed, so both toggles fell through to the 501 catch-all and
    the frame showed a generic failure — the same shape as
    `/oauth/authorize_device` before #177.

    Form-encoded because that is what most frame writes are; the JSON case is
    below, since the capture shows the client using both across its
    sub-resources.
    """
    name, _token, hdr = bound

    before = await client.get(f"/hq/frames/{name}/household_config", headers=hdr)
    assert before.json()["data"]["attributes"] == {
        "disney_profile_pictures": False, "disney_screensaver": False}

    r = await client.patch(f"/hq/frames/{name}/household_config", headers=hdr,
                           data={"disney_profile_pictures": "true",
                                 "disney_screensaver": "true"})
    assert r.status_code == 200, r.text
    # Answers with the same document the GET does, so the frame can render the
    # new state without a second round trip.
    assert r.json()["data"]["type"] == "household_config"
    assert r.json()["data"]["attributes"] == {
        "disney_profile_pictures": True, "disney_screensaver": True}

    after = await client.get(f"/hq/frames/{name}/household_config", headers=hdr)
    assert after.json()["data"]["attributes"]["disney_profile_pictures"] is True


async def test_the_premium_toggles_can_be_turned_off_again(client, bound):
    """
    The case a careless implementation gets wrong: form bodies arrive as
    strings, and `bool("false")` is True — so switching a toggle *off* would
    switch it on, and the frame would show a control that refuses to move.
    """
    name, _token, hdr = bound
    await client.patch(f"/hq/frames/{name}/household_config", headers=hdr,
                       data={"disney_profile_pictures": "true",
                             "disney_screensaver": "true"})

    r = await client.patch(f"/hq/frames/{name}/household_config", headers=hdr,
                           data={"disney_profile_pictures": "false",
                                 "disney_screensaver": "false"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"] == {
        "disney_profile_pictures": False, "disney_screensaver": False}


async def test_a_json_body_works_too(client, bound):
    """`event_notification_settings` is captured sending JSON, so both encodings
    are live conventions on this client and neither can be assumed away."""
    name, _token, hdr = bound
    r = await client.patch(f"/hq/frames/{name}/household_config", headers=hdr,
                           json={"disney_screensaver": True})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["disney_screensaver"] is True


async def test_one_toggle_at_a_time_leaves_the_other_alone(client, bound):
    """A PATCH is a partial update; the frame need not echo the whole config."""
    name, _token, hdr = bound
    await client.patch(f"/hq/frames/{name}/household_config", headers=hdr,
                       data={"disney_profile_pictures": "true"})
    r = await client.patch(f"/hq/frames/{name}/household_config", headers=hdr,
                           data={"disney_screensaver": "true"})
    assert r.json()["data"]["attributes"] == {
        "disney_profile_pictures": True, "disney_screensaver": True}


async def test_nothing_else_on_the_household_is_writable_from_a_frame(
        client, bound, web):
    """
    An allow list, not "anything on the household". This is the device surface,
    and a toggle screen has no business renaming the household.
    """
    name, _token, hdr = bound
    r = await client.patch(f"/hq/frames/{name}/household_config", headers=hdr,
                           data={"disney_screensaver": "true",
                                 "name": "Somebody Else's House",
                                 "timezone": "Pacific/Auckland"})
    assert r.status_code == 200, r.text

    household = (await client.get("/api/v1/household", headers=web)).json()
    assert household["name"] != "Somebody Else's House"
    assert household["timezone"] != "Pacific/Auckland"


async def test_the_write_follows_the_token_not_the_name_in_the_path(
        client, bound, web):
    """Same rule as every other handler here — see `_guard`."""
    name, _token, hdr = bound
    r = await client.patch("/hq/frames/some-other-frame/household_config",
                           headers=hdr, data={"disney_screensaver": "true"})
    assert r.status_code == 200, r.text
    after = await client.get(f"/hq/frames/{name}/household_config", headers=hdr)
    assert after.json()["data"]["attributes"]["disney_screensaver"] is True


async def test_the_write_requires_a_frame_token(client, bound):
    name, _token, _hdr = bound
    r = await client.patch(f"/hq/frames/{name}/household_config",
                           data={"disney_screensaver": "true"})
    assert r.status_code == 401
