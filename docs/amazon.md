# Sending a list to Amazon

A shopping list becomes an Amazon cart in one link. Implemented server-side and
in the web app (#122); the panel button is `skylight-client#17` and will call
the same endpoint.

**No Amazon credential is stored, anywhere.** The server resolves item labels to
products and hands back a URL; the household opens it on a device where they are
already signed in, and Amazon does the rest. Nothing here logs into anything.

## Which result, and who decided

Resolution is a search-page scrape, so the ranking is a guess. When a
`shopping_match` model is bound it is shown the organic results — **never the
sponsored ones**, which `pick_product` avoids for the same reason — and picks
one, with a confidence and a one-line reason that the dialog shows (#131).

The judgement itself is shared with Harris Teeter in
`services/shopping_match.py`: same question, two shops, and the interesting
parts of it were learned by getting them wrong in production. It only ever
*overrides* an answer that already works, so nothing bound, a slow model or an
unreadable reply leaves the ranking's pick exactly as it was — an unresolved
item is a link, while a confidently wrong one is a household buying the wrong
thing, invisible until it arrives.


## What Amazon actually offers

Established 2026-08-11 by testing, not by reading blog posts:

| Route | Verdict |
|---|---|
| PA-API 5.0 | **Dead.** Answers 403: *"Product Advertising API is deprecated. Please migrate to Creators API."* |
| Creators API | OAuth2 successor, gated on an Associates account with qualifying referred sales. A household will never qualify. |
| SP-API | Seller-side. No customer lists. |
| Alexa List Management API | Discontinued 2024-07-01. |
| Alexa Shopping Actions | Adds to an existing `WISHLIST` only, cannot create one, developer preview behind a business representative. |
| **Associates add-to-cart form** | **Alive, and takes the whole list at once.** |

No API can write a wish list, and nothing on any surface *creates* one. The cart
is the one thing that works, and it works well:

```
https://www.amazon.com/gp/aws/cart/add.html?ASIN.1=..&Quantity.1=1
  -> 302 https://www.amazon.com/associates/addtocart?ASIN.1=..&Quantity.1=1
  -> sign-in (openid.assoc_handle=amzn_associates_add_to_cart_us), then the cart
```

We emit the `/associates/addtocart` form directly — one hop fewer, and it is the
path that still has a documentation page.

**`AssociateTag` is required, and is always sent.** Without it the endpoint
answers 200, follows the identical redirect chain, and adds nothing — an empty
cart from a link that looks perfectly healthy. Confirmed by clicking two
otherwise-identical URLs (#133); the tagless one did nothing and the tagged one
worked.

The tag is **not** validated against a real Associates account — an invented
`skylight-20` worked first time — so this ships with a default and needs no
affiliate signup. If you have a real tag, set it: an add-to-cart is
attributable, and attributing your own shopping to a made-up string is at best
pointless and at worst credits whoever happens to own it.

> An earlier version of this document claimed the tag was "demonstrably not
> required". That rested on an *unauthenticated* request completing the redirect
> chain — which proves the URL routes and says nothing about the cart, because
> the cart is not observable until you sign in. Routing is not effect.

## Matching, and the user agent

Resolving `"2 lb carrots"` to an ASIN means reading Amazon's search page. We do
that under an honest user agent, per the rule `services/recipe_import.py` states:

> Identifying rather than pretending to be a browser. Sites that block this are
> telling us not to fetch them, and honouring that is cheaper than an arms race.

**It works.** `robots.txt` does not disallow `/s` for `User-agent: *` — it names
about a hundred crawlers (ClaudeBot, GPTBot, Scrapy, Devin among them) and we
are not one of them — and search returns 200 under `skylight-local/1.0`:
23 consecutive requests, no captcha, verified 2026-08-11.

Live end-to-end, default settings:

```
matched 4 / 5
  [matched ] whole milk       -> B07YSWTL27  Happy Belly Whole Milk, 128 Fl Oz    $3.46
  [matched ] large eggs       -> B07ZS7B3VM  Amazon Grocery Cage-Free Large Eggs  $3.69
  [matched ] sourdough bread  -> B083QZVYSD  The Rustik Oven Sourdough Bread      $3.99
  [matched ] bananas          -> B07ZLF9WQ5  Banana Bunch (4-5 Count)             $0.99
  [no_match] flibbertigibbet zorkmid
```

Amazon *does* throttle with an intermittent 503, regardless of user agent. That
is what `blocked` means in the per-item outcomes, and why it is a per-item state
rather than a fatal one: the rest of the list still resolves, and the item that
did not still gets a link. Retrying is usually enough.

`SKYLIGHT_AMAZON_USER_AGENT` exists because that throttling could tighten — not
because a browser string is the intended setting.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `SKYLIGHT_AMAZON_MARKETPLACE` | `www.amazon.com` | Host. Both the search and cart paths follow it. |
| `SKYLIGHT_AMAZON_USER_AGENT` | honest | See above. The only setting that changes whether matching works. |
| `SKYLIGHT_AMAZON_SEARCH` | `1` | `0` skips lookup entirely — per-item links only, no outbound requests. |
| `SKYLIGHT_AMAZON_ASSOCIATE_TAG` | `skylightlocal-20` | **Required by Amazon**; always sent. Set your own if you have one. |
| `SKYLIGHT_AMAZON_MAX_ITEMS` | `50` | One search request per item; a longer list is truncated to this. |
| `SKYLIGHT_AMAZON_TIMEOUT` | `12.0` | Per search request. |

## Reconciling afterwards

Matching is a guess, and buying from a cart leaves the list out of date. Two
corrections close the loop, both in the dialog:

* **✕ on a match** (#134) — wrong product. Its ASIN leaves the cart URL, and the
  item goes back to the **top of the list**, still pending.
* **"Bought these N"** (#135) — ticks off exactly what was in the cart, and
  floats everything that did not make it to the top.

The rule the second one lives or dies by: **never tick off something that was
not in the cart.** Nineteen of twenty bought means the twentieth is the first
line on the list afterwards, not a checked box nobody notices. There is a test
whose only job is that survivor.

The cart URL is rebuilt **server-side** on rejection rather than edited in the
browser, so the associate tag, ASIN numbering and length splitting have one
implementation. No search happens on that path, so it is cheap.

## Endpoints

```
POST /api/v1/lists/{id}/amazon              -> AmazonHandoffOut  (web app, CAP_WRITE)
POST /api/v1/lists/{id}/amazon/cart         -> CartOut, rebuild for a subset of ASINs
POST /api/v1/lists/items/bulk_status        -> tick several items off at once
POST /api/v1/lists/items/{id}/move          -> `{"after_item_id": null}` floats to top
POST /hq/frames/{name}/lists/{lid}/amazon   -> JSON:API, hand-off under `meta`
```

Pending items only — completed ones are the shopping you already did. Every item
comes back with a `status`:

| `status` | Meaning |
|---|---|
| `matched` | In the cart URL. Carries `asin`, `title`, `price`. |
| `no_match` | Search returned nothing usable. `add_url` is the fallback. |
| `blocked` | Amazon refused, or lookup is off. `add_url` is the fallback. |
| `error` | The request failed. `add_url` is the fallback. |

A per-item failure never fails the request: a list where nothing resolved is
still a usable page of links.

## Known limits

* **Groceries may not land where you expect.** Amazon Fresh and Whole Foods
  carts are separate from the retail cart. This is the case most likely to
  disappoint and it is also the main use case — test with a real shopping list.
* **Bad ASINs are not caught up front.** Amazon does not validate the cart URL
  until the user is signed in, so a mis-match shows up as the wrong thing in the
  cart. This is why the UI shows what each item resolved to.
* **Quantities are ignored.** Every match goes in with quantity 1; `"2 lb
  carrots"` is searched as written. Parsing quantities is #27's territory.
* **Idempotency is the user's.** We hand back a URL; opening it twice adds
  twice. Nothing here can see the cart.
* **The parser will rot.** Search markup is not a contract. It is a pure
  function over HTML with fixtures under `tests/fixtures/`, so when it breaks
  the fix is local and testable — and until it is fixed, everything degrades to
  per-item links rather than failing.

## Terms of service

Reading public search pages and emitting links a human clicks is a different
level of exposure from automating a logged-in account — which this deliberately
does not do. Amazon's Conditions of Use still disallow scraping; this is one
household, at human scale, and the purchase at the end is an ordinary one. Your
call to make knowingly.
