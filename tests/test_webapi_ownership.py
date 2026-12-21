"""
Profile ownership.

The rule: a profile linked to an account belongs to that account, and being a
parent does not change that. It matters because a linked profile is about to
carry that person's connected Google/iCloud credentials, and "we share
everything" is a statement about two people, not a property the software should
assume.

These run under OIDC, because the boundary is between *accounts* and the static
provider deliberately has none.
"""
from __future__ import annotations

import datetime as dt

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from skylight_local import db as dbmod, oidc
from skylight_local.config import settings
from skylight_local.models import Category

ISSUER = "https://keycloak.test/realms/home"
CLIENT = "skylight-web"
KID = "test-key-1"


@pytest.fixture
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def realm(signing_key, monkeypatch):
    numbers = signing_key.public_key().public_numbers()

    def b64(value: int) -> str:
        import base64
        raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    jwks = {"keys": [{"kty": "RSA", "kid": KID, "use": "sig", "alg": "RS256",
                      "n": b64(numbers.n), "e": b64(numbers.e)}]}

    async def fake_fetch(force: bool = False):
        return jwt.PyJWKSet.from_dict(jwks)

    monkeypatch.setattr(oidc, "_fetch_jwks", fake_fetch)
    monkeypatch.setattr(settings, "web_auth", "oidc")
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_client_id", CLIENT)
    monkeypatch.setattr(settings, "oidc_audience", "")
    oidc.reset_cache()
    yield
    oidc.reset_cache()


def as_user(key, username: str, role: str = "skylight-parent") -> dict:
    now = dt.datetime.now(dt.timezone.utc)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption())
    token = jwt.encode({
        "iss": ISSUER, "sub": f"sub-{username}", "preferred_username": username,
        "iat": int(now.timestamp()),
        "exp": int((now + dt.timedelta(minutes=5)).timestamp()),
        "azp": CLIENT, "realm_access": {"roles": [role]},
    }, pem, algorithm="RS256", headers={"kid": KID})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def household_profiles(household):
    """Jordan and Casey, each linked to their own account, plus an unclaimed kid."""
    async with dbmod.sessionmaker()() as s:
        rows = [
            Category(household_id=household.id, label="Jordan",
                     web_username="jordan", position=0),
            Category(household_id=household.id, label="Casey",
                     web_username="casey", position=1),
            Category(household_id=household.id, label="Kid", position=2),
        ]
        s.add_all(rows)
        await s.commit()
        return {r.label: r.id for r in rows}


# ---------------------------------------------------------------------------
# the boundary
# ---------------------------------------------------------------------------

async def test_a_parent_cannot_edit_another_parents_profile(
        client, realm, signing_key, household_profiles):
    """The headline rule. Both are parents; neither owns the other."""
    r = await client.patch(f"/api/v1/profiles/{household_profiles['Casey']}",
                           headers=as_user(signing_key, "jordan"),
                           json={"label": "Renamed by Jordan"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "not_your_profile"


async def test_a_parent_cannot_delete_another_parents_profile(
        client, realm, signing_key, household_profiles):
    r = await client.delete(f"/api/v1/profiles/{household_profiles['Casey']}",
                            headers=as_user(signing_key, "jordan"))
    assert r.status_code == 403


async def test_a_parent_cannot_change_another_profiles_avatar(
        client, realm, signing_key, household_profiles, tmp_path):
    settings.avatar_dir = str(tmp_path / "avatars")
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    r = await client.post(
        f"/api/v1/profiles/{household_profiles['Casey']}/avatar",
        headers=as_user(signing_key, "jordan"),
        files={"file": ("x.png", png, "image/png")})
    assert r.status_code == 403


async def test_a_parent_cannot_take_over_a_linked_profile(
        client, realm, signing_key, household_profiles):
    """
    Relinking is how ownership would be *taken* rather than merely edited.

    If Jordan can point Casey's profile at his own account, he has acquired
    everything hanging off it — which shortly includes her calendar
    credentials.
    """
    r = await client.patch(f"/api/v1/profiles/{household_profiles['Casey']}",
                           headers=as_user(signing_key, "jordan"),
                           json={"web_username": "jordan"})
    assert r.status_code == 403
    # Refused by the general ownership check before the relink-specific one is
    # reached, which is why there is no `field` here — Jordan cannot manage this
    # profile at all, so he never gets as far as the link.
    assert r.json()["error"]["code"] == "not_your_profile"


# ---------------------------------------------------------------------------
# what is still allowed
# ---------------------------------------------------------------------------

async def test_you_may_edit_your_own_profile(client, realm, signing_key,
                                             household_profiles):
    r = await client.patch(f"/api/v1/profiles/{household_profiles['Jordan']}",
                           headers=as_user(signing_key, "jordan"),
                           json={"label": "Jordan T", "color": "#123abc"})
    assert r.status_code == 200, r.text
    assert r.json()["label"] == "Jordan T"


async def test_a_member_may_edit_their_own_profile(client, realm, signing_key,
                                                   household_profiles):
    """
    Your own profile is yours whatever your role — editing your name and
    colour should not need a parent.
    """
    r = await client.patch(f"/api/v1/profiles/{household_profiles['Jordan']}",
                           headers=as_user(signing_key, "jordan", "skylight-member"),
                           json={"label": "Just Jordan"})
    assert r.status_code == 200, r.text


async def test_a_member_still_cannot_touch_an_unclaimed_profile(
        client, realm, signing_key, household_profiles):
    """Unclaimed profiles belong to the household, so they need the role."""
    r = await client.patch(f"/api/v1/profiles/{household_profiles['Kid']}",
                           headers=as_user(signing_key, "jordan", "skylight-member"),
                           json={"label": "Nope"})
    assert r.status_code == 403


async def test_a_parent_manages_unclaimed_profiles(client, realm, signing_key,
                                                   household_profiles):
    """This is how the children's profiles get maintained."""
    r = await client.patch(f"/api/v1/profiles/{household_profiles['Kid']}",
                           headers=as_user(signing_key, "jordan"),
                           json={"label": "Riley"})
    assert r.status_code == 200, r.text


async def test_a_parent_may_claim_an_unclaimed_profile(client, realm,
                                                       signing_key,
                                                       household_profiles):
    r = await client.patch(f"/api/v1/profiles/{household_profiles['Kid']}",
                           headers=as_user(signing_key, "jordan"),
                           json={"web_username": "riley"})
    assert r.status_code == 200, r.text
    assert r.json()["web_username"] == "riley"


async def test_you_may_release_your_own_profile(client, realm, signing_key,
                                                household_profiles):
    """Handing it over, or letting it go, is the owner's to do."""
    r = await client.patch(f"/api/v1/profiles/{household_profiles['Jordan']}",
                           headers=as_user(signing_key, "jordan"),
                           json={"web_username": ""})
    assert r.status_code == 200, r.text
    assert r.json()["web_username"] is None


async def test_everyone_can_still_see_everyone(client, realm, signing_key,
                                               household_profiles):
    """
    Ownership restricts *managing*, not seeing.

    A shared family calendar in which people cannot see each other's profiles
    would not be a family calendar.
    """
    rows = (await client.get("/api/v1/profiles",
                             headers=as_user(signing_key, "jordan"))).json()
    assert {r["label"] for r in rows} == {"Jordan", "Casey", "Kid"}


# ---------------------------------------------------------------------------
# break-glass
# ---------------------------------------------------------------------------

async def test_the_static_credential_can_repair_a_link(client, web,
                                                       household_profiles):
    """
    The recovery path.

    Whoever holds the shared secret already has the whole household, so it can
    cross the ownership line — otherwise a wrong link locks everyone out with
    no way back.
    """
    r = await client.patch(f"/api/v1/profiles/{household_profiles['Casey']}",
                           headers=web, json={"web_username": "someone-else"})
    assert r.status_code == 200, r.text


async def test_me_reports_the_owned_profile_under_oidc(
        client, realm, signing_key, household_profiles):
    body = (await client.get("/api/v1/me",
                             headers=as_user(signing_key, "casey"))).json()
    assert body["profile"]["label"] == "Casey"
    assert "manage_any_profile" not in body["capabilities"]
