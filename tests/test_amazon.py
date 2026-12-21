"""
Amazon hand-off: parsing, URL assembly, and the two endpoints.

No network. Search parsing is a pure function over HTML, so the real markup
lives in `fixtures/amazon_search_whole_milk.html` (trimmed from a live fetch on
2026-08-11) and the awkward cases are synthetic strings — the rule
`test_recipe_import.py` already follows.

The fetch path *is* covered, via `httpx.MockTransport`: the interesting
behaviour is what we do with a 503 or a bot wall, and monkeypatching
`_search_one` would test none of it.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from skylight_local.config import settings
from skylight_local.services import amazon

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def result_div(asin: str, title: str, *, sponsored: bool = False,
               price: str = "$1.00") -> str:
    classes = "s-result-item s-asin" + (" AdHolder" if sponsored else "")
    return (f'<div data-asin="{asin}" data-component-type="s-search-result" '
            f'class="{classes}"><div><h2><span>{title}</span></h2>'
            f'<span class="a-offscreen">{price}</span></div></div>')


def page(*divs: str) -> str:
    return f'<html><body><div class="s-main-slot">{"".join(divs)}</div></body></html>'


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------

def test_parses_real_search_markup():
    products = amazon.parse_search_results(fixture("amazon_search_whole_milk.html"))
    assert len(products) == 3
    first = products[0]
    assert first.asin == "B07YSWTL27"
    assert "Whole Milk" in first.title
    assert first.price == "$3.46"
    assert first.sponsored is False


def test_sponsored_results_are_marked_and_skipped():
    products = amazon.parse_search_results(page(
        result_div("B000000001", "Sponsored Milk", sponsored=True),
        result_div("B000000002", "Actual Milk"),
    ))
    assert [p.sponsored for p in products] == [True, False]
    assert amazon.pick_product(products).asin == "B000000002"


def test_a_sponsored_result_is_better_than_nothing():
    products = amazon.parse_search_results(
        page(result_div("B000000001", "Sponsored Milk", sponsored=True)))
    assert amazon.pick_product(products).asin == "B000000001"


def test_no_results_yields_nothing_rather_than_raising():
    assert amazon.parse_search_results("<html><body>no results</body></html>") == []
    assert amazon.pick_product([]) is None


def test_layout_rows_without_a_real_asin_are_ignored():
    """`data-asin=""` is common on spacer rows and must not become a product."""
    assert amazon.parse_search_results(page(
        '<div data-asin="" data-component-type="s-search-result"><h2>x</h2></div>',
        result_div("B000000003", "Real"),
    )) == amazon.parse_search_results(page(result_div("B000000003", "Real")))


@pytest.mark.parametrize("body", [
    "Enter the characters you see below",
    "To discuss automated access to Amazon data please contact",
])
def test_bot_walls_are_recognised(body):
    assert amazon.looks_blocked(f"<html><body>{body}</body></html>")


def test_a_normal_page_is_not_a_bot_wall():
    assert not amazon.looks_blocked(fixture("amazon_search_whole_milk.html"))


# ---------------------------------------------------------------------------
# URL assembly
# ---------------------------------------------------------------------------

def test_cart_url_numbers_items_from_one():
    url = amazon.add_to_cart_url([("B00000000A", 1), ("B00000000B", 2)])
    assert "ASIN.1=B00000000A" in url and "Quantity.1=1" in url
    assert "ASIN.2=B00000000B" in url and "Quantity.2=2" in url
    assert url.startswith("https://www.amazon.com/associates/addtocart?")


def test_every_cart_url_carries_an_associate_tag(monkeypatch):
    """
    #133: without a tag the endpoint answers 200, redirects exactly as it does
    with one, and adds nothing. A tagless URL is not a degraded cart — it is a
    dead link that looks healthy, so there is no configuration that may produce
    one.
    """
    monkeypatch.setattr(settings, "amazon_associate_tag", "")
    assert "AssociateTag=" in amazon.add_to_cart_url([("B00000000A", 1)])

    monkeypatch.setattr(settings, "amazon_associate_tag", "   ")
    assert f"AssociateTag={amazon.DEFAULT_ASSOCIATE_TAG}" in \
        amazon.add_to_cart_url([("B00000000A", 1)])


def test_a_configured_tag_wins(monkeypatch):
    monkeypatch.setattr(settings, "amazon_associate_tag", "mytag-20")
    url = amazon.add_to_cart_url([("B00000000A", 1)])
    assert "AssociateTag=mytag-20" in url
    assert amazon.DEFAULT_ASSOCIATE_TAG not in url


def test_long_lists_spill_into_a_second_url_rather_than_truncating():
    products = [(f"B{n:09d}", 1) for n in range(120)]
    urls = amazon.cart_urls(products)
    assert len(urls) > 1
    assert all(len(u) <= amazon.MAX_URL_LENGTH for u in urls)
    # Every ASIN survives the split — the point of splitting.
    joined = "".join(urls)
    assert all(asin in joined for asin, _ in products)


def test_empty_list_has_no_cart_url():
    assert amazon.cart_urls([]) == []


def test_wishlist_fallback_takes_free_text():
    url = amazon.wishlist_add_url("2 lb carrots")
    assert url.startswith("https://www.amazon.com/wishlist/add?")
    assert "t=2+lb+carrots" in url


def test_marketplace_is_configurable(monkeypatch):
    monkeypatch.setattr(settings, "amazon_marketplace", "www.amazon.co.uk")
    assert amazon.search_url("milk").startswith("https://www.amazon.co.uk/s?")
    assert "www.amazon.co.uk" in amazon.add_to_cart_url([("B00000000A", 1)])


# ---------------------------------------------------------------------------
# resolve() — the fetch path, against a mock transport
# ---------------------------------------------------------------------------

def install_transport(monkeypatch, handler):
    """
    Point `resolve`'s client at `handler` instead of the internet.

    `real` is captured before patching on purpose: `amazon.httpx` *is* the httpx
    module, so setting the attribute rebinds it for everyone, and a factory that
    called `httpx.AsyncClient` would call itself until the stack ran out.
    """
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(amazon.httpx, "AsyncClient", factory)


async def test_resolve_builds_a_cart_from_what_matched(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if "milk" in request.url.params.get("k", ""):
            return httpx.Response(200, text=page(result_div("B00000MILK", "Milk")))
        return httpx.Response(200, text=page())          # nothing for the other

    install_transport(monkeypatch, handler)
    handoff = await amazon.resolve([(1, "milk"), (2, "unobtainium")])

    assert handoff.matched == 1 and handoff.unmatched == 1
    assert len(handoff.cart_urls) == 1
    assert "ASIN.1=B00000MILK" in handoff.cart_urls[0]

    by_id = {o.item_id: o for o in handoff.items}
    assert by_id[1].status == "matched" and by_id[1].asin == "B00000MILK"
    # The unmatched item is still actionable, which is the whole design.
    assert by_id[2].status == "no_match"
    assert by_id[2].add_url and "unobtainium" in by_id[2].add_url


async def test_a_bot_wall_is_reported_as_blocked_not_as_no_match(monkeypatch):
    install_transport(monkeypatch, lambda request: httpx.Response(
        503, text="<html>Enter the characters you see below</html>"))
    handoff = await amazon.resolve([(1, "milk")])
    assert handoff.items[0].status == "blocked"
    assert handoff.cart_urls == []
    assert handoff.items[0].add_url


async def test_a_transport_error_still_yields_a_link(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("boom")
    install_transport(monkeypatch, handler)
    handoff = await amazon.resolve([(1, "milk")])
    assert handoff.items[0].status == "error"
    assert handoff.items[0].add_url


async def test_search_can_be_turned_off_without_losing_the_feature(monkeypatch):
    monkeypatch.setattr(settings, "amazon_search_enabled", False)
    # No transport installed: this must not make a request at all.
    handoff = await amazon.resolve([(1, "milk"), (2, "eggs")])
    assert handoff.search_enabled is False
    assert handoff.cart_urls == []
    assert [o.status for o in handoff.items] == ["blocked", "blocked"]
    assert all(o.add_url for o in handoff.items)


async def test_an_empty_list_makes_no_requests(monkeypatch):
    assert (await amazon.resolve([])).items == []


def test_the_configured_user_agent_is_sent(monkeypatch):
    monkeypatch.setattr(settings, "amazon_user_agent", "test-agent/9")
    assert amazon._headers()["User-Agent"] == "test-agent/9"


# ---------------------------------------------------------------------------
# endpoints
# ---------------------------------------------------------------------------

async def make_list(client, headers, label="Groceries", items=(("milk", "pending"),)):
    r = await client.post("/api/v1/lists", json={"label": label}, headers=headers)
    assert r.status_code == 201, r.text
    list_id = r.json()["id"]
    for item_label, status in items:
        r = await client.post(f"/api/v1/lists/{list_id}/items",
                              json={"label": item_label}, headers=headers)
        assert r.status_code == 201, r.text
        if status == "completed":
            item_id = r.json()["id"]
            r = await client.patch(f"/api/v1/lists/items/{item_id}",
                                   json={"status": "completed"}, headers=headers)
            assert r.status_code == 200, r.text
    return list_id


async def test_web_api_returns_a_cart_url(client, web, monkeypatch):
    install_transport(monkeypatch, lambda request: httpx.Response(
        200, text=page(result_div("B00000MILK", "Milk"))))
    list_id = await make_list(client, web)

    r = await client.post(f"/api/v1/lists/{list_id}/amazon", headers=web)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["list_id"] == list_id
    assert body["matched"] == 1 and body["unmatched"] == 0
    assert "ASIN.1=B00000MILK" in body["cart_urls"][0]
    assert body["items"][0]["label"] == "milk"


async def test_completed_items_are_not_re_bought(client, web, monkeypatch):
    install_transport(monkeypatch, lambda request: httpx.Response(
        200, text=page(result_div("B00000MILK", "Milk"))))
    list_id = await make_list(client, web, items=(("milk", "pending"),
                                                 ("bread", "completed")))
    body = (await client.post(f"/api/v1/lists/{list_id}/amazon", headers=web)).json()
    assert [i["label"] for i in body["items"]] == ["milk"]


async def test_web_api_requires_auth(client):
    assert (await client.post("/api/v1/lists/1/amazon")).status_code == 401


async def test_another_households_list_is_a_404(client, web, monkeypatch):
    """Ownership is checked before anything reaches Amazon."""
    called = []
    install_transport(monkeypatch, lambda request: called.append(request) or
                      httpx.Response(200, text=page()))
    r = await client.post("/api/v1/lists/99999/amazon", headers=web)
    assert r.status_code == 404
    assert called == []


async def test_hq_endpoint_answers_the_device(client, bound, monkeypatch):
    install_transport(monkeypatch, lambda request: httpx.Response(
        200, text=page(result_div("B00000MILK", "Milk"))))
    name, _token, hdr = bound

    r = await client.post(f"/hq/frames/{name}/lists", data={"label": "Groceries"},
                          headers=hdr)
    assert r.status_code in (200, 201), r.text
    list_id = r.json()["data"]["id"]
    r = await client.post(f"/hq/frames/{name}/lists/{list_id}/list_items",
                          data={"label": "milk"}, headers=hdr)
    assert r.status_code in (200, 201), r.text

    r = await client.post(f"/hq/frames/{name}/lists/{list_id}/amazon", headers=hdr)
    assert r.status_code == 200, r.text
    meta = r.json()["meta"]
    assert meta["matched"] == 1
    assert "ASIN.1=B00000MILK" in meta["cart_urls"][0]


# ---------------------------------------------------------------------------
# reconciliation: rejecting a match (#134) and ticking off what was bought (#135)
# ---------------------------------------------------------------------------

async def test_cart_can_be_rebuilt_without_a_rejected_asin(client, web):
    """
    #134: the ✕ must take the ASIN out of the cart link.

    Rebuilt server-side so the associate tag, the numbering and the length
    splitting have one implementation rather than a second one in TypeScript.
    """
    list_id = await make_list(client, web)
    r = await client.post(f"/api/v1/lists/{list_id}/amazon/cart",
                          json={"asins": ["B00000MILK", "B0000BREAD"]}, headers=web)
    assert r.status_code == 200, r.text
    url = r.json()["cart_urls"][0]
    assert "ASIN.1=B00000MILK" in url and "ASIN.2=B0000BREAD" in url

    r = await client.post(f"/api/v1/lists/{list_id}/amazon/cart",
                          json={"asins": ["B0000BREAD"]}, headers=web)
    url = r.json()["cart_urls"][0]
    assert "B00000MILK" not in url
    # Renumbered from one, not left as ASIN.2 with a hole in front of it.
    assert "ASIN.1=B0000BREAD" in url


async def test_rebuilt_cart_still_carries_the_associate_tag(client, web):
    """The #133 failure must not sneak back in through the rebuild path."""
    list_id = await make_list(client, web)
    r = await client.post(f"/api/v1/lists/{list_id}/amazon/cart",
                          json={"asins": ["B00000MILK"]}, headers=web)
    assert "AssociateTag=" in r.json()["cart_urls"][0]


async def test_rejecting_everything_leaves_no_cart_url(client, web):
    list_id = await make_list(client, web)
    r = await client.post(f"/api/v1/lists/{list_id}/amazon/cart",
                          json={"asins": []}, headers=web)
    assert r.json()["cart_urls"] == []


async def test_cart_rebuild_refuses_junk(client, web):
    list_id = await make_list(client, web)
    r = await client.post(f"/api/v1/lists/{list_id}/amazon/cart",
                          json={"asins": ["not-an-asin"]}, headers=web)
    assert r.status_code == 422


async def test_cart_rebuild_is_ownership_checked(client, web):
    r = await client.post("/api/v1/lists/99999/amazon/cart",
                          json={"asins": ["B00000MILK"]}, headers=web)
    assert r.status_code == 404


async def test_bought_ticks_off_only_what_was_bought(client, web):
    """
    #135, and the reason it exists: nineteen of twenty bought, and the one that
    got away must survive. A "check everything off" that buries it is the bug.
    """
    list_id = await make_list(client, web, items=tuple(
        (f"item {n}", "pending") for n in range(20)))
    items = (await client.get(f"/api/v1/lists/{list_id}", headers=web)).json()["items"]
    bought = [i["id"] for i in items[:19]]
    survivor = items[19]["id"]

    r = await client.post("/api/v1/lists/items/bulk_status",
                          json={"item_ids": bought, "status": "completed"},
                          headers=web)
    assert r.status_code == 200, r.text
    assert len(r.json()) == 19

    after = {i["id"]: i["status"]
             for i in (await client.get(f"/api/v1/lists/{list_id}",
                                        headers=web)).json()["items"]}
    assert all(after[i] == "completed" for i in bought)
    assert after[survivor] == "pending"


async def test_bulk_status_is_all_or_nothing(client, web):
    """A foreign id must not leave half the list ticked off."""
    list_id = await make_list(client, web, items=(("milk", "pending"),
                                                 ("bread", "pending")))
    items = (await client.get(f"/api/v1/lists/{list_id}", headers=web)).json()["items"]
    ids = [i["id"] for i in items]

    r = await client.post("/api/v1/lists/items/bulk_status",
                          json={"item_ids": ids + [99999], "status": "completed"},
                          headers=web)
    assert r.status_code == 404

    after = (await client.get(f"/api/v1/lists/{list_id}", headers=web)).json()["items"]
    assert [i["status"] for i in after] == ["pending", "pending"]


async def test_bulk_status_rejects_a_status_that_is_not_one(client, web):
    list_id = await make_list(client, web)
    items = (await client.get(f"/api/v1/lists/{list_id}", headers=web)).json()["items"]
    r = await client.post("/api/v1/lists/items/bulk_status",
                          json={"item_ids": [items[0]["id"]], "status": "bought"},
                          headers=web)
    assert r.status_code == 422


async def test_bulk_status_requires_auth(client):
    r = await client.post("/api/v1/lists/items/bulk_status",
                          json={"item_ids": [1], "status": "completed"})
    assert r.status_code == 401


async def test_an_item_can_be_floated_to_the_top(client, web):
    """
    #134's other half: a rejected match goes to the top of the list, so the
    thing still to deal with is the first thing you see.
    """
    list_id = await make_list(client, web, items=(("milk", "pending"),
                                                 ("bread", "pending"),
                                                 ("eggs", "pending")))
    items = (await client.get(f"/api/v1/lists/{list_id}", headers=web)).json()["items"]
    last = items[-1]["id"]

    r = await client.post(f"/api/v1/lists/items/{last}/move",
                          json={"after_item_id": None}, headers=web)
    assert r.status_code == 200, r.text

    after = (await client.get(f"/api/v1/lists/{list_id}", headers=web)).json()["items"]
    assert after[0]["id"] == last
    assert after[0]["status"] == "pending", "floating an item must not buy it"


async def test_the_batch_is_capped(client, web, monkeypatch):
    monkeypatch.setattr(settings, "amazon_max_items", 3)
    install_transport(monkeypatch, lambda request: httpx.Response(
        200, text=page(result_div("B00000MILK", "Milk"))))
    list_id = await make_list(client, web,
                              items=tuple((f"item {n}", "pending") for n in range(10)))
    body = (await client.post(f"/api/v1/lists/{list_id}/amazon", headers=web)).json()
    assert len(body["items"]) == 3


def _serve(monkeypatch, html: str) -> None:
    """Every search returns this page. See `install_transport`."""
    install_transport(monkeypatch,
                      lambda request: httpx.Response(200, text=html))


# ---- the model chooses which ASIN (#131) ------------------------------------
#
# Amazon has no catalogue API, so resolution is a search-page scrape and the
# ranking is a guess. Picking *which* result is right is the judgement this
# task exists for — and the same judgement Harris Teeter makes, which is why it
# lives in `services/shopping_match.py` and this is one of its two callers.

def bind(monkeypatch, answer=None, model="fake-1"):
    async def fake_run(session, *, household_id, task, prompt, schema=None,
                       images=None, timeout=None):
        fake_run.prompt = prompt
        from skylight_local.llm.base import Completion
        return Completion(text=answer, model=model, provider="fake")

    async def fake_resolve(session, *, household_id, task):
        from skylight_local.llm.base import Credential
        from skylight_local.services import llm as llm_service
        return llm_service.Bound(task=task, provider_name="fake", model=model,
                                 provider=object(), credential=Credential())

    from skylight_local.services import llm as llm_service
    monkeypatch.setattr(llm_service, "run", fake_run)
    monkeypatch.setattr(llm_service, "resolve", fake_resolve)
    return fake_run


def two_results() -> str:
    """A search page with a sponsored hit, a poor organic hit, and a good one."""
    return """
    <div data-component-type="s-search-result" data-asin="B0SPONSORED">
      <span>Sponsored</span><h2><span>Crayola Marker Multipack, 120 count</span></h2>
      <span class="a-price"><span class="a-offscreen">$39.99</span></span>
    </div>
    <div data-component-type="s-search-result" data-asin="B0AAAAAAAA">
      <h2><span>Dry Erase Markers, 4 count</span></h2>
      <span class="a-price"><span class="a-offscreen">$5.99</span></span>
    </div>
    <div data-component-type="s-search-result" data-asin="B0BBBBBBBB">
      <h2><span>Colored Markers, 10 count</span></h2>
      <span class="a-price"><span class="a-offscreen">$8.49</span></span>
    </div>
    """


async def test_the_model_overrides_the_pages_first_organic_hit(monkeypatch,
                                                               app, household):
    """The case this exists for: the ranking's first hit is the wrong marker."""
    from skylight_local.db import sessionmaker

    fake = bind(monkeypatch, answer=json.dumps(
        {"id": "B0BBBBBBBB", "confidence": 0.9, "why": "they asked for 10"}))
    _serve(monkeypatch, two_results())

    async with sessionmaker()() as session:
        handoff = await amazon.resolve([(1, "pack of 10 colored markers")],
                                       session, household.id)

    item = handoff.items[0]
    assert item.asin == "B0BBBBBBBB"
    assert item.chosen_by == "model"
    assert item.confidence == 0.9
    assert item.why == "they asked for 10"
    # ...and the cart carries the chosen one, not the ranking's.
    assert "B0BBBBBBBB" in handoff.cart_urls[0]


async def test_sponsored_results_are_not_put_in_front_of_the_model(
        monkeypatch, app, household):
    """
    `pick_product` avoids sponsored hits because they are the ones least likely
    to be what somebody meant. Offering them here would let the model
    reintroduce exactly what that rule keeps out.
    """
    from skylight_local.db import sessionmaker

    fake = bind(monkeypatch, answer=json.dumps(
        {"id": "B0BBBBBBBB", "confidence": 0.9, "why": "count matches"}))
    _serve(monkeypatch, two_results())

    async with sessionmaker()() as session:
        await amazon.resolve([(1, "colored markers")], session, household.id)

    assert "B0SPONSORED" not in fake.prompt
    assert "B0AAAAAAAA" in fake.prompt


async def test_the_add_link_follows_the_choice(monkeypatch, app, household):
    """Otherwise "add just this one" adds the product the model rejected."""
    from skylight_local.db import sessionmaker

    bind(monkeypatch, answer=json.dumps(
        {"id": "B0BBBBBBBB", "confidence": 0.9, "why": "count matches"}))
    _serve(monkeypatch, two_results())

    async with sessionmaker()() as session:
        handoff = await amazon.resolve([(1, "colored markers")], session,
                                       household.id)
    assert "B0BBBBBBBB" in (handoff.items[0].add_url or "")


async def test_no_model_leaves_the_ranking_alone(monkeypatch, app, household):
    """Degrade, never guess: with nothing bound this is exactly as it was."""
    from skylight_local.db import sessionmaker
    from skylight_local.services import llm as llm_service

    async def unbound(session, *, household_id, task):
        return None

    monkeypatch.setattr(llm_service, "resolve", unbound)
    _serve(monkeypatch, two_results())

    async with sessionmaker()() as session:
        handoff = await amazon.resolve([(1, "colored markers")], session,
                                       household.id)

    item = handoff.items[0]
    assert item.asin == "B0AAAAAAAA"          # the first organic hit
    assert item.chosen_by == "search"


async def test_a_model_that_fails_does_not_fail_the_cart(monkeypatch, app,
                                                         household):
    """One slow or broken match must not hold up the hand-off (#131)."""
    from skylight_local.db import sessionmaker
    from skylight_local.services import llm as llm_service

    bind(monkeypatch, answer="not json at all")
    _serve(monkeypatch, two_results())

    async with sessionmaker()() as session:
        handoff = await amazon.resolve([(1, "colored markers")], session,
                                       household.id)

    assert handoff.items[0].status == "matched"
    assert handoff.items[0].chosen_by == "search"
    assert handoff.cart_urls


async def test_without_a_session_nothing_is_judged(monkeypatch, app):
    """The pure `resolve` still exists, and still needs no database."""
    _serve(monkeypatch, two_results())
    handoff = await amazon.resolve([(1, "colored markers")])
    assert handoff.items[0].chosen_by == "search"
