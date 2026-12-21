"""
Turn a list into an Amazon cart, without holding a single Amazon credential.

## Why this shape

There is no API for this. Verified 2026-08-11, not assumed:

* **PA-API 5.0 answers 403.** *"Product Advertising API is deprecated. Please
  migrate to Creators API using the migration guide."* Its successor, the
  Creators API, is gated on an Associates account with qualifying referred
  sales, which a household calendar will never have.
* **Nothing on any Amazon surface writes a wish list**, and nothing creates one.
  SP-API is seller-side. Alexa's List Management API was discontinued
  2024-07-01. Alexa Shopping Actions can add to an existing `WISHLIST` but is a
  developer preview behind a business representative.

What *does* exist is the Associates add-to-cart form, which takes an arbitrary
number of items in one GET and is very much alive:

    https://www.amazon.com/gp/aws/cart/add.html?ASIN.1=..&Quantity.1=1
      -> 302 https://www.amazon.com/associates/addtocart?ASIN.1=..&Quantity.1=1
      -> sign-in (openid.assoc_handle=amzn_associates_add_to_cart_us), then the cart

So the write is a **URL the household opens**, on a phone where they are already
signed in, and this module never authenticates as anybody. That inverts the risk
of the obvious design: we store no cookies, hold no session, and cannot get an
account locked. The worst a bug here can do is fail to find a product.

`AssociateTag` is **required**, and is always sent. Without it the endpoint
returns 200, completes that entire redirect chain, and adds nothing — verified
by clicking the two otherwise-identical URLs (#133). An earlier version of this
module read that redirect as proof the tag was optional; it was proof of
routing, and routing is not effect. The tag is not validated against a real
Associates account, so an invented one works.

## What is left for us

ASINs. `"2 lb carrots"` has to become `B0…`, and with no catalogue API the only
source is Amazon's own search page, read unauthenticated. That is the one part
of this that can rot, which is why every function that parses HTML is pure and
tested against saved fixtures, and why an unresolved item degrades to a per-item
link rather than failing the request.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from typing import Iterable, Optional
from urllib.parse import quote, urlencode

import httpx

from ..config import settings
from . import shopping_match

log = logging.getLogger("skylight_local")

#: Amazon's own id format: ten characters, digits and capitals. Anchored,
#: because `data-asin=""` is common on layout rows and must not match.
ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")

#: Last-resort tag, so a blank setting cannot produce a silently-dead cart URL.
#: See `config.amazon_associate_tag` for why an arbitrary string is legitimate.
DEFAULT_ASSOCIATE_TAG = "skylightlocal-20"

#: Browsers accept far more, but intermediaries and Amazon itself get unhappy
#: well before that, and a truncated cart URL loses the tail of your shopping
#: silently. Items beyond this spill into a second URL.
MAX_URL_LENGTH = 2000

#: Each item costs one search request. A list longer than this is not a shopping
#: list, and we would rather refuse than spend two minutes hammering Amazon.
DEFAULT_MAX_ITEMS = 50

#: Searches run concurrently, but politely.
CONCURRENCY = 4


class AmazonError(Exception):
    """Message is user-facing."""


@dataclass
class Product:
    """One organic search hit."""
    asin: str
    title: str
    price: Optional[str] = None
    sponsored: bool = False


@dataclass
class ItemOutcome:
    """
    What became of one list item.

    `status` is one of:
      `matched`   — we found a product and it is in the cart URL
      `no_match`  — search returned nothing usable; `add_url` is the fallback
      `blocked`   — Amazon refused the search (see `search_enabled`)
      `error`     — the request failed; also falls back to `add_url`
    """
    item_id: int
    label: str
    status: str
    asin: Optional[str] = None
    title: Optional[str] = None
    price: Optional[str] = None
    add_url: Optional[str] = None
    detail: Optional[str] = None
    #: `search` when the page's own ranking picked it, `model` when the bound
    #: shopping-match model overrode that (#131). Surfaced rather than hidden:
    #: a household that can see *why* something was chosen can correct it, and
    #: one that cannot just finds the wrong thing in the cart.
    chosen_by: str = "search"
    #: The model's confidence and one-line reason, when it chose.
    confidence: Optional[float] = None
    why: Optional[str] = None


@dataclass
class Handoff:
    """Everything the caller needs to render the result."""
    cart_urls: list[str] = field(default_factory=list)
    items: list[ItemOutcome] = field(default_factory=list)
    search_enabled: bool = True

    @property
    def matched(self) -> int:
        return sum(1 for i in self.items if i.status == "matched")

    @property
    def unmatched(self) -> int:
        return len(self.items) - self.matched


# ---------------------------------------------------------------------------
# URL building — pure
# ---------------------------------------------------------------------------

def marketplace() -> str:
    """Host without scheme, e.g. `www.amazon.com`."""
    return settings.amazon_marketplace.strip().rstrip("/") or "www.amazon.com"


def search_url(label: str) -> str:
    return f"https://{marketplace()}/s?{urlencode({'k': label})}"


def add_to_cart_url(products: Iterable[tuple[str, int]]) -> str:
    """
    One URL adding every `(asin, quantity)` to the cart.

    Uses the modern `/associates/addtocart` path directly rather than the legacy
    `/gp/aws/cart/add.html` that redirects to it — one hop fewer, and the legacy
    path is the one whose documentation Amazon has already taken down.
    """
    params: list[tuple[str, str]] = []
    for n, (asin, quantity) in enumerate(products, start=1):
        params.append((f"ASIN.{n}", asin))
        params.append((f"Quantity.{n}", str(max(1, quantity))))
    # Unconditional. Without a tag this endpoint returns 200, redirects through
    # the whole expected chain, and adds nothing — so a URL built without one is
    # not a degraded cart, it is a broken link that looks fine (#133). If the
    # setting is somehow blank, fall back rather than emit that.
    params.append(("AssociateTag",
                   settings.amazon_associate_tag.strip() or DEFAULT_ASSOCIATE_TAG))
    return f"https://{marketplace()}/associates/addtocart?{urlencode(params)}"


def cart_urls(products: list[tuple[str, int]]) -> list[str]:
    """
    `add_to_cart_url`, split so no URL exceeds `MAX_URL_LENGTH`.

    Splitting rather than truncating: the failure mode of one over-long URL is
    that the items at the end are dropped without anything saying so, which is
    the same class of bug as a silently capped batch.
    """
    if not products:
        return []
    out: list[str] = []
    batch: list[tuple[str, int]] = []
    for product in products:
        candidate = batch + [product]
        if batch and len(add_to_cart_url(candidate)) > MAX_URL_LENGTH:
            out.append(add_to_cart_url(batch))
            batch = [product]
        else:
            batch = candidate
    if batch:
        out.append(add_to_cart_url(batch))
    return out


def wishlist_add_url(label: str, url: Optional[str] = None) -> str:
    """
    The per-item fallback: Amazon's universal "add to list" page.

    This is the surviving remnant of the universal-wishlist bookmarklet Amazon
    retired in 2018 — a session-authenticated *page*, not an API. It takes free
    text, so it works for an item we could not resolve to an ASIN at all, which
    is exactly when we need it.
    """
    params = {"u": url or f"https://{marketplace()}/s?{urlencode({'k': label})}",
              "t": label}
    return f"https://{marketplace()}/wishlist/add?{urlencode(params)}"


def product_url(asin: str) -> str:
    return f"https://{marketplace()}/dp/{quote(asin)}"


# ---------------------------------------------------------------------------
# Search-result parsing — pure, and the part most likely to rot
# ---------------------------------------------------------------------------

class _ResultCollector(HTMLParser):
    """
    Pull `(asin, sponsored, title)` out of a search page.

    Amazon marks each hit with `data-component-type="s-search-result"` on a div
    carrying `data-asin`, and marks paid placements with an `AdHolder` class on
    that same div. Both have been stable for years, and neither is a promise —
    hence `parse_search_results` returning nothing rather than raising when the
    markup moves, and hence the fixtures.

    `HTMLParser` rather than a regex over the whole page for the reason
    `recipe_import` gives: the interesting content is nested markup, and one
    page does not justify an lxml dependency.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.products: list[Product] = []
        self._depth = 0            # nesting inside the current result div
        self._current: Optional[Product] = None
        self._in_title = False
        self._title: list[str] = []
        self._in_price = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}

        if self._current is not None:
            if tag == "div":
                self._depth += 1
            # The first h2 in a result block is the product name.
            if tag == "h2" and not self._title:
                self._in_title = True
            # Amazon renders the human-readable price into an off-screen span
            # for screen readers; it is the only place the assembled price
            # ("$3.46") exists as one string rather than symbol/whole/fraction
            # spans stitched together by CSS.
            if (tag == "span" and self._current.price is None
                    and "a-offscreen" in a.get("class", "")):
                self._in_price = True
            return

        if tag != "div" or a.get("data-component-type") != "s-search-result":
            return
        asin = a.get("data-asin", "").strip()
        if not ASIN_RE.match(asin):
            return
        self._current = Product(
            asin=asin, title="",
            sponsored="adholder" in a.get("class", "").lower())
        self._depth = 1
        self._title = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
        elif self._in_price and self._current is not None:
            price = data.strip()
            if price:
                self._current.price = price[:32]

    def handle_endtag(self, tag: str) -> None:
        if self._current is None:
            return
        if tag == "span" and self._in_price:
            self._in_price = False
        if tag == "h2" and self._in_title:
            self._in_title = False
            self._current.title = unescape(" ".join(
                "".join(self._title).split()))[:400]
        if tag == "div":
            self._depth -= 1
            if self._depth <= 0:
                self.products.append(self._current)
                self._current = None
                self._title = []
                self._in_title = self._in_price = False


def parse_search_results(html: str) -> list[Product]:
    """Every search hit on the page, in page order, sponsored ones included."""
    collector = _ResultCollector()
    try:
        collector.feed(html)
    except Exception:                                  # pragma: no cover
        # A parser that dies on one malformed page must not take the request
        # with it; an empty result degrades to a per-item link.
        log.exception("amazon: search page failed to parse")
        return []
    return collector.products


def looks_blocked(html: str) -> bool:
    """
    True when Amazon served a bot wall rather than results.

    Worth distinguishing from "no results": a block is an operator problem with
    a fix (see `settings.amazon_user_agent`), and reporting it as `no_match`
    would send someone hunting for a product that is right there.
    """
    lowered = html.lower()
    return ("enter the characters you see below" in lowered
            or "type the characters you see in this image" in lowered
            or "to discuss automated access to amazon data" in lowered)


def pick_product(products: list[Product]) -> Optional[Product]:
    """
    The first organic hit, falling back to a sponsored one only if that is all
    there is.

    Sponsored placements are the ones least likely to be what someone meant by
    "milk", and preferring them would make the feature quietly worse the more
    Amazon sells ad space.
    """
    for product in products:
        if not product.sponsored and product.title:
            return product
    return next((p for p in products if p.title), None)


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

def _headers() -> dict[str, str]:
    return {
        "User-Agent": settings.amazon_user_agent,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }


async def _search_one(client: httpx.AsyncClient, item_id: int, label: str,
                      semaphore: asyncio.Semaphore
                      ) -> tuple[ItemOutcome, list[Product]]:
    async with semaphore:
        try:
            response = await client.get(search_url(label), headers=_headers())
        except httpx.HTTPError as exc:
            log.warning("amazon: search failed for %r: %s", label, exc)
            return ItemOutcome(item_id, label, "error",
                               add_url=wishlist_add_url(label),
                               detail="Search request failed."), []

    if response.status_code != 200 or looks_blocked(response.text):
        return ItemOutcome(item_id, label, "blocked",
                           add_url=wishlist_add_url(label),
                           detail="Amazon refused the search request."), []

    found = parse_search_results(response.text)
    product = pick_product(found)
    if product is None:
        return ItemOutcome(item_id, label, "no_match",
                           add_url=wishlist_add_url(label),
                           detail="No product matched."), []
    return ItemOutcome(item_id, label, "matched", asin=product.asin,
                       title=product.title, price=product.price,
                       add_url=wishlist_add_url(label, product_url(product.asin))), found


async def resolve(items: list[tuple[int, str]], session=None,
                  household_id: Optional[int] = None) -> Handoff:
    """
    Resolve `(item_id, label)` pairs into a cart hand-off.

    Never raises for a per-item failure. Every item comes back with something
    the household can act on, so a list where nothing resolved is still a usable
    page of links rather than an error — which is the whole reason the button
    cannot end up as dead as the Instacart one it replaces.
    """
    if not items:
        return Handoff(search_enabled=settings.amazon_search_enabled)

    if not settings.amazon_search_enabled:
        # No search means no ASINs, which means no cart URL — but the per-item
        # add links need nothing from Amazon and still work.
        return Handoff(
            items=[ItemOutcome(i, label, "blocked", add_url=wishlist_add_url(label),
                               detail="Product search is disabled.")
                   for i, label in items],
            search_enabled=False)

    semaphore = asyncio.Semaphore(CONCURRENCY)
    async with httpx.AsyncClient(timeout=settings.amazon_timeout,
                                 follow_redirects=True) as client:
        searched = await asyncio.gather(*(
            _search_one(client, item_id, label, semaphore)
            for item_id, label in items))

    outcomes = [outcome for outcome, _ in searched]
    if session is not None and household_id is not None:
        # After the scraping, never during it. Searches are IO against Amazon
        # and run together; judging goes to one model that serialises anyway,
        # and interleaving them would only make the slow half hold the fast
        # half open.
        await _judge(session, household_id, searched)

    matched = [(o.asin, 1) for o in outcomes if o.status == "matched" and o.asin]
    return Handoff(cart_urls=cart_urls(matched), items=list(outcomes),
                   search_enabled=True)


async def _judge(session, household_id: int,
                 searched: list[tuple[ItemOutcome, list[Product]]]) -> None:
    """
    Let the bound model reconsider each item, in place.

    **The ranking is already an answer**, so this only ever overrides one — the
    same contract as Harris Teeter. A model that is not configured, is slow, or
    is unsure leaves every outcome exactly as the search left it, which is why
    nothing here raises and why the cart URL is built afterwards.

    Sponsored hits are dropped before the model sees them. `pick_product`
    avoids them for a reason — they are the results least likely to be what
    somebody meant — and offering them here would let the model reintroduce
    exactly what that rule exists to keep out.
    """
    for outcome, found in searched:
        if outcome.status != "matched" or len(found) < 2:
            continue
        options = [{"id": p.asin, "title": p.title, "price": p.price}
                   for p in found if not p.sponsored and p.title and p.asin]
        if len(options) < 2:
            continue

        picked = await shopping_match.choose(
            session, household_id, outcome.label, options,
            scope=f"amazon:{marketplace()}")
        if picked is None:
            continue

        outcome.asin = picked["id"]
        outcome.title = picked.get("title") or outcome.title
        outcome.price = picked.get("price")
        outcome.chosen_by = picked.get("chosen_by", "model")
        outcome.confidence = picked.get("confidence")
        outcome.why = picked.get("why")
        # The per-item link has to follow the choice, or "add just this one"
        # would add the product the model rejected.
        outcome.add_url = wishlist_add_url(outcome.label,
                                           product_url(outcome.asin))


async def handoff_for_list(session, row) -> Handoff:
    """
    The hand-off for one list, from the row.

    Both surfaces call this rather than assembling the item set themselves:
    "pending only, in render order, capped" is policy, and #83 is what happens
    when two routers each keep their own copy of a policy.

    Items come from `services.lists.items_for` so the order matches what the
    household sees on screen — a cart whose order disagrees with the list is a
    small thing that reads as a bug.
    """
    from . import lists as lists_svc          # local: lists imports nothing here

    items = await lists_svc.items_for(session, [row.id])
    pending = [(i.id, i.label) for i in items if i.status == "pending"]
    return await resolve(pending[:settings.amazon_max_items], session,
                         row.household_id)
