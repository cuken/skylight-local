"""feature_bundle is the entire Plus unlock — guard its exact shape."""
from skylight_local import entitlement
from skylight_local.config import settings


async def test_plus_bundle_is_cal_plus(client, bound):
    _n, _t, hdr = bound
    name = _n
    r = await client.get(f"/hq/frames/{name}/show", headers=hdr)
    assert r.status_code == 200
    fb = r.json()["data"]["attributes"]["feature_bundle"]
    assert fb["bundle_name"] == "cal_plus"
    assert fb["bundle_names"] == ["cal_plus"]
    assert r.json()["data"]["attributes"]["plus"] is True


async def test_dinner_plans_false_when_meal_planning_on():
    """Upstream never emits both true — meal_planning supersedes dinner_plans."""
    settings.plus_enabled = True
    fb = entitlement.feature_bundle()
    assert fb["meal_planning"]["enabled"] is True
    assert fb["dinner_plans"]["enabled"] is False


async def test_unsupported_hardware_subflag_present():
    settings.plus_enabled = True
    fb = entitlement.feature_bundle()
    for key in ("meal_planning", "rewards"):
        assert "unsupported_hardware" in fb[key], key


async def test_plus_bundle_has_every_captured_key():
    settings.plus_enabled = True
    fb = entitlement.feature_bundle()
    expected = {
        "chores", "dinner_plans", "lists", "countdowns", "albums",
        "character_customization", "character_accessories", "captions", "doodles",
        "greeting_cards", "magic_import", "meal_planning", "nudges", "photos",
        "remote_settings", "rewards", "screensaver", "sidekick", "app_slideshow",
        "timers", "videos", "recipes", "disney", "habit_tracking",
    }
    assert expected <= set(fb)


async def test_basic_bundle_shape():
    settings.plus_enabled = False
    try:
        fb = entitlement.feature_bundle()
        assert fb["bundle_name"] == "basic"
        assert fb["photos"]["enabled"] is False
        assert fb["dinner_plans"]["enabled"] is True   # true on free
        assert "sidekick" not in fb                     # basic omits keys entirely
    finally:
        settings.plus_enabled = True


async def test_bundle_entitlement_is_purchase_availability_not_grant(client, bound):
    """
    `available` means a bundle can be BOUGHT, so it is false when already Plus.
    Captures:
        free: plus=false, bundle_entitlement={"available": true}
        plus: plus=true,  bundle_entitlement={"available": false}
    Getting this backwards makes the client show a purchase upsell despite
    every feature flag saying cal_plus.
    """
    name, _t, hdr = bound
    a = (await client.get(f"/hq/frames/{name}/show", headers=hdr)).json()["data"]["attributes"]
    assert a["plus"] is True
    assert a["bundle_entitlement"] == {"available": False}


async def test_free_tier_advertises_availability(client, bound):
    from skylight_local.config import settings
    name, _t, hdr = bound
    settings.plus_enabled = False
    try:
        a = (await client.get(f"/hq/frames/{name}/show", headers=hdr)).json()["data"]["attributes"]
        assert a["plus"] is False
        assert a["bundle_entitlement"] == {"available": True}
    finally:
        settings.plus_enabled = True
