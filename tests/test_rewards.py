"""
Rewards and the star economy.

The load-bearing property throughout: balances are *derived*. Every assertion
about a balance goes through `GET /hq/reward_points`, which sums the ledger, so
a regression that starts caching a total shows up here.
"""
import pytest
import pytest_asyncio

from skylight_local.config import settings


@pytest_asyncio.fixture
async def editable():
    """Rewards are read-only on the device by default; some tests need writes."""
    settings.device_can_edit_rewards = True
    yield
    settings.device_can_edit_rewards = False


@pytest_asyncio.fixture
async def adjustable():
    """Hand-correcting balances is off by default, and gated separately."""
    settings.device_can_adjust_points = True
    yield
    settings.device_can_adjust_points = False


@pytest_asyncio.fixture(autouse=True)
async def _default_readonly():
    settings.device_can_edit_rewards = False
    settings.device_can_adjust_points = False
    yield
    settings.device_can_edit_rewards = False
    settings.device_can_adjust_points = False


async def _category(client, hdr, label="Alex"):
    r = await client.post("/hq/categories", headers=hdr, json={"label": label})
    return int(r.json()["data"]["id"])


async def _reward(client, hdr, **kw):
    body = {"name": "Movie night", "point_value": 10}
    body.update(kw)
    r = await client.post("/hq/rewards", headers=hdr, json=body)
    assert r.status_code == 200, r.text
    return int(r.json()["data"]["id"])


async def _balance(client, hdr, cid):
    rows = (await client.get("/hq/reward_points", headers=hdr)).json()
    return next(row["current_point_balance"] for row in rows if row["category_id"] == cid)


async def _award(client, hdr, cid, delta, reason="Chore done"):
    r = await client.post("/hq/reward_points/adjust", headers=hdr,
                          json={"category_id": cid, "delta": delta, "reason": reason})
    assert r.status_code == 200, r.text
    return r


# --------------------------------------------------------------------------
# reward definitions
# --------------------------------------------------------------------------

async def test_crud_roundtrip(client, bound, editable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)

    r = await client.post("/hq/rewards", headers=hdr, json={
        "name": "A gold star", "description": "You get a gold star for being awesome",
        "point_value": 5, "respawn_on_redemption": True, "category_id": cid,
    })
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    rid = data["id"]
    assert data["type"] == "reward"
    assert data["attributes"] == {
        "name": "A gold star",
        "emoji_icon": None,
        "description": "You get a gold star for being awesome",
        "point_value": 5,
        "respawn_on_redemption": True,
        "redeemed_at": None,
        "origin": "user",
    }
    assert data["relationships"]["category"]["data"] == {"id": str(cid), "type": "category"}
    assert data["meta"] == {"just_redeemed": False, "redeemed_by_device_id": None}

    r = await client.get("/hq/rewards", headers=hdr)
    assert [x["attributes"]["name"] for x in r.json()["data"]] == ["A gold star"]

    r = await client.patch(f"/hq/rewards/{rid}", headers=hdr,
                           json={"name": "A silver star", "point_value": 8})
    assert r.json()["data"]["attributes"]["name"] == "A silver star"
    assert r.json()["data"]["attributes"]["point_value"] == 8

    assert (await client.delete(f"/hq/rewards/{rid}", headers=hdr)).status_code == 200
    assert (await client.get("/hq/rewards", headers=hdr)).json()["data"] == []


async def test_name_required(client, bound, editable):
    _n, _t, hdr = bound
    r = await client.post("/hq/rewards", headers=hdr, json={"name": "  "})
    assert r.status_code == 422


async def test_household_wide_reward_has_null_category(client, bound, editable):
    _n, _t, hdr = bound
    rid = await _reward(client, hdr)
    data = (await client.get("/hq/rewards", headers=hdr)).json()["data"][0]
    assert data["id"] == str(rid)
    assert data["relationships"]["category"]["data"] is None


# --------------------------------------------------------------------------
# the device is read-only for reward definitions and for balances
# --------------------------------------------------------------------------

async def test_writes_blocked_when_flag_off(client, bound, editable):
    """Creation/edit/delete are the phone app's job; the device may only read."""
    _n, _t, hdr = bound
    rid = await _reward(client, hdr)                 # created while allowed
    settings.device_can_edit_rewards = False

    assert (await client.post("/hq/rewards", headers=hdr,
                              json={"name": "Nope"})).status_code == 403
    assert (await client.patch(f"/hq/rewards/{rid}", headers=hdr,
                               json={"name": "Nope"})).status_code == 403
    assert (await client.delete(f"/hq/rewards/{rid}", headers=hdr)).status_code == 403

    # Reading still works.
    r = await client.get("/hq/rewards", headers=hdr)
    assert r.status_code == 200
    assert [x["attributes"]["name"] for x in r.json()["data"]] == ["Movie night"]


async def test_adjust_blocked_when_flag_off(client, bound):
    """
    Minting stars by hand is gated separately, and harder.

    The panel is a shared wall device with no per-user identity: whoever walks
    past it is "the device". An open `adjust` is the same hole the app-only
    rule exists to close, only more direct — you can grant yourself the stars
    instead of inventing the reward, or quietly take a sibling's away.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)

    r = await client.post("/hq/reward_points/adjust", headers=hdr,
                          json={"category_id": cid, "delta": 50})
    assert r.status_code == 403
    assert await _balance(client, hdr, cid) == 0     # nothing minted

    # Reading balances is still fine — it's only the write that's held back.
    assert (await client.get("/hq/reward_points", headers=hdr)).status_code == 200


async def test_adjust_allowed_when_flag_on(client, bound, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)

    r = await client.post("/hq/reward_points/adjust", headers=hdr,
                          json={"category_id": cid, "delta": 50, "reason": "Birthday"})
    assert r.status_code == 200, r.text
    assert await _balance(client, hdr, cid) == 50


async def test_the_two_flags_are_independent(client, bound, adjustable):
    """A redeem-only panel that may still correct balances is a real setup."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    assert (await client.post("/hq/rewards", headers=hdr,
                              json={"name": "Nope"})).status_code == 403
    assert (await client.post("/hq/reward_points/adjust", headers=hdr,
                              json={"category_id": cid, "delta": 5})).status_code == 200


async def test_redeem_allowed_while_editing_is_not(client, bound, editable, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, point_value=5, category_id=cid)
    settings.device_can_edit_rewards = False

    await _award(client, hdr, cid, 5)
    assert (await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr,
                              json={})).status_code == 200


# --------------------------------------------------------------------------
# redemption
# --------------------------------------------------------------------------

async def test_redeem_deducts_from_the_ledger(client, bound, editable, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, point_value=10, category_id=cid)
    await _award(client, hdr, cid, 25)

    r = await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr, json={})
    assert r.status_code == 200, r.text
    assert r.json()["meta"]["current_point_balance"] == 15
    assert r.json()["data"]["meta"]["just_redeemed"] is True
    assert await _balance(client, hdr, cid) == 15

    # The deduction is a signed row, not an overwrite: lifetime earned is intact.
    rows = (await client.get("/hq/reward_points", headers=hdr)).json()
    assert rows[0]["lifetime_points_earned"] == 25

    from sqlalchemy import select
    from skylight_local import db as dbmod
    from skylight_local.models import RewardPoint
    async with dbmod.sessionmaker()() as s:
        deltas = [p.delta for p in (await s.execute(
            select(RewardPoint).order_by(RewardPoint.id))).scalars().all()]
    assert deltas == [25, -10]


async def test_redeem_insufficient_balance_is_422(client, bound, editable, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, point_value=10, category_id=cid)
    await _award(client, hdr, cid, 9)

    r = await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr, json={})
    assert r.status_code == 422
    assert "9" in r.json()["detail"]["errors"][0]
    assert await _balance(client, hdr, cid) == 9      # untouched


async def test_respawning_reward_stays_available(client, bound, editable, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, point_value=10, category_id=cid,
                        respawn_on_redemption=True)
    await _award(client, hdr, cid, 30)

    for expected in (20, 10, 0):
        r = await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr, json={})
        assert r.status_code == 200
        # The *response* reports the moment it was redeemed -- the device
        # celebrates on that -- while the row keeps a null stamp so the reward
        # stays on the board. Asserted separately below.
        assert r.json()["data"]["attributes"]["redeemed_at"] is not None
        assert await _balance(client, hdr, cid) == expected

    listed = (await client.get("/hq/rewards", headers=hdr)).json()["data"]
    assert [x["attributes"]["redeemed_at"] for x in listed] == [None]

    # Fourth attempt has nothing left to spend.
    assert (await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr,
                              json={})).status_code == 422


async def test_non_respawning_reward_is_consumed(client, bound, editable, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, point_value=10, category_id=cid,
                        respawn_on_redemption=False)
    await _award(client, hdr, cid, 30)

    r = await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr, json={})
    assert r.json()["data"]["attributes"]["redeemed_at"] is not None

    r = await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr, json={})
    assert r.status_code == 422
    assert "already" in r.json()["detail"]["errors"][0].lower()
    assert await _balance(client, hdr, cid) == 20      # charged exactly once


async def test_redeem_needs_a_profile_when_reward_is_household_wide(client, bound, editable, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, point_value=5)    # no category on the reward
    await _award(client, hdr, cid, 5)

    assert (await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr,
                              json={})).status_code == 422

    r = await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr,
                          json={"category_id": cid})
    assert r.status_code == 200
    assert await _balance(client, hdr, cid) == 0


async def test_unredeem_restores_the_balance(client, bound, editable, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, point_value=10, category_id=cid,
                        respawn_on_redemption=False)
    await _award(client, hdr, cid, 10)

    await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr, json={})
    assert await _balance(client, hdr, cid) == 0

    r = await client.post(f"/hq/rewards/{rid}/unredeem", headers=hdr, json={})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["attributes"]["redeemed_at"] is None
    assert await _balance(client, hdr, cid) == 10

    # Refunding is itself a ledger row, not a deletion.
    from sqlalchemy import select
    from skylight_local import db as dbmod
    from skylight_local.models import RewardPoint
    async with dbmod.sessionmaker()() as s:
        deltas = [p.delta for p in (await s.execute(
            select(RewardPoint).order_by(RewardPoint.id))).scalars().all()]
    assert deltas == [10, -10, 10]

    # Nothing left to undo.
    assert (await client.post(f"/hq/rewards/{rid}/unredeem", headers=hdr,
                              json={})).status_code == 422


async def test_unredeem_mirrors_the_original_charge_after_a_price_change(client, bound, editable, adjustable):
    """Refund the amount actually paid, not today's `point_value`."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, point_value=10, category_id=cid,
                        respawn_on_redemption=False)
    await _award(client, hdr, cid, 10)
    await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr, json={})

    await client.patch(f"/hq/rewards/{rid}", headers=hdr, json={"point_value": 99})
    await client.post(f"/hq/rewards/{rid}/unredeem", headers=hdr, json={})
    assert await _balance(client, hdr, cid) == 10


# --------------------------------------------------------------------------
# balances
# --------------------------------------------------------------------------

async def test_reward_points_is_a_bare_array_with_every_profile(client, bound):
    """The capture is not wrapped in a JSON:API document."""
    _n, _t, hdr = bound
    a = await _category(client, hdr, "Alex")
    b = await _category(client, hdr, "Bo")

    rows = (await client.get("/hq/reward_points", headers=hdr)).json()
    assert rows == [
        {"category_id": a, "lifetime_points_earned": 0, "current_point_balance": 0},
        {"category_id": b, "lifetime_points_earned": 0, "current_point_balance": 0},
    ]


async def test_manual_adjustment_both_directions(client, bound, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)

    r = await _award(client, hdr, cid, 12, reason="Bonus for helping")
    assert r.json()["data"] == {"category_id": cid, "lifetime_points_earned": 12,
                                "current_point_balance": 12}

    r = await _award(client, hdr, cid, -4, reason="Correcting a miscount")
    assert r.json()["data"]["current_point_balance"] == 8
    assert r.json()["data"]["lifetime_points_earned"] == 12   # a debit isn't earnings

    assert (await client.post("/hq/reward_points/adjust", headers=hdr,
                              json={"category_id": cid, "delta": 0})).status_code == 422
    assert (await client.post("/hq/reward_points/adjust", headers=hdr,
                              json={"category_id": cid, "delta": -100})).status_code == 422
    assert (await client.post("/hq/reward_points/adjust", headers=hdr,
                              json={"delta": 5})).status_code == 422
    assert await _balance(client, hdr, cid) == 8


async def test_balance_after_mixed_awards_redemptions_and_adjustments(client, bound, editable, adjustable):
    """
    The whole point of the ledger: the balance is whatever the history says.

    +30 chores, -10 reward, +5 bonus, -3 correction, -10 reward again = 12.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    other = await _category(client, hdr, "Bo")
    rid = await _reward(client, hdr, point_value=10, category_id=cid,
                        respawn_on_redemption=True)

    await _award(client, hdr, cid, 20, reason="Chores")
    await _award(client, hdr, cid, 10, reason="Chores")
    await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr, json={})
    await _award(client, hdr, cid, 5, reason="Bonus")
    await _award(client, hdr, cid, -3, reason="Correction")
    await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr, json={})
    await _award(client, hdr, other, 7)     # a sibling's stars stay their own

    rows = (await client.get("/hq/reward_points", headers=hdr)).json()
    assert rows == [
        {"category_id": cid, "lifetime_points_earned": 35, "current_point_balance": 12},
        {"category_id": other, "lifetime_points_earned": 7, "current_point_balance": 7},
    ]


async def test_deleting_a_reward_leaves_the_balance_alone(client, bound, editable, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, point_value=10, category_id=cid)
    await _award(client, hdr, cid, 30)
    await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr, json={})

    assert (await client.delete(f"/hq/rewards/{rid}", headers=hdr)).status_code == 200
    assert await _balance(client, hdr, cid) == 20


# --------------------------------------------------------------------------
# filtering
# --------------------------------------------------------------------------

async def test_redeemed_at_min_filter(client, bound, editable, adjustable):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    old = await _reward(client, hdr, name="Old", point_value=1, category_id=cid,
                        respawn_on_redemption=False)
    recent = await _reward(client, hdr, name="Recent", point_value=1, category_id=cid,
                           respawn_on_redemption=False)
    available = await _reward(client, hdr, name="Available", point_value=1,
                              category_id=cid)
    await _award(client, hdr, cid, 10)
    await client.post(f"/hq/rewards/{old}/redeem", headers=hdr, json={})
    await client.post(f"/hq/rewards/{recent}/redeem", headers=hdr, json={})

    # Backdate the first redemption.
    import datetime as dt
    from skylight_local import db as dbmod
    from skylight_local.models import Reward
    async with dbmod.sessionmaker()() as s:
        row = await s.get(Reward, old)
        row.redeemed_at = dt.datetime(2020, 1, 1, tzinfo=dt.timezone.utc)
        await s.commit()

    r = await client.get("/hq/rewards", headers=hdr, params={"redeemed_at_min": "2021-01-01"})
    names = [x["attributes"]["name"] for x in r.json()["data"]]
    assert names == ["Recent", "Available"]          # unredeemed always survives
    assert str(available) in [x["id"] for x in r.json()["data"]]

    r = await client.get("/hq/rewards", headers=hdr)
    assert len(r.json()["data"]) == 3

    assert (await client.get("/hq/rewards", headers=hdr,
                             params={"redeemed_at_min": "nonsense"})).status_code == 422


# --------------------------------------------------------------------------
# conditional GET
# --------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/hq/rewards", "/hq/reward_points"])
async def test_conditional_get_returns_304(client, bound, editable, adjustable, path):
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, point_value=5, category_id=cid)

    first = await client.get(path, headers=hdr)
    assert first.status_code == 200
    etag = first.headers["etag"]

    again = await client.get(path, headers={**hdr, "If-None-Match": etag})
    assert again.status_code == 304
    assert again.headers["etag"] == etag
    assert again.content == b""

    # A stale ETag must not 304 once the underlying data moves.
    if path == "/hq/rewards":
        await client.patch(f"/hq/rewards/{rid}", headers=hdr, json={"name": "Changed"})
    else:
        await _award(client, hdr, cid, 5)
    changed = await client.get(path, headers={**hdr, "If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != etag


# --------------------------------------------------------------------------
# auth + isolation
# --------------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("get", "/hq/rewards"),
    ("post", "/hq/rewards"),
    ("get", "/hq/reward_points"),
    ("post", "/hq/reward_points/adjust"),
    ("post", "/hq/rewards/1/redeem"),
    ("post", "/hq/rewards/1/unredeem"),
])
async def test_auth_required(client, method, path):
    call = getattr(client, method)
    r = await (call(path) if method == "get" else call(path, json={}))
    assert r.status_code == 401


async def test_other_households_rows_are_404(client, bound, editable, adjustable):
    """Ownership is checked, not assumed — and a miss is 404, never 403."""
    from skylight_local import db as dbmod
    from skylight_local.models import Category, Household, Reward, RewardPoint

    _n, _t, hdr = bound
    async with dbmod.sessionmaker()() as s:
        other = Household(name="Not ours")
        s.add(other)
        await s.commit()
        await s.refresh(other)
        cat = Category(household_id=other.id, label="Theirs")
        rw = Reward(household_id=other.id, name="Theirs", point_value=1)
        s.add_all([cat, rw])
        await s.commit()
        await s.refresh(cat)
        await s.refresh(rw)
        theirs_cat, theirs_reward = cat.id, rw.id
        # A ledger row we must never see, sum, or spend.
        s.add(RewardPoint(household_id=other.id, category_id=theirs_cat, delta=500))
        await s.commit()

    for method, path in (("patch", f"/hq/rewards/{theirs_reward}"),
                         ("post", f"/hq/rewards/{theirs_reward}/redeem"),
                         ("post", f"/hq/rewards/{theirs_reward}/unredeem")):
        r = await getattr(client, method)(path, headers=hdr, json={})
        assert r.status_code == 404, (path, r.status_code)
    assert (await client.delete(f"/hq/rewards/{theirs_reward}",
                                headers=hdr)).status_code == 404
    assert (await client.post("/hq/reward_points/adjust", headers=hdr,
                              json={"category_id": theirs_cat, "delta": 1})
            ).status_code == 404

    # Their reward and their stars are invisible to us.
    assert (await client.get("/hq/rewards", headers=hdr)).json()["data"] == []
    assert (await client.get("/hq/reward_points", headers=hdr)).json() == []


# ---------------------------------------------------------------------------
# un-redeeming (#71 — the UI needed it and the API could not say it)
# ---------------------------------------------------------------------------

async def test_unredeem_puts_the_reward_and_the_stars_back(client, web):
    profile_id = (await client.post("/api/v1/profiles", headers=web,
                                    json={"label": "Alex"})).json()["id"]
    await client.post("/api/v1/reward_points/adjust", headers=web,
                      json={"category_id": profile_id, "delta": 10,
                            "reason": "seed"})
    reward = (await client.post("/api/v1/rewards", headers=web, json={
        "name": "Ice cream", "point_value": 4,
        "category_id": profile_id})).json()

    redeemed = await client.post(f"/api/v1/rewards/{reward['id']}/redeem",
                                 headers=web, json={"category_id": profile_id})
    assert redeemed.status_code == 200, redeemed.text
    assert redeemed.json()["balance"] == 6

    back = await client.post(f"/api/v1/rewards/{reward['id']}/unredeem",
                             headers=web, json={"category_id": profile_id})
    assert back.status_code == 200, back.text
    assert back.json()["balance"] == 10
    assert back.json()["reward"]["redeemed_at"] is None


async def test_unredeem_appends_rather_than_erasing(client, web):
    """
    The refund is a ledger row, not a deletion.

    A balance is the sum of what happened; removing the redemption would make
    the history claim it never did.
    """
    profile_id = (await client.post("/api/v1/profiles", headers=web,
                                    json={"label": "Alex"})).json()["id"]
    await client.post("/api/v1/reward_points/adjust", headers=web,
                      json={"category_id": profile_id, "delta": 5})
    reward = (await client.post("/api/v1/rewards", headers=web, json={
        "name": "Sweets", "point_value": 2,
        "category_id": profile_id})).json()

    await client.post(f"/api/v1/rewards/{reward['id']}/redeem", headers=web,
                      json={"category_id": profile_id})
    await client.post(f"/api/v1/rewards/{reward['id']}/unredeem", headers=web,
                      json={"category_id": profile_id})

    history = (await client.get(f"/api/v1/reward_points/{profile_id}/history",
                                headers=web)).json()
    reasons = [row["reason"] for row in history["entries"]]
    assert any("Redeemed: Sweets" == r for r in reasons)
    assert any("Un-redeemed: Sweets" == r for r in reasons)
    assert history["balance"] == 5


async def test_unredeeming_something_that_was_never_redeemed_is_409(client, web):
    profile_id = (await client.post("/api/v1/profiles", headers=web,
                                    json={"label": "Alex"})).json()["id"]
    reward = (await client.post("/api/v1/rewards", headers=web, json={
        "name": "Cinema", "point_value": 1,
        "category_id": profile_id})).json()

    r = await client.post(f"/api/v1/rewards/{reward['id']}/unredeem", headers=web,
                          json={"category_id": profile_id})
    assert r.status_code == 409


async def test_a_redeemed_reward_can_be_redeemed_again_after_undo(client, web):
    profile_id = (await client.post("/api/v1/profiles", headers=web,
                                    json={"label": "Alex"})).json()["id"]
    await client.post("/api/v1/reward_points/adjust", headers=web,
                      json={"category_id": profile_id, "delta": 20})
    reward = (await client.post("/api/v1/rewards", headers=web, json={
        "name": "Park trip", "point_value": 3,
        "category_id": profile_id})).json()

    for _ in range(2):
        assert (await client.post(f"/api/v1/rewards/{reward['id']}/redeem",
                                  headers=web,
                                  json={"category_id": profile_id})
                ).status_code == 200
        assert (await client.post(f"/api/v1/rewards/{reward['id']}/unredeem",
                                  headers=web,
                                  json={"category_id": profile_id})
                ).status_code == 200

    balances = (await client.get("/api/v1/reward_points", headers=web)).json()
    assert next(b["current_point_balance"] for b in balances
                if b["category_id"] == profile_id) == 20


async def test_unredeem_cannot_mint_stars_on_a_respawning_reward(client, web):
    """
    The case that made `redeemed_at` the wrong guard.

    `respawn_on_redemption` defaults to true and such a reward never sets that
    column, so a guard reading it would let this loop print stars for ever.
    """
    profile_id = (await client.post("/api/v1/profiles", headers=web,
                                    json={"label": "Alex"})).json()["id"]
    reward = (await client.post("/api/v1/rewards", headers=web, json={
        "name": "Screen time", "point_value": 5, "category_id": profile_id,
        "respawn_on_redemption": True})).json()
    assert reward["redeemed_at"] is None

    for _ in range(3):
        r = await client.post(f"/api/v1/rewards/{reward['id']}/unredeem",
                              headers=web, json={"category_id": profile_id})
        assert r.status_code == 409

    balances = (await client.get("/api/v1/reward_points", headers=web)).json()
    assert next(b["current_point_balance"] for b in balances
                if b["category_id"] == profile_id) == 0


async def test_a_respawning_reward_still_reports_when_it_was_redeemed(
        client, bound, editable, adjustable):
    """
    The device derives `isRedeemed()` from `redeemed_at` on the redeem
    response and only celebrates when it is set. A respawning reward keeps a
    null `redeemed_at` on the row — it is still on the board — so reporting the
    row's value redeemed every repeatable reward in silence.
    """
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, name="iPad Time", point_value=5,
                        category_id=cid, respawn_on_redemption=True)
    await _award(client, hdr, cid, 5)

    body = (await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr,
                              json={})).json()
    assert body["data"]["attributes"]["redeemed_at"] is not None
    assert body["data"]["meta"]["just_redeemed"] is True

    # Still on the board: the stamp is reported, not persisted.
    listed = (await client.get("/hq/rewards", headers=hdr)).json()["data"]
    assert [r["attributes"]["redeemed_at"] for r in listed] == [None]


async def test_a_one_shot_reward_persists_the_stamp(client, bound, editable,
                                                    adjustable):
    """The other half: no respawn means it leaves the board for good."""
    _n, _t, hdr = bound
    cid = await _category(client, hdr)
    rid = await _reward(client, hdr, name="Movie Night", point_value=5,
                        category_id=cid, respawn_on_redemption=False)
    await _award(client, hdr, cid, 5)

    body = (await client.post(f"/hq/rewards/{rid}/redeem", headers=hdr,
                              json={})).json()
    stamped = body["data"]["attributes"]["redeemed_at"]
    assert stamped is not None

    listed = (await client.get("/hq/rewards", headers=hdr)).json()["data"]
    assert listed[0]["attributes"]["redeemed_at"] == stamped
