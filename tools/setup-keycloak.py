#!/usr/bin/env python3
"""
Configure Keycloak for the web app. Idempotent — safe to re-run.

Creates the public SPA client and the two realm roles the API authorises
against, and can grant a role to a user. Written as a script rather than done
in the admin console so the realm's shape is reviewable, reproducible, and
recoverable if Keycloak is ever rebuilt.

    export KC_URL=https://auth.example.com
    export KC_REALM=home
    export KC_ADMIN_CLIENT_ID=... KC_ADMIN_CLIENT_SECRET=...

    python3 tools/setup-keycloak.py                     # client + roles
    python3 tools/setup-keycloak.py --grant jordan=parent  # …and a role
    python3 tools/setup-keycloak.py --service-account   # automation credential

The service account needs `manage-clients`, `manage-users`, `manage-realm` and
`view-realm` on the target realm. It does **not** need `create-realm`: this
configures an existing realm rather than making one, which is why it targets
the household's existing realm instead of standing up a second.
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

KC_URL = os.environ.get("KC_URL", "https://auth.example.com").rstrip("/")
REALM = os.environ.get("KC_REALM", "home")

#: Where the app is served. Keycloak matches redirect URIs exactly (or by
#: wildcard), and the front end derives its own from `window.location.origin`
#: plus the Vite base — so this is the trailing-slash form it actually sends.
APP_URL = os.environ.get("SKYLIGHT_APP_URL", "https://skylight.example.com/app/")
APP_ORIGIN = APP_URL.split("/app/")[0]
DEV_URL = "http://localhost:5173/"
DEV_ORIGIN = "http://localhost:5173"

CLIENT_ID = os.environ.get("SKYLIGHT_OIDC_CLIENT_ID", "skylight-web")

#: The automation client — a *confidential* client whose service account is the
#: identity scripts and agents use. Separate from the SPA on purpose: the SPA is
#: public and cannot hold a secret, and enabling the password grant on it to let
#: automation in would make every user in the realm reachable by password from
#: anywhere. A service account has no password, no user, and rotates on its own.
AUTOMATION_CLIENT_ID = os.environ.get(
    "SKYLIGHT_OIDC_AUTOMATION_CLIENT_ID", "skylight-automation")

ROLES = {
    "skylight-parent": "Full access to the household web app: profiles, "
                       "rewards, star balances, devices and settings.",
    "skylight-member": "Everyday use of the household web app: calendar, "
                       "tasks, lists and meals, and redeeming rewards. Cannot "
                       "author rewards, adjust star balances, or manage "
                       "profiles and devices.",
}

#: Some edges in front of Keycloak (a Cloudflare tunnel, for one) reject the
#: default `Python-urllib` agent with a 403 before Keycloak ever sees the request.
UA = "skylight-local-setup/1.0"

_ctx = ssl.create_default_context()
#: TLS is verified by default. `KC_INSECURE=1` turns verification off, for a
#: Keycloak behind a private CA this machine does not trust.
if os.environ.get("KC_INSECURE") == "1":
    _ctx.check_hostname = False
    _ctx.verify_mode = ssl.CERT_NONE


def _token() -> str:
    try:
        client = os.environ["KC_ADMIN_CLIENT_ID"]
        secret = os.environ["KC_ADMIN_CLIENT_SECRET"]
    except KeyError as exc:
        sys.exit(f"{exc.args[0]} is not set.")
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": client, "client_secret": secret}).encode()
    req = urllib.request.Request(
        f"{KC_URL}/realms/master/protocol/openid-connect/token", data=body,
        headers={"User-Agent": UA,
                 "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, context=_ctx) as r:
        return json.loads(r.read())["access_token"]


def api(method: str, path: str, tok: str, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"{KC_URL}{path}", data=data, method=method,
        headers={"Authorization": f"Bearer {tok}", "User-Agent": UA,
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, context=_ctx) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()[:300]


# ---------------------------------------------------------------------------
# the client
# ---------------------------------------------------------------------------

def client_definition() -> dict:
    return {
        "clientId": CLIENT_ID,
        "name": "Skylight (household web app)",
        "enabled": True,
        # A browser cannot keep a secret, so it does not get one. PKCE is what
        # protects the flow.
        "publicClient": True,
        "standardFlowEnabled": True,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False,
        "redirectUris": [APP_URL, DEV_URL],
        # Without these the token exchange is blocked by CORS *after* a
        # successful login, which reads as an application bug rather than a
        # realm setting. This is the step people miss.
        "webOrigins": [APP_ORIGIN, DEV_ORIGIN],
        "attributes": {
            # Reject an authorization request that arrives without a challenge,
            # so the protection cannot be silently skipped.
            "pkce.code.challenge.method": "S256",
            "post.logout.redirect.uris": f"{APP_URL}##{DEV_URL}",
        },
    }


def ensure_client(tok: str) -> str:
    status, found = api(
        "GET", f"/admin/realms/{REALM}/clients?clientId="
               f"{urllib.parse.quote(CLIENT_ID)}", tok)
    if status != 200:
        sys.exit(f"could not list clients: {status} {found}")

    if found:
        uuid = found[0]["id"]
        # Re-runs converge: push the definition rather than assuming whatever
        # is there is what this file says.
        status, body = api("PUT", f"/admin/realms/{REALM}/clients/{uuid}", tok,
                           {**found[0], **client_definition()})
        print(f"  client {CLIENT_ID!r}: updated ({status})")
        return uuid

    status, body = api("POST", f"/admin/realms/{REALM}/clients", tok,
                       client_definition())
    if status not in (201, 204):
        sys.exit(f"could not create client: {status} {body}")
    _, found = api("GET", f"/admin/realms/{REALM}/clients?clientId="
                          f"{urllib.parse.quote(CLIENT_ID)}", tok)
    print(f"  client {CLIENT_ID!r}: created")
    return found[0]["id"]


# ---------------------------------------------------------------------------
# the automation client (service account)
# ---------------------------------------------------------------------------

def automation_definition() -> dict:
    return {
        "clientId": AUTOMATION_CLIENT_ID,
        "name": "Skylight (automation service account)",
        "enabled": True,
        # Confidential: it holds a secret, which is the whole point.
        "publicClient": False,
        # No browser flow, no password grant. `client_credentials` only, so the
        # only thing this credential can do is be itself.
        "standardFlowEnabled": False,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": True,
        "redirectUris": [],
        "webOrigins": [],
    }


def ensure_automation_client(tok: str, role: str) -> None:
    """Create (or converge) the automation client and grant it `role`."""
    path = (f"/admin/realms/{REALM}/clients?clientId="
            f"{urllib.parse.quote(AUTOMATION_CLIENT_ID)}")
    status, found = api("GET", path, tok)
    if status != 200:
        sys.exit(f"could not list clients: {status} {found}")

    if found:
        uuid = found[0]["id"]
        api("PUT", f"/admin/realms/{REALM}/clients/{uuid}", tok,
            {**found[0], **automation_definition()})
        print(f"  client {AUTOMATION_CLIENT_ID!r}: updated")
    else:
        status, body = api("POST", f"/admin/realms/{REALM}/clients", tok,
                           automation_definition())
        if status not in (201, 204):
            sys.exit(f"could not create automation client: {status} {body}")
        _, found = api("GET", path, tok)
        uuid = found[0]["id"]
        print(f"  client {AUTOMATION_CLIENT_ID!r}: created")

    # The service account is a real (hidden) user; roles hang off it exactly as
    # they do off a person, which is why the API authorises it with no special
    # case for machines.
    status, account = api(
        "GET", f"/admin/realms/{REALM}/clients/{uuid}/service-account-user", tok)
    if status != 200:
        sys.exit(f"no service account user: {status} {account}")

    status, definition = api("GET", f"/admin/realms/{REALM}/roles/{role}", tok)
    if status != 200:
        sys.exit(f"role {role!r} does not exist: {status} {definition}")
    status, body = api(
        "POST",
        f"/admin/realms/{REALM}/users/{account['id']}/role-mappings/realm",
        tok, [definition])
    print(f"  {AUTOMATION_CLIENT_ID} -> {role}: "
          f"{'granted' if status in (201, 204) else f'FAILED {status} {body}'}")

    status, secret = api(
        "GET", f"/admin/realms/{REALM}/clients/{uuid}/client-secret", tok)
    if status != 200:
        sys.exit(f"could not read client secret: {status} {secret}")

    print()
    print("Credentials — store these, they are not shown again by this script:")
    print(f"  SKYLIGHT_AUTOMATION_CLIENT_ID={AUTOMATION_CLIENT_ID}")
    print(f"  SKYLIGHT_AUTOMATION_CLIENT_SECRET={secret['value']}")
    print()
    print("And let the API accept them:")
    print(f"  SKYLIGHT_OIDC_EXTRA_CLIENT_IDS: {AUTOMATION_CLIENT_ID}")


# ---------------------------------------------------------------------------
# roles
# ---------------------------------------------------------------------------

def ensure_roles(tok: str) -> None:
    status, existing = api("GET", f"/admin/realms/{REALM}/roles", tok)
    have = {r["name"] for r in existing} if status == 200 else set()
    for name, description in ROLES.items():
        if name in have:
            api("PUT", f"/admin/realms/{REALM}/roles/{name}", tok,
                {"name": name, "description": description})
            print(f"  role {name!r}: already present")
            continue
        status, body = api("POST", f"/admin/realms/{REALM}/roles", tok,
                           {"name": name, "description": description})
        print(f"  role {name!r}: "
              f"{'created' if status in (201, 204) else f'FAILED {status} {body}'}")


def grant(tok: str, username: str, role: str) -> None:
    status, users = api(
        "GET", f"/admin/realms/{REALM}/users?username="
               f"{urllib.parse.quote(username)}&exact=true", tok)
    if status != 200 or not users:
        print(f"  {username}: NOT FOUND")
        return
    user = users[0]

    status, definition = api("GET", f"/admin/realms/{REALM}/roles/{role}", tok)
    if status != 200:
        print(f"  {username}: role {role!r} does not exist")
        return

    status, body = api(
        "POST", f"/admin/realms/{REALM}/users/{user['id']}/role-mappings/realm",
        tok, [definition])
    print(f"  {username} -> {role}: "
          f"{'granted' if status in (204, 201) else f'FAILED {status} {body}'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--grant", action="append", default=[], metavar="USER=ROLE",
        help="grant a role, e.g. jordan=parent (or the full skylight-parent)")
    parser.add_argument(
        "--service-account", nargs="?", const="skylight-parent", metavar="ROLE",
        help="create the automation client, grant it ROLE (default "
             "skylight-parent), and print its credentials")
    args = parser.parse_args()

    tok = _token()
    print(f"realm {REALM!r} at {KC_URL}")

    # `--service-account` deliberately leaves the SPA client alone. Minting an
    # automation credential is not a reason to re-push the browser client's
    # definition over whatever the realm currently has — a redirect URI added
    # by hand and silently reverted here logs the household out of the web app,
    # and the cause would be nowhere near the symptom.
    if not args.service_account:
        ensure_client(tok)
    ensure_roles(tok)

    for pair in args.grant:
        username, _, role = pair.partition("=")
        if not role:
            sys.exit(f"--grant wants USER=ROLE, got {pair!r}")
        if not role.startswith("skylight-"):
            role = f"skylight-{role}"
        grant(tok, username, role)

    if args.service_account:
        role = args.service_account
        if not role.startswith("skylight-"):
            role = f"skylight-{role}"
        ensure_automation_client(tok, role)
        return

    print()
    print("Point the server at it:")
    print(f"  SKYLIGHT_WEB_AUTH: oidc")
    print(f"  SKYLIGHT_OIDC_ISSUER: {KC_URL}/realms/{REALM}")
    print(f"  SKYLIGHT_OIDC_CLIENT_ID: {CLIENT_ID}")


if __name__ == "__main__":
    main()
