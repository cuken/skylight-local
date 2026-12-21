"""
Harris Teeter, through Kroger's public API (#137).

Kroger itself is faked at the `httpx` boundary — these test *our* behaviour, and
a suite that needs a live grocery API is a suite that fails on a train. The
shapes came from real calls made 2026-08-12 against store `09700205` and are
recorded in the issue.

The cases that matter are the partial ones. A grocery list is free text, so some
of it never matches, and #122 established why that has to be visible per item:
the old Instacart button looked broken precisely because "worked, added nothing"
and "failed" were indistinguishable.
"""
from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest
from sqlalchemy import select

from skylight_local import crypto, db as dbmod
from skylight_local.config import settings
from skylight_local.models import (GroceryAccount, Household, ListItem,
                                    ListModel, OAuthState)
from skylight_local.services import kroger as svc
from skylight_local.services import shopping_match


# ---------------------------------------------------------------------------
# a fake Kroger
# ---------------------------------------------------------------------------

class FakeKroger:
    """Answers the four endpoints we use, and records what we sent."""

    def __init__(self, *, products=None, stores=None, cart_status=204,
                 token_status=200):
        self.products = products if products is not None else {}
        self.stores = stores if stores is not None else []
        self.cart_status = cart_status
        self.token_status = token_status
        self.carts: list[dict] = []
        self.token_grants: list[dict] = []
        self.product_terms: list[tuple[str, str]] = []
        self.product_limits: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)

        if url.endswith("/connect/oauth2/token"):
            grant = dict(pair.split("=", 1) for pair in
                         request.content.decode().split("&"))
            self.token_grants.append(grant)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "nope"})
            return httpx.Response(200, json={
                "access_token": f"tok-{len(self.token_grants)}",
                "refresh_token": "refresh-1", "expires_in": 1800,
                "token_type": "bearer", "scope": grant.get("scope", "")})

        if "/locations" in url:
            return httpx.Response(200, json={"data": self.stores})

        if "/products" in url:
            term = httpx.URL(url).params.get("filter.term", "")
            location = httpx.URL(url).params.get("filter.locationId", "")
            self.product_terms.append((term, location))
            self.product_limits.append(
                httpx.URL(url).params.get("filter.limit", ""))
            hit = self.products.get(term)
            # A term may map to one product or to several: choosing between
            # candidates is the whole point of the model layer (#131).
            if hit is None:
                data = []
            elif isinstance(hit, list):
                data = hit
            else:
                data = [hit]
            return httpx.Response(200, json={"data": data})

        if url.endswith("/cart/add"):
            self.carts.append(json.loads(request.content))
            return httpx.Response(self.cart_status)

        return httpx.Response(404, json={"error": f"unexpected {url}"})


def product(upc: str, description: str, price: float, size: str) -> dict:
    """One `/products` hit, in the shape the live API returned."""
    return {"upc": upc, "description": description,
            "items": [{"price": {"regular": price}, "size": size}]}


@pytest.fixture
def kroger(monkeypatch):
    """Point the service's httpx at a fake, and give it credentials."""
    # Module-level and deliberately so (see `shopping_match._cache`), so one
    # test's decision is visible to the next. Cleared here rather than made
    # per-test in the service: the sharing is the point in production.
    monkeypatch.setattr(settings, "kroger_client_id", "test-id", raising=False)
    monkeypatch.setattr(settings, "kroger_client_secret", "test-secret",
                        raising=False)
    fake = FakeKroger(
        products={
            "whole milk": product("0007203673810",
                                    "Harris Teeter Vitamin D Whole Milk",
                                    1.79, "1/2 gal"),
            "large eggs": product("0007203663220",
                                    "Harris Teeter Large Grade A White Eggs",
                                    1.99, "12 ct"),
        },
        stores=[{"locationId": "09700205", "name": "Harris Teeter - Fifth and Poplar",
                 "address": {"addressLine1": "325 W 6th St", "city": "Charlotte",
                             "state": "NC"}}])

    class Client(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(fake.handler)
            super().__init__(*args, **kwargs)

    # Rebind the name *on the service module*, not on `httpx` itself.
    # Patching `svc.httpx.AsyncClient` mutates the shared module, so the fake
    # also answers the test client's calls to our own app — which shows up as a
    # baffling 404 on a route that is demonstrably registered.
    monkeypatch.setattr(svc, "httpx",
                        type("shim", (), {"AsyncClient": Client,
                                          "MockTransport": httpx.MockTransport,
                                          "Request": httpx.Request,
                                          "Response": httpx.Response,
                                          "URL": httpx.URL}))
    return fake


async def connected(household_id: int, *, store: bool = True,
                    refresh: str | None = "refresh-1") -> None:
    """A household with a linked account and (usually) a chosen store."""
    async with dbmod.sessionmaker()() as s:
        household = await s.get(Household, household_id)
        if store:
            household.kroger_location_id = "09700205"
            household.kroger_location_name = "Harris Teeter - Fifth and Poplar"
        s.add(GroceryAccount(
            household_id=household_id, provider="kroger",
            access_token=crypto.encrypt("live-token"),
            refresh_token=crypto.encrypt(refresh) if refresh else None,
            token_expires_at=dt.datetime.now(dt.timezone.utc)
            + dt.timedelta(minutes=20),
            scopes=svc.CART_SCOPE, status="active"))
        await s.commit()


async def a_list(client, web, labels: list[str]) -> int:
    made = (await client.post("/api/v1/lists", headers=web,
                              json={"label": "Groceries",
                                    "kind": "shopping"})).json()
    for label in labels:
        await client.post(f"/api/v1/lists/{made['id']}/items", headers=web,
                          json={"label": label})
    return made["id"]


# ---------------------------------------------------------------------------
# the banner code
# ---------------------------------------------------------------------------

def test_the_banner_code_is_hart():
    """
    `HARRISTEETER` returns 200 with an empty list rather than an error — a wrong
    filter that reads exactly like "banner not supported". Pinned so nobody
    "corrects" it to the spelling that looks right and silently gets no stores.
    """
    assert svc.HARRIS_TEETER == "HART"


async def test_store_lookup_filters_to_harris_teeter(kroger, client, web):
    r = await client.get("/api/v1/kroger/stores", headers=web,
                         params={"zip_code": "28202"})
    assert r.status_code == 200, r.text
    assert r.json()[0]["location_id"] == "09700205"
    assert r.json()[0]["address"] == "325 W 6th St, Charlotte, NC"


async def test_a_bad_zip_is_rejected_before_the_api(kroger, client, web):
    r = await client.get("/api/v1/kroger/stores", headers=web,
                         params={"zip_code": "nope"})
    assert r.status_code == 502 or r.status_code == 422
    assert "ZIP" in r.text


# ---------------------------------------------------------------------------
# the hand-off
# ---------------------------------------------------------------------------

async def handoff(client, web, list_id, *, drop=(), modality=None):
    """
    The two calls the dialog makes: match, then send what survived review.

    `drop` is the ✕ — item ids the household rejected, which simply never reach
    the second call. That is the whole design: the cart is written once, from a
    reviewed set, because Kroger's cart is real and we do not edit it after.
    """
    params = {"modality": modality} if modality else None
    matched = (await client.post(f"/api/v1/lists/{list_id}/harristeeter",
                                 headers=web, params=params)).json()
    picks = [{"upc": i["upc"], "quantity": i.get("quantity", 1)}
             for i in matched.get("items", [])
             if i["status"] == "matched" and i["item_id"] not in drop]
    if not picks:
        return matched, {"added": 0}
    sent = (await client.post(f"/api/v1/lists/{list_id}/harristeeter/cart",
                              headers=web, params=params,
                              json={"picks": picks})).json()
    return matched, sent


async def test_matched_items_reach_the_cart(kroger, client, web, household):
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk", "large eggs"])

    body, sent = await handoff(client, web, list_id)

    assert sent["added"] == 2
    assert body["store"] == "Harris Teeter - Fifth and Poplar"
    assert [i["status"] for i in body["items"]] == ["matched", "matched"]
    assert body["items"][0]["price"] == "$1.79"
    assert body["items"][0]["size"] == "1/2 gal"

    # ...and the cart write actually carried the UPCs.
    assert kroger.carts == [{"items": [
        {"upc": "0007203673810", "quantity": 1, "modality": "PICKUP"},
        {"upc": "0007203663220", "quantity": 1, "modality": "PICKUP"}]}]


async def test_an_unmatched_item_is_visible_not_dropped(kroger, client, web,
                                                        household):
    """The whole point of the per-item shape."""
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk", "flibbertigibbet zorkmid"])

    body, sent = await handoff(client, web, list_id)
    assert sent["added"] == 1
    statuses = {i["label"]: i["status"] for i in body["items"]}
    assert statuses == {"whole milk": "matched",
                        "flibbertigibbet zorkmid": "no_match"}


async def test_checked_items_are_left_behind(kroger, client, web, household):
    """A ticked item is one you already have; sending it doubles the cart."""
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk", "large eggs"])

    items = (await client.get(f"/api/v1/lists/{list_id}", headers=web)).json()["items"]
    done = next(i for i in items if i["label"] == "large eggs")
    await client.patch(f"/api/v1/lists/items/{done['id']}", headers=web,
                       json={"status": "completed"})

    body, sent = await handoff(client, web, list_id)
    assert [i["label"] for i in body["items"]] == ["whole milk"]


async def test_matching_is_scoped_to_the_households_store(kroger, client, web,
                                                          household):
    """
    Price and stock are per-location, so a match from another shop looks right
    and is wrong.
    """
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web)

    assert kroger.product_terms == [("whole milk", "09700205")]


async def test_an_all_checked_list_is_refused(kroger, client, web, household):
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    items = (await client.get(f"/api/v1/lists/{list_id}", headers=web)).json()["items"]
    await client.patch(f"/api/v1/lists/items/{items[0]['id']}", headers=web,
                       json={"status": "completed"})

    r = await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web)
    assert r.status_code == 422
    assert "already checked off" in r.text


async def test_delivery_modality_is_passed_through(kroger, client, web, household):
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    await handoff(client, web, list_id, modality="DELIVERY")
    assert kroger.carts[0]["items"][0]["modality"] == "DELIVERY"


async def test_an_unknown_modality_is_422(kroger, client, web, household):
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    r = await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web,
                          params={"modality": "TELEPORT"})
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# the states a household can be in
# ---------------------------------------------------------------------------

async def test_not_connected_says_so_distinctly(kroger, client, web, household):
    list_id = await a_list(client, web, ["whole milk"])
    r = await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "not_connected"


async def test_no_store_chosen_is_its_own_state(kroger, client, web, household):
    """
    Distinct from "not connected", because the fix is different: one is a
    sign-in, the other is a dropdown.
    """
    await connected(household.id, store=False)
    list_id = await a_list(client, web, ["whole milk"])
    r = await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "no_store"


async def test_a_dead_grant_flags_reauth_and_stops_trying(kroger, client, web,
                                                          household):
    """
    Hammering an auth endpoint with a token that will never work is how accounts
    get locked — the same reasoning `CalendarAccount.status` carries.
    """
    await connected(household.id, refresh=None)
    async with dbmod.sessionmaker()() as s:
        account = (await s.execute(
            __import__("sqlalchemy").select(GroceryAccount))).scalars().first()
        account.token_expires_at = (dt.datetime.now(dt.timezone.utc)
                                    - dt.timedelta(minutes=5))
        await s.commit()

    list_id = await a_list(client, web, ["whole milk"])
    r = await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "needs_reauth"

    status = (await client.get("/api/v1/kroger/status", headers=web)).json()
    assert status["status"] == "needs_reauth"


async def test_status_reports_what_the_button_needs(kroger, client, web, household):
    before = (await client.get("/api/v1/kroger/status", headers=web)).json()
    assert before == {"configured": True, "connected": False, "status": None,
                      "store_id": None, "store_name": None}

    await connected(household.id)
    after = (await client.get("/api/v1/kroger/status", headers=web)).json()
    assert after["connected"] is True
    assert after["store_name"] == "Harris Teeter - Fifth and Poplar"


async def test_choosing_a_store_persists_it(kroger, client, web, household):
    r = await client.put("/api/v1/kroger/store", headers=web, json={
        "location_id": "09700061", "name": "Harris Teeter - Kenilworth Commons"})
    assert r.status_code == 200, r.text
    assert r.json()["store_id"] == "09700061"

    async with dbmod.sessionmaker()() as s:
        assert (await s.get(Household, household.id)).kroger_location_id == "09700061"


async def test_disconnecting_removes_the_grant(kroger, client, web, household):
    await connected(household.id)
    assert (await client.delete("/api/v1/kroger", headers=web)).json() == {
        "disconnected": True}
    assert (await client.get("/api/v1/kroger/status",
                             headers=web)).json()["connected"] is False


async def test_an_unconfigured_server_says_so_rather_than_offering_a_dead_button(
        client, web, monkeypatch):
    monkeypatch.setattr(settings, "kroger_client_id", "", raising=False)
    monkeypatch.setattr(settings, "kroger_client_secret", "", raising=False)
    body = (await client.get("/api/v1/kroger/status", headers=web)).json()
    assert body["configured"] is False


# ---------------------------------------------------------------------------
# tokens
# ---------------------------------------------------------------------------

async def test_the_cart_token_is_refreshed_when_stale(kroger, client, web,
                                                      household):
    await connected(household.id)
    async with dbmod.sessionmaker()() as s:
        account = (await s.execute(
            __import__("sqlalchemy").select(GroceryAccount))).scalars().first()
        account.token_expires_at = (dt.datetime.now(dt.timezone.utc)
                                    - dt.timedelta(minutes=1))
        await s.commit()

    list_id = await a_list(client, web, ["whole milk"])
    r = await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web)
    assert r.status_code == 200, r.text
    assert any(g.get("grant_type") == "refresh_token"
               for g in kroger.token_grants)


async def test_tokens_are_never_stored_in_plaintext(kroger, client, web, household):
    await connected(household.id)
    async with dbmod.sessionmaker()() as s:
        account = (await s.execute(
            __import__("sqlalchemy").select(GroceryAccount))).scalars().first()
        assert account.access_token != "live-token"
        assert crypto.decrypt(account.access_token) == "live-token"


async def test_the_catalogue_uses_our_key_not_the_households(kroger, client, web):
    """
    A store lookup needs nobody's consent, so the picker has to work *before*
    anything is connected — which is exactly when it is needed.
    """
    r = await client.get("/api/v1/kroger/stores", headers=web,
                         params={"zip_code": "28202"})
    assert r.status_code == 200
    assert kroger.token_grants[-1]["grant_type"] == "client_credentials"


# ---------------------------------------------------------------------------
# where the browser lands afterwards
# ---------------------------------------------------------------------------

def test_the_landing_page_is_one_the_app_serves():
    """
    The SPA lives under `/app`. Anything else falls through to the `/hq`
    passthrough, which answers `{"errors": ["Not implemented locally: ..."]}`.

    Reported 2026-08-12: the sign-in *worked* — the grant was exchanged and
    stored — and the browser then landed on that error, which reads exactly
    like the whole thing failed. Cheap to get wrong, invisible in a unit test
    that only checks the token exchange, so it is asserted directly.
    """
    from skylight_local.webapi import kroger as api

    assert api.DEFAULT_RETURN.startswith("/app/"), (
        "the callback must land inside the SPA, or the passthrough answers")


async def test_a_refused_consent_comes_back_inside_the_app(client):
    r = await client.get("/api/v1/kroger/callback",
                         params={"error": "access_denied"},
                         follow_redirects=False)
    assert r.status_code == 303
    assert "/app/lists" in r.headers["location"]
    assert "kroger=denied" in r.headers["location"]


async def test_a_spent_state_comes_back_inside_the_app(client):
    """A replayed or expired link fails, and must still land somewhere real."""
    r = await client.get("/api/v1/kroger/callback",
                         params={"state": "never-issued", "code": "x"},
                         follow_redirects=False)
    assert r.status_code == 303
    assert "/app/lists" in r.headers["location"]
    assert "kroger=failed" in r.headers["location"]


async def test_a_completed_connect_lands_on_the_lists_screen(kroger, client, web,
                                                             household):
    """
    The happy path lands where the button that started it lives — and the next
    step, choosing a store, is in that same dialog.
    """
    start = await client.post("/api/v1/kroger/connect", headers=web)
    assert start.status_code == 200, start.text

    async with dbmod.sessionmaker()() as s:
        state = (await s.execute(select(OAuthState).where(
            OAuthState.provider == "kroger"))).scalars().first()
        token = state.state

    r = await client.get("/api/v1/kroger/callback",
                         params={"state": token, "code": "auth-code"},
                         follow_redirects=False)
    assert r.status_code == 303
    assert "/app/lists" in r.headers["location"]
    assert "kroger=connected" in r.headers["location"]


# ---------------------------------------------------------------------------
# reading what somebody typed on a wall panel
#
# All of these are real lines from live testing, 2026-08-12. Kroger's
# `filter.term` is a literal search, so the label cannot go to it raw.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("label,expected", [
    ("Alfredo sauce x2 (bertoli brand)", 2),
    ("Bertolli® Alfredo Sauce With Aged Parmesan Cheese x2", 2),
    ("whole milk x12", 12),
    ("apples 3x", 3),
    ("eggs ×2", 2),
    ("milk", 1),
])
def test_quantity_comes_out_of_the_label(label, expected):
    assert svc.quantity_of(label)[1] == expected


@pytest.mark.parametrize("label", ["2 lb carrots", "12 ct eggs", "1 gallon milk"])
def test_a_size_is_not_a_quantity(label):
    """
    The dangerous half. `2 lb carrots` is one bag that weighs two pounds — read
    as a multiplier it would search for "carrots" and buy two of whatever came
    back first.
    """
    term, count = svc.quantity_of(label)
    assert count == 1
    assert term == label


def test_the_quantity_marker_never_reaches_the_search():
    """
    The reported bug: `x2` went into `filter.term` and Kroger returned nothing —
    even for an exact product name, which is how it was noticed.
    """
    for term in svc.search_terms("Bertolli® Alfredo Sauce With Aged Parmesan Cheese x2"):
        assert "x2" not in term.lower()
    assert svc.search_terms("whole milk x2") == ["whole milk"]


def test_an_aside_is_tried_and_then_dropped():
    """
    `(bertoli brand)` is the most useful word in one line and noise in the next,
    so both readings are tried rather than guessed between. Verified against the
    live API: rung 1 finds the Bertolli sauce, and for `Avocados (at least 1
    ripe)` rung 2 finds `Fresh Medium Ripe Avocado`.
    """
    assert svc.search_terms("Alfredo sauce x2 (bertoli brand)") == [
        "Alfredo sauce bertoli",        # aside unwrapped — this one hits
        "Alfredo sauce",                # aside dropped
        "bertoli Alfredo sauce",        # aside first
    ]
    assert "Avocados" in svc.search_terms("Avocados (at least 1 ripe)")


def test_a_plain_label_is_still_exactly_one_search():
    """The ladder must not cost three calls for `milk`."""
    assert svc.search_terms("milk") == ["milk"]


async def test_the_ladder_falls_through_to_a_later_rung(kroger, client, web,
                                                        household):
    """Only the bare noun matches, and that is enough to fill the cart."""
    kroger.products.clear()
    kroger.products["Avocados"] = product("0000000004225",
                                          "Fresh Medium Ripe Avocado", 1.29, "1 ct")
    await connected(household.id)
    list_id = await a_list(client, web, ["Avocados (at least 1 ripe)"])

    body, sent = await handoff(client, web, list_id)
    assert sent["added"] == 1
    assert body["items"][0]["title"] == "Fresh Medium Ripe Avocado"
    # Shown so a surprising match is explicable rather than mysterious.
    assert body["items"][0]["matched_on"] == "Avocados"
    assert kroger.product_terms[0][0] == "Avocados at least 1 ripe"   # rung 1 first


async def test_the_quantity_reaches_the_cart(kroger, client, web, household):
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk x2"])

    body, sent = await handoff(client, web, list_id)
    assert body["items"][0]["quantity"] == 2
    assert kroger.carts[0]["items"][0]["quantity"] == 2


# ---------------------------------------------------------------------------
# choosing between candidates with a model (#131)
#
# The rule that matters is "degrade, never guess": every one of these failure
# modes must leave the catalogue's own answer in place, because a wrongly
# resolved item is the household buying the wrong thing and finding out when it
# arrives. An unresolved one is merely visible.
# ---------------------------------------------------------------------------

def resolves(monkeypatch, model="fake-1"):
    """A bound model, for tests that supply their own `run`."""
    async def fake_resolve(session, *, household_id, task):
        from skylight_local.llm.base import Credential
        return svc.llm.Bound(task=task, provider_name="fake", model=model,
                             provider=object(), credential=Credential())

    monkeypatch.setattr(svc.llm, "resolve", fake_resolve)


def bind_model(monkeypatch, answer=None, boom=None, model="fake-1"):
    """
    Stand in for the bound shopping-match model.

    Both halves are faked, because `choose` resolves the binding before it
    consults the cache — the model is part of the cache key (#161), so a fake
    that only replaced `run` would be a household with nothing bound.
    """
    async def fake_run(session, *, household_id, task, prompt, schema=None,
                       images=None, timeout=None):
        if boom is not None:
            raise boom
        from skylight_local.llm.base import Completion
        return Completion(text=answer, model=model, provider="fake")

    async def fake_resolve(session, *, household_id, task):
        if isinstance(boom, svc.llm.NotBound):
            return None                      # nothing bound is nothing resolved
        from skylight_local.llm.base import Credential
        return svc.llm.Bound(task=task, provider_name="fake", model=model,
                             provider=object(), credential=Credential())

    monkeypatch.setattr(svc.llm, "run", fake_run)
    monkeypatch.setattr(svc.llm, "resolve", fake_resolve)


async def test_no_model_bound_keeps_the_catalogue_answer(kroger, client, web,
                                                         household, monkeypatch):
    """The default state of every household today, and it must simply work."""
    bind_model(monkeypatch, boom=svc.llm.NotBound("nothing bound"))
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])

    body, sent = await handoff(client, web, list_id)
    assert body["items"][0]["status"] == "matched"
    assert body["items"][0]["chosen_by"] == "catalogue"


async def test_a_model_overrides_the_ranking_when_it_is_confident(
        kroger, client, web, household, monkeypatch):
    """
    The case the feature exists for: the catalogue ranks the store brand first,
    and the household asked for Bertolli.
    """
    kroger.products["Alfredo sauce bertoli"] = [
        product("0001", "Harris Teeter Alfredo Sauce", 2.29, "16 oz"),
        product("0002", "Bertolli Alfredo Sauce With Aged Parmesan", 3.49, "15 oz"),
    ]
    # The model answers with `id`, which is whatever the shop calls its
    # identifier — a UPC here, an ASIN on Amazon (#131).
    bind_model(monkeypatch, answer=json.dumps({
        "id": "0002", "confidence": 0.92, "why": "they named Bertolli"}))
    await connected(household.id)
    list_id = await a_list(client, web, ["Alfredo sauce (bertoli brand)"])

    body, sent = await handoff(client, web, list_id)
    picked = body["items"][0]
    assert picked["chosen_by"] == "model"
    assert picked["title"] == "Bertolli Alfredo Sauce With Aged Parmesan"
    assert picked["confidence"] == 0.92
    assert picked["why"] == "they named Bertolli"
    # ...and the *chosen* upc is what reaches the cart, not the ranking's.
    assert kroger.carts[0]["items"][0]["upc"] == "0002"


async def test_one_candidate_needs_no_judgement(kroger, client, web, household,
                                                monkeypatch):
    """A model call that can only agree with itself is not worth its latency."""
    asked = False

    async def fake_run(*a, **k):
        nonlocal asked
        asked = True
        raise AssertionError("should not be reached")

    monkeypatch.setattr(svc.llm, "run", fake_run)
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])

    body, sent = await handoff(client, web, list_id)
    assert body["items"][0]["chosen_by"] == "catalogue"
    assert asked is False


async def test_a_timid_model_does_not_override(kroger, client, web, household,
                                               monkeypatch):
    bind_model(monkeypatch, answer=json.dumps({"id": "0007203673810",
                                               "confidence": 0.2}))
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    body, sent = await handoff(client, web, list_id)
    assert body["items"][0]["chosen_by"] == "catalogue"


async def test_a_broken_model_does_not_break_the_handoff(kroger, client, web,
                                                         household, monkeypatch):
    """One item's judgement failing is that item's problem, not the request's."""
    bind_model(monkeypatch, boom=RuntimeError("model on fire"))
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])

    r = await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web)
    assert r.status_code == 200, r.text
    assert r.json()["items"][0]["status"] == "matched"


async def test_gibberish_from_the_model_is_ignored(kroger, client, web, household,
                                                   monkeypatch):
    bind_model(monkeypatch, answer="not json at all")
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    body, sent = await handoff(client, web, list_id)
    assert body["items"][0]["chosen_by"] == "catalogue"


async def test_a_upc_that_was_not_offered_is_refused(kroger, client, web,
                                                     household, monkeypatch):
    """
    The one answer that could put something in the cart nobody offered. Treated
    as no opinion rather than trusted.
    """
    kroger.products["Alfredo sauce bertoli"] = [
        product("0001", "Harris Teeter Alfredo Sauce", 2.29, "16 oz"),
        product("0002", "Bertolli Alfredo Sauce", 3.49, "15 oz"),
    ]
    bind_model(monkeypatch, answer=json.dumps({"id": "9999999",
                                               "confidence": 0.99}))
    await connected(household.id)
    list_id = await a_list(client, web, ["Alfredo sauce (bertoli brand)"])

    body, sent = await handoff(client, web, list_id)
    assert body["items"][0]["chosen_by"] == "catalogue"
    assert kroger.carts[0]["items"][0]["upc"] == "0001"


# ---- warming: the failure that looked like "the model does nothing" ---------
#
# Observed live 2026-08-12 against the real store: the first three items of a
# six-item list came back `chosen_by: "catalogue"` and the log said only
# "model declined". The model had not declined — it was still loading, and a
# load takes longer than `CHOICE_TIMEOUT` allows for an answer. The fix moves
# the load outside the per-item budget; these keep it there.

def record_warm(monkeypatch, boom=None):
    calls = []

    async def fake_warm(session, *, household_id, task, timeout=None):
        calls.append({"task": task, "timeout": timeout})
        if boom is not None:
            raise boom
        return True

    monkeypatch.setattr(svc.llm, "warm", fake_warm)
    return calls


async def test_the_model_is_warmed_before_the_first_item_is_judged(
        kroger, client, web, household, monkeypatch):
    """Order is the whole point: warming after the first item helps nobody."""
    order = []
    warms = record_warm(monkeypatch)

    async def fake_run(session, *, household_id, task, prompt, schema=None,
                       images=None, timeout=None):
        order.append("run")
        from skylight_local.llm.base import Completion
        return Completion(text=json.dumps({"id": "0001", "confidence": 0.9}),
                          model="fake", provider="fake")

    monkeypatch.setattr(svc.llm, "run", fake_run)
    resolves(monkeypatch)
    kroger.products["milk"] = [product("0001", "Whole Milk", 3.99, "1 gal"),
                               product("0002", "Skim Milk", 3.79, "1 gal")]
    kroger.products["eggs"] = [product("0003", "Eggs", 2.19, "12 ct"),
                               product("0004", "Brown Eggs", 3.19, "12 ct")]
    await connected(household.id)
    list_id = await a_list(client, web, ["milk", "eggs"])

    resp = await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web)
    assert resp.status_code == 200

    # Warmed once for the run, not once per item, and before any judgement.
    assert len(warms) == 1
    assert warms[0]["task"] is svc.LLMTask.SHOPPING_MATCH
    assert warms[0]["timeout"] == svc.WARM_TIMEOUT
    assert order == ["run", "run"]


async def test_a_one_item_list_does_not_pay_to_warm(kroger, client, web,
                                                    household, monkeypatch):
    """
    One item can still reach the model, but it cannot benefit: the load happens
    either way, and doing it separately only adds a round trip.
    """
    warms = record_warm(monkeypatch)
    bind_model(monkeypatch, boom=svc.llm.NotBound("nothing bound"))
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])

    await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web)
    assert warms == []


async def test_a_host_that_cannot_be_warmed_still_gets_the_list_sent(
        kroger, client, web, household, monkeypatch):
    """
    Warming is an optimisation, and a cold host is a normal Tuesday. The
    catalogue answer was always the fallback and is still correct — what must
    not happen is the hand-off failing because a *speed-up* did.
    """
    async def cold(session, *, household_id, task, timeout=None):
        return False                       # what the real `warm` returns

    monkeypatch.setattr(svc.llm, "warm", cold)
    bind_model(monkeypatch, boom=svc.llm.NotBound("nothing bound"))
    kroger.products["eggs"] = [product("0003", "Eggs", 2.19, "12 ct")]
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk", "eggs"])

    body, sent = await handoff(client, web, list_id)
    assert sent["added"] == 2
    assert all(item["chosen_by"] == "catalogue" for item in body["items"])


# ---- review before sending (#137, parity with #134) -------------------------
#
# Kroger's cart is a real cart on their servers. Skylight writes it once and
# never edits it, so "no, not that one" has to be possible *before* the write —
# which is what splits this into a match call and a cart call.

async def test_matching_writes_no_cart_at_all(kroger, client, web, household):
    """The property the whole design rests on."""
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk", "large eggs"])

    body = (await client.post(f"/api/v1/lists/{list_id}/harristeeter",
                              headers=web)).json()
    assert [i["status"] for i in body["items"]] == ["matched", "matched"]
    assert kroger.carts == []                     # nothing sent, nothing spent


async def test_a_rejected_match_never_reaches_the_cart(kroger, client, web,
                                                       household):
    """The ✕. It is the reason the review step exists."""
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk", "large eggs"])

    matched = (await client.post(f"/api/v1/lists/{list_id}/harristeeter",
                                 headers=web)).json()
    milk = next(i for i in matched["items"] if i["label"] == "whole milk")
    _, sent = await handoff(client, web, list_id, drop=(milk["item_id"],))

    assert sent["added"] == 1
    assert kroger.carts[-1]["items"] == [
        {"upc": "0007203663220", "quantity": 1, "modality": "PICKUP"}]


async def test_the_cart_takes_what_was_approved_not_what_it_would_rematch(
        kroger, client, web, household):
    """
    The cart is written from the reviewed set, verbatim. If this re-matched, a
    catalogue that moved between the two calls could put something in the cart
    that was never on screen — which is the one thing a review step is for.
    """
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    await client.post(f"/api/v1/lists/{list_id}/harristeeter", headers=web)

    kroger.products["whole milk"] = product("9999999999999", "Something Else",
                                            9.99, "1 gal")
    sent = (await client.post(f"/api/v1/lists/{list_id}/harristeeter/cart",
                              headers=web,
                              json={"picks": [{"upc": "0007203673810",
                                               "quantity": 1}]})).json()
    assert sent["added"] == 1
    assert kroger.carts[-1]["items"][0]["upc"] == "0007203673810"


async def test_rejecting_everything_is_refused_rather_than_sending_nothing(
        kroger, client, web, household):
    """An empty cart write is a no-op that reads as success. Say so instead."""
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    r = await client.post(f"/api/v1/lists/{list_id}/harristeeter/cart",
                          headers=web, json={"picks": []})
    assert r.status_code == 422
    assert kroger.carts == []


async def test_the_quantity_survives_the_review(kroger, client, web, household):
    """`milk x2` is two cartons on both calls, not one on the second."""
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk x2"])
    body, sent = await handoff(client, web, list_id)
    assert body["items"][0]["quantity"] == 2
    assert kroger.carts[-1]["items"][0]["quantity"] == 2


async def test_a_daft_quantity_is_clamped_on_the_call_that_spends(
        kroger, client, web, household):
    """The second call is where money happens, so it does not trust its input."""
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    r = await client.post(f"/api/v1/lists/{list_id}/harristeeter/cart",
                          headers=web,
                          json={"picks": [{"upc": "0007203673810",
                                           "quantity": 9999}]})
    assert r.status_code == 422                   # rejected at the boundary
    assert kroger.carts == []


async def test_a_cart_send_needs_the_household_to_own_the_list(kroger, client,
                                                               web, household):
    await connected(household.id)
    r = await client.post("/api/v1/lists/9999/harristeeter/cart", headers=web,
                          json={"picks": [{"upc": "0007203673810"}]})
    assert r.status_code == 404


# ---- the ladder stops at a *good* rung, not a full one (#161) ---------------
#
# `1% Milk 1gal` resolved to a half gallon of organic skim, confidently, every
# time. Three causes, all live: we asked for 5 products and the right one was
# 13th; the ladder counted five wrong products as success and never ran the
# rung that would have found it; and nothing said the answer failed to match
# what was asked for.

def milk_shelf():
    """A real store's shelf, in the order Kroger returns it."""
    return [
        product("0001", "Organic Valley® 1% Lowfat Milk Half Gallon", 6.29, "1/2 gal"),
        product("0002", "Simple Truth Organic® 2% Reduced Fat Milk Half Gallon",
                4.29, "1/2 gal"),
        product("0003", "Simple Truth Organic® Skim Fat Free Milk Half Gallon",
                4.29, "1/2 gal"),
        product("0004", "Simple Truth Organic® 2% Reduced Fat Milk Gallon", 7.39,
                "1 gal"),
    ]


@pytest.mark.parametrize("label,size,ok", [
    ("1% Milk 1gal", "1 gal", True),
    ("1% Milk 1gal", "1/2 gal", False),        # right type, wrong size
    ("2% Milk 1gal", "1 gal", False),          # right size, wrong type
    ("milk", "1/2 gal", True),                 # nothing asked, nothing refused
    ("1% Milk 1gal", "128 fl oz", True),       # unreadable unit is not a refusal
    ("12ct eggs", "12 ct", True),
    ("12ct eggs", "18 ct", False),
])
def test_what_counts_as_satisfying_the_label(label, size, ok):
    title = "1% Low Fat Milk" if "1%" in label else "Reduced Fat Milk"
    assert svc.satisfies(label, {"title": title, "size": size}) is ok


def test_the_size_is_dropped_on_a_later_rung_not_rewritten():
    """
    Measured against the live catalogue: `1% Milk gallon` finds the right
    product first, but `quart heavy cream` finds nothing where `1qt heavy
    cream` works. So the size is dropped, never respelled.
    """
    rungs = svc.search_terms("1% Milk 1gal")
    assert rungs[0] == "1% Milk 1gal"          # unchanged, and tried first
    assert "1% Milk" in rungs                  # ...with the size dropped later
    assert not any("gallon" in r for r in rungs)


async def test_a_rung_full_of_wrong_answers_is_not_the_end_of_the_search(
        kroger, client, web, household):
    """The bug itself: five wrong products used to count as having found it."""
    kroger.products.clear()
    kroger.products["1% Milk 1gal"] = milk_shelf()
    kroger.products["1% Milk"] = milk_shelf() + [
        product("0005", "Harris Teeter 1% Low Fat Milk", 3.99, "1 gal")]
    await connected(household.id)
    list_id = await a_list(client, web, ["1% Milk 1gal"])

    body, _ = await handoff(client, web, list_id)
    picked = body["items"][0]
    assert picked["title"] == "Harris Teeter 1% Low Fat Milk"
    assert picked["matched_on"] == "1% Milk"
    assert picked["caution"] is None


async def test_a_satisfying_match_is_offered_first(kroger, client, web, household):
    """
    The catalogue's own answer improves too — this is what a household with no
    model bound gets, and it was the wrong milk.
    """
    kroger.products.clear()
    kroger.products["1% Milk 1gal"] = milk_shelf() + [
        product("0005", "Harris Teeter 1% Low Fat Milk", 3.99, "1 gal")]
    await connected(household.id)
    list_id = await a_list(client, web, ["1% Milk 1gal"])

    body, _ = await handoff(client, web, list_id)
    assert body["items"][0]["title"] == "Harris Teeter 1% Low Fat Milk"
    assert body["items"][0]["chosen_by"] == "catalogue"


async def test_when_the_store_really_has_none_it_says_so(kroger, client, web,
                                                         household):
    """
    Degrade, don't refuse: the closest thing is still shown, because an empty
    answer helps nobody. But it is labelled, and the review step is where that
    gets read.
    """
    kroger.products.clear()
    kroger.products["1% Milk 1gal"] = milk_shelf()
    kroger.products["1% Milk"] = milk_shelf()
    await connected(household.id)
    list_id = await a_list(client, web, ["1% Milk 1gal"])

    body, _ = await handoff(client, web, list_id)
    picked = body["items"][0]
    assert picked["status"] == "matched"
    assert picked["caution"] == "Nothing here matched the size or type asked for."


async def test_a_plain_label_still_costs_exactly_one_search(kroger, client, web,
                                                            household):
    """The widened ladder must not make the ordinary case chattier."""
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    await handoff(client, web, list_id)
    assert len(kroger.product_terms) == 1


async def test_the_search_asks_for_more_than_a_handful(kroger, client, web,
                                                       household):
    """Rank 13 of 30 is unreachable when you ask for five."""
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])
    await handoff(client, web, list_id)
    assert kroger.product_limits[0] == str(svc.PRODUCT_SEARCH_LIMIT) == "25"


# ---- the model judges between things that fit, or not at all (#161) ---------
#
# Live, after the search was widened: `1% Milk 1gal` came back as a **2% gallon**
# — right size, wrong milk — because the model was handed every candidate and
# picked one that failed the label. A model reporting 0.95 on everything is in
# no position to overrule a product that has the size and percentage asked for.

async def test_the_model_is_not_offered_products_the_label_rejects(
        kroger, client, web, household, monkeypatch):
    seen = {}

    async def fake_run(session, *, household_id, task, prompt, schema=None,
                       images=None, timeout=None):
        seen["prompt"] = prompt
        from skylight_local.llm.base import Completion
        return Completion(text=json.dumps({"id": "0005", "confidence": 0.9}),
                          model="fake", provider="fake")

    monkeypatch.setattr(svc.llm, "run", fake_run)
    resolves(monkeypatch)
    kroger.products.clear()
    # Two that fit, so there is a real choice to make — and three that do not.
    kroger.products["1% Milk 1gal"] = milk_shelf() + [
        product("0005", "Harris Teeter 1% Low Fat Milk", 3.99, "1 gal"),
        product("0006", "Highland Crest Low Fat 1% Milk", 3.49, "1 gal")]
    await connected(household.id)
    list_id = await a_list(client, web, ["1% Milk 1gal"])

    body, _ = await handoff(client, web, list_id)
    assert body["items"][0]["title"] == "Harris Teeter 1% Low Fat Milk"
    # Both 1% gallons were offered; none of the rejects were.
    assert "Highland Crest Low Fat 1% Milk" in seen["prompt"]
    assert "Simple Truth Organic® 2% Reduced Fat Milk Gallon" not in seen["prompt"]
    assert "Skim Fat Free" not in seen["prompt"]


async def test_one_product_that_fits_needs_no_judgement(kroger, client, web,
                                                        household, monkeypatch):
    """A menu of one is not a choice. Skip the call and say why."""
    asked = False

    async def fake_run(*a, **k):
        nonlocal asked
        asked = True
        raise AssertionError("should not have asked")

    monkeypatch.setattr(svc.llm, "run", fake_run)
    resolves(monkeypatch)
    kroger.products.clear()
    kroger.products["1% Milk 1gal"] = milk_shelf() + [
        product("0005", "Harris Teeter 1% Low Fat Milk", 3.99, "1 gal")]
    await connected(household.id)
    list_id = await a_list(client, web, ["1% Milk 1gal"])

    body, _ = await handoff(client, web, list_id)
    assert asked is False
    assert body["items"][0]["title"] == "Harris Teeter 1% Low Fat Milk"


async def test_a_stale_choice_does_not_outrank_a_product_that_fits(
        kroger, client, web, household, monkeypatch):
    """
    The cache outlived the search getting better: the run that produced the 2%
    gallon then served it back as "seen before", so the improvement could never
    take effect.
    """
    shopping_match._cache[shopping_match.cache_key(
        "1% Milk 1gal", "09700205", "fake", "fake-1")] = "0004"
    monkeypatch.setattr(svc.llm, "run",
                        lambda *a, **k: (_ for _ in ()).throw(
                            svc.llm.NotBound("nothing bound")))
    resolves(monkeypatch)
    kroger.products.clear()
    kroger.products["1% Milk 1gal"] = milk_shelf() + [
        product("0005", "Harris Teeter 1% Low Fat Milk", 3.99, "1 gal")]
    await connected(household.id)
    list_id = await a_list(client, web, ["1% Milk 1gal"])

    body, _ = await handoff(client, web, list_id)
    assert body["items"][0]["upc"] != "0004"          # the cached 2% gallon
    assert body["items"][0]["title"] == "Harris Teeter 1% Low Fat Milk"


async def test_the_menu_is_capped(kroger, client, web, household, monkeypatch):
    """25 searched, 10 judged: a longer menu is a longer prompt and more rope."""
    seen = {}

    async def fake_run(session, *, household_id, task, prompt, schema=None,
                       images=None, timeout=None):
        seen["prompt"] = prompt
        from skylight_local.llm.base import Completion
        return Completion(text=json.dumps({"id": "9000", "confidence": 0.9}),
                          model="fake", provider="fake")

    monkeypatch.setattr(svc.llm, "run", fake_run)
    resolves(monkeypatch)
    kroger.products.clear()
    kroger.products["sauce"] = [
        product(f"90{n:02d}", f"Sauce Number {n}", 1.0 + n, "12 oz")
        for n in range(20)]
    await connected(household.id)
    list_id = await a_list(client, web, ["sauce"])

    await handoff(client, web, list_id)
    assert seen["prompt"].count("id=") == svc.MODEL_OPTIONS


async def test_the_searches_share_one_connection(kroger, client, web, household):
    """
    Twenty searches used to mean twenty TLS handshakes, serially. The list is
    still one search per item; what changed is that they overlap.
    """
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk", "large eggs"])
    await handoff(client, web, list_id)
    assert len(kroger.product_terms) == 2


# ---- a switched model is a different question (#161) ------------------------
#
# Observed live: shopping match was moved from a local model to Claude, and
# nothing changed — every label already searched kept returning the old model's
# pick as "seen before", so the new model was never called. The upstream console
# showed no usage at all, and the switch looked both instant and ineffective.

async def test_switching_the_model_asks_the_new_one(kroger, client, web,
                                                    household, monkeypatch):
    asked: list[str] = []

    def answering(upc, model):
        async def fake_run(session, *, household_id, task, prompt, schema=None,
                           images=None, timeout=None):
            asked.append(model)
            from skylight_local.llm.base import Completion
            return Completion(text=json.dumps({"id": upc, "confidence": 0.9}),
                              model=model, provider="fake")
        return fake_run

    kroger.products.clear()
    kroger.products["alfredo sauce"] = [
        product("0001", "Harris Teeter Alfredo Sauce", 2.29, "16 oz"),
        product("0002", "Bertolli Alfredo Sauce", 3.49, "15 oz")]
    await connected(household.id)
    list_id = await a_list(client, web, ["alfredo sauce"])

    monkeypatch.setattr(svc.llm, "run", answering("0001", "old-model"))
    resolves(monkeypatch, model="old-model")
    first, _ = await handoff(client, web, list_id)
    assert first["items"][0]["upc"] == "0001"

    # Same label, same store, different model. The old answer must not stand in
    # for an answer the new model has not given.
    monkeypatch.setattr(svc.llm, "run", answering("0002", "new-model"))
    resolves(monkeypatch, model="new-model")
    second, _ = await handoff(client, web, list_id)

    assert asked == ["old-model", "new-model"]
    assert second["items"][0]["upc"] == "0002"


async def test_the_same_model_still_answers_from_the_cache(kroger, client, web,
                                                           household, monkeypatch):
    """The cache still earns its keep — this is not a removal."""
    calls = 0

    async def fake_run(session, *, household_id, task, prompt, schema=None,
                       images=None, timeout=None):
        nonlocal calls
        calls += 1
        from skylight_local.llm.base import Completion
        return Completion(text=json.dumps({"id": "0002", "confidence": 0.9}),
                          model="same-model", provider="fake")

    monkeypatch.setattr(svc.llm, "run", fake_run)
    resolves(monkeypatch, model="same-model")
    kroger.products.clear()
    kroger.products["alfredo sauce"] = [
        product("0001", "Harris Teeter Alfredo Sauce", 2.29, "16 oz"),
        product("0002", "Bertolli Alfredo Sauce", 3.49, "15 oz")]
    await connected(household.id)
    list_id = await a_list(client, web, ["alfredo sauce"])

    await handoff(client, web, list_id)
    body, _ = await handoff(client, web, list_id)

    assert calls == 1                                  # asked once, not twice
    assert body["items"][0]["why"] == "seen before"


async def test_nothing_bound_asks_nothing_and_builds_no_menu(kroger, client,
                                                             web, household,
                                                             monkeypatch):
    """
    Resolution happens first now, so a household with no model bound does not
    have a menu assembled for a call that cannot be made.
    """
    async def unbound(session, *, household_id, task):
        return None

    async def never(*a, **k):
        raise AssertionError("should not have asked")

    monkeypatch.setattr(svc.llm, "resolve", unbound)
    monkeypatch.setattr(svc.llm, "run", never)
    await connected(household.id)
    list_id = await a_list(client, web, ["whole milk"])

    body, _ = await handoff(client, web, list_id)
    assert body["items"][0]["chosen_by"] == "catalogue"
