"""
OIDC token verification.

Everything is signed with a locally generated key and served from a stub JWKS,
so these run offline and can assert the rejections that matter — the ones an
attacker would try, not just the happy path.
"""
from __future__ import annotations

import datetime as dt
import json

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from skylight_local import oidc
from skylight_local.config import settings

ISSUER = "https://keycloak.test/realms/home"
CLIENT = "skylight-web"
KID = "test-key-1"


@pytest.fixture
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def oidc_realm(signing_key, monkeypatch):
    """Point the verifier at a stub realm whose JWKS we control."""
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
    monkeypatch.setattr(settings, "oidc_extra_client_ids", "")
    monkeypatch.setattr(settings, "oidc_audience", "")
    oidc.reset_cache()
    yield
    oidc.reset_cache()


def make_token(key, *, roles=("skylight-parent",), issuer=ISSUER, azp=CLIENT,
               expires_in=300, algorithm="RS256", audience=None, extra=None):
    now = dt.datetime.now(dt.timezone.utc)
    claims = {
        "iss": issuer,
        "sub": "user-123",
        "preferred_username": "jordan",
        "iat": int(now.timestamp()),
        "exp": int((now + dt.timedelta(seconds=expires_in)).timestamp()),
        "azp": azp,
        "realm_access": {"roles": list(roles)},
    }
    if audience is not None:
        claims["aud"] = audience
    claims.update(extra or {})

    if algorithm == "none":
        return jwt.encode(claims, key=None, algorithm="none",
                          headers={"kid": KID})
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption())
    return jwt.encode(claims, pem, algorithm=algorithm, headers={"kid": KID})


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# the happy path, and what it grants
# ---------------------------------------------------------------------------

async def test_a_parent_token_is_accepted_with_full_capabilities(
        client, household, oidc_realm, signing_key):
    r = await client.get("/api/v1/household",
                         headers=bearer(make_token(signing_key)))
    assert r.status_code == 200, r.text
    body = r.json()
    assert "manage_rewards" in body["capabilities"]
    assert "adjust_points" in body["capabilities"]


async def test_a_member_may_read_but_not_author_rewards(
        client, household, oidc_realm, signing_key):
    token = make_token(signing_key, roles=("skylight-member",))
    caps = (await client.get("/api/v1/household",
                             headers=bearer(token))).json()["capabilities"]
    assert "read" in caps and "redeem" in caps
    assert "manage_rewards" not in caps
    assert "manage_household" not in caps

    # …and the gate is enforced, not merely advertised.
    r = await client.post("/api/v1/rewards", headers=bearer(token),
                          json={"name": "TV", "point_value": 5})
    assert r.status_code == 403
    r = await client.post("/api/v1/profiles", headers=bearer(token),
                          json={"label": "Nope"})
    assert r.status_code == 403


async def test_client_roles_count_as_well_as_realm_roles(
        client, household, oidc_realm, signing_key):
    token = make_token(signing_key, roles=(),
                       extra={"resource_access":
                              {CLIENT: {"roles": ["skylight-parent"]}}})
    assert (await client.get("/api/v1/household",
                             headers=bearer(token))).status_code == 200


# ---------------------------------------------------------------------------
# service accounts
#
# A confidential client with `serviceAccountsEnabled` obtains tokens in its own
# name, so `azp` is that client — never the SPA's. Naming it in
# `oidc_extra_client_ids` is what lets automation in without turning the SPA
# into a client that accepts passwords.
# ---------------------------------------------------------------------------

AUTOMATION = "skylight-automation"


async def test_a_named_service_account_client_is_accepted(
        client, household, oidc_realm, signing_key, monkeypatch):
    monkeypatch.setattr(settings, "oidc_extra_client_ids", AUTOMATION)
    token = make_token(signing_key, azp=AUTOMATION)
    r = await client.get("/api/v1/household", headers=bearer(token))
    assert r.status_code == 200, r.text
    assert "manage_rewards" in r.json()["capabilities"]


async def test_a_service_account_gets_its_own_client_roles(
        client, household, oidc_realm, signing_key, monkeypatch):
    """Roles mapped onto the automation client, not the realm, still count."""
    monkeypatch.setattr(settings, "oidc_extra_client_ids", AUTOMATION)
    token = make_token(signing_key, azp=AUTOMATION, roles=(),
                       extra={"resource_access":
                              {AUTOMATION: {"roles": ["skylight-parent"]}}})
    assert (await client.get("/api/v1/household",
                             headers=bearer(token))).status_code == 200


async def test_extra_clients_do_not_widen_the_check_to_anything_else(
        client, household, oidc_realm, signing_key, monkeypatch):
    """The set stays closed: naming one more client admits exactly one more."""
    monkeypatch.setattr(settings, "oidc_extra_client_ids", AUTOMATION)
    token = make_token(signing_key, azp="some-other-app")
    assert (await client.get("/api/v1/household",
                             headers=bearer(token))).status_code == 401


async def test_the_spa_still_works_when_extras_are_configured(
        client, household, oidc_realm, signing_key, monkeypatch):
    """Adding automation must not evict the browser client from the set."""
    monkeypatch.setattr(settings, "oidc_extra_client_ids", f" {AUTOMATION} , ")
    assert (await client.get("/api/v1/household",
                             headers=bearer(make_token(signing_key)))).status_code == 200


# ---------------------------------------------------------------------------
# rejections
# ---------------------------------------------------------------------------

async def test_no_role_is_403_not_a_read_only_session(
        client, household, oidc_realm, signing_key):
    """
    Authenticated but entitled to nothing is almost always a broken realm.

    Saying so beats showing an empty app and letting someone conclude their
    data is gone.
    """
    r = await client.get("/api/v1/household",
                         headers=bearer(make_token(signing_key, roles=("other",))))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "no_role"


async def test_an_expired_token_is_rejected(client, household, oidc_realm,
                                            signing_key):
    token = make_token(signing_key, expires_in=-30)
    r = await client.get("/api/v1/household", headers=bearer(token))
    assert r.status_code == 401
    assert "expired" in r.json()["error"]["message"].lower()


async def test_a_token_from_another_realm_is_rejected(client, household,
                                                      oidc_realm, signing_key):
    token = make_token(signing_key, issuer="https://keycloak.test/realms/other")
    r = await client.get("/api/v1/household", headers=bearer(token))
    assert r.status_code == 401


async def test_a_token_for_another_client_is_rejected(client, household,
                                                      oidc_realm, signing_key):
    """
    `aud` alone is not enough.

    A token minted for a different client in the same realm can carry an
    acceptable audience, so `azp` — the client that actually obtained it — is
    checked separately.
    """
    token = make_token(signing_key, azp="some-other-app")
    r = await client.get("/api/v1/household", headers=bearer(token))
    assert r.status_code == 401
    assert "different client" in r.json()["error"]["message"]


async def test_a_token_signed_by_a_different_key_is_rejected(
        client, household, oidc_realm):
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    r = await client.get("/api/v1/household",
                         headers=bearer(make_token(stranger)))
    assert r.status_code == 401


async def test_alg_none_is_rejected(client, household, oidc_realm, signing_key):
    """The classic. RS256 is pinned, never read from the token's own header."""
    r = await client.get("/api/v1/household",
                         headers=bearer(make_token(signing_key, algorithm="none")))
    assert r.status_code == 401


async def test_an_hs256_token_signed_with_the_public_key_is_rejected(
        client, household, oidc_realm, signing_key):
    """
    The other classic: hand the verifier a symmetric token keyed on the public
    material it already trusts. Pinning the algorithm is what stops it.
    """
    import base64
    import hashlib
    import hmac

    public_pem = signing_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo)
    now = dt.datetime.now(dt.timezone.utc)

    def segment(payload: dict) -> bytes:
        return base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":")).encode()).rstrip(b"=")

    # PyJWT refuses to *encode* this, so assemble it by hand — which is exactly
    # what an attacker does. The defence that matters is on the decode side.
    head = segment({"alg": "HS256", "typ": "JWT", "kid": KID})
    body = segment({"iss": ISSUER, "sub": "attacker", "azp": CLIENT,
                    "iat": int(now.timestamp()),
                    "exp": int((now + dt.timedelta(minutes=5)).timestamp()),
                    "realm_access": {"roles": ["skylight-parent"]}})
    signature = base64.urlsafe_b64encode(
        hmac.new(public_pem, head + b"." + body, hashlib.sha256).digest()
    ).rstrip(b"=")
    forged = (head + b"." + body + b"." + signature).decode()
    r = await client.get("/api/v1/household", headers=bearer(forged))
    assert r.status_code == 401


async def test_a_malformed_token_is_401_not_500(client, household, oidc_realm):
    """
    Anything can arrive in an Authorization header — a static token from an
    older client, a truncated paste, a cookie. Parsing it has to fail as a
    rejection; an unhandled exception is a 500, which reads as "the server is
    broken" rather than "log in again".
    """
    from conftest import WEB_TOKEN

    for value in (WEB_TOKEN, "a.b", "....", "eyJhbGciOiJSUzI1NiJ9"):
        r = await client.get("/api/v1/household",
                             headers={"Authorization": f"Bearer {value}"})
        assert r.status_code == 401, (value, r.status_code)


async def test_audience_is_enforced_when_configured(client, household,
                                                    oidc_realm, signing_key,
                                                    monkeypatch):
    monkeypatch.setattr(settings, "oidc_audience", "skylight-api")

    wrong = make_token(signing_key, audience="something-else")
    assert (await client.get("/api/v1/household",
                             headers=bearer(wrong))).status_code == 401

    right = make_token(signing_key, audience="skylight-api")
    assert (await client.get("/api/v1/household",
                             headers=bearer(right))).status_code == 200


async def test_missing_issuer_config_is_a_500_not_an_auth_failure(
        client, household, monkeypatch):
    """Misconfiguration must not read as "your credentials are bad"."""
    monkeypatch.setattr(settings, "web_auth", "oidc")
    monkeypatch.setattr(settings, "oidc_issuer", "")
    r = await client.get("/api/v1/household",
                         headers={"Authorization": "Bearer anything"})
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "misconfigured"


async def test_an_unreachable_idp_does_not_read_as_bad_credentials(
        client, household, oidc_realm, signing_key, monkeypatch):
    import httpx as httpx_mod

    async def unreachable(force: bool = False):
        raise httpx_mod.ConnectError("keycloak is down")

    monkeypatch.setattr(oidc, "_fetch_jwks", unreachable)
    r = await client.get("/api/v1/household",
                         headers=bearer(make_token(signing_key)))
    assert r.status_code == 401
    # The message must point at the outage, not at the user's password.
    assert "identity provider" in r.json()["error"]["message"]


async def test_an_unknown_kid_forces_one_refetch(client, household,
                                                 oidc_realm, signing_key,
                                                 monkeypatch):
    """A key rotation must recover without waiting out the cache TTL."""
    calls: list[bool] = []
    original = oidc._fetch_jwks

    async def counting(force: bool = False):
        calls.append(force)
        return await original(force)

    monkeypatch.setattr(oidc, "_fetch_jwks", counting)

    pem = signing_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption())
    now = dt.datetime.now(dt.timezone.utc)
    rotated = jwt.encode(
        {"iss": ISSUER, "sub": "u", "azp": CLIENT,
         "iat": int(now.timestamp()),
         "exp": int((now + dt.timedelta(minutes=5)).timestamp()),
         "realm_access": {"roles": ["skylight-parent"]}},
        pem, algorithm="RS256", headers={"kid": "a-kid-we-have-never-seen"})

    await client.get("/api/v1/household", headers=bearer(rotated))
    assert calls == [False, True], calls
