# Sending a list to Harris Teeter

A shopping list becomes a real Harris Teeter cart. Implemented server-side and
in the web app (#137); the panel button is tracked in `skylight-client`.

Unlike the Amazon hand-off, **this one holds a credential** — the household
grants us cart access, and the items land in their cart rather than in a link
they have to open. That is the whole difference in the design, and everything
below follows from it.

## Why this route exists at all

Three attempts at "turn this list into an order", and only this one has both
halves as a published API:

| | #76 Instacart | #122 Amazon | #137 here |
|---|---|---|---|
| Matching | blocked — `robots.txt` is `Disallow: /` | scrapes the search page | **`GET /products`** |
| Cart | no public URL | credential-free add-to-cart URL | **`PUT /cart/add`** |
| Access | 30-40 day partner application | none needed | **self-serve, free** |
| Prices | n/a | marketplace | **store prices** |

Harris Teeter is a Kroger banner — `www.harristeeter.com` resolves through
`krogercdn.com` to `www.kroger.com`'s Akamai edge — so it is reachable through
Kroger's developer platform, which anyone can register for.

Delivery is already solved and is not our problem: Harris Teeter runs
**ExpressLane** (their own shoppers, curbside or delivered) and also has an
Instacart storefront. Filling the cart on their platform reaches ExpressLane,
at store prices rather than Instacart's marked-up catalogue.

## What was established by testing

2026-08-12, against real credentials, not read from docs:

```
GET /v1/locations?filter.zipCode.near=28202&filter.chain=HART   → 5 stores
  09700205  Harris Teeter - Fifth and Poplar — 325 W 6th St, Charlotte NC

matched 5 / 5 at 09700205
  whole milk       -> 0007203673810  Harris Teeter Vitamin D Whole Milk     $1.79  1/2 gal
  large eggs       -> 0007203663220  Harris Teeter Large Grade A White Eggs $1.99  12 ct
  sourdough bread  -> 0007203695703  La Brea Sourdough Half Loaf Bread      $3.99  1 ct
  bananas          -> 0000000004011  Fresh Bunch of Bananas – 5-7 Bananas   $0.78  1 lb
  2 lb carrots     -> 0001111091622  HT Farmers Market Whole Carrots        $2.49  2 lb
  [no_match] flibbertigibbet zorkmid
```

**The banner code is `HART`.** `HARRISTEETER` returns `200` with an empty list
rather than an error — a wrong filter that reads exactly like "this banner is
not supported". There is a constant, a comment and a test guarding it.

### The first real cart, and the first real model run

Also 2026-08-12, against a real store (`<your-location-id>`; pick your own in
the web app's store picker, which searches Kroger's locations API by ZIP), with
`shopping_match` bound to `gemma3:4b`:

```
6 / 6 matched, 6 added — PUT /cart/add confirmed working end to end
```

That was the last unverified call in the integration; everything before it ran
on client credentials, which cannot write a cart.

Three things came out of that run that are worth keeping:

**A cold model loses the first items of a run.** The first three came back
`chosen_by: "catalogue"` and the log said only "model declined". The model had
not declined — Ollama was still loading it. A load costs more than
`CHOICE_TIMEOUT` allows for an *answer*, so every run silently lost its first
few judgements. Fixed two ways: the run warms the model once before the loop
(`WARM_TIMEOUT`, outside any item's budget), and every request now sets
`keep_alive` so a loaded model survives until the next trip.

**The search ladder, not the model, was the ceiling** — fixed in #161. `1% Milk
1gal` could not be matched at this store because the right product, Harris
Teeter 1% Low Fat Milk 1 gal, sits at **rank 13** and we asked for five. No
amount of judgement fixes a candidate set that does not contain the answer.

Three things were wrong, and the middle one is the interesting one:

* we asked for 5 products; now 25. Same request, bigger page — `filter.start`
  paging would have been the wrong answer to a problem a parameter solves.
* the ladder stopped at the first rung that returned *anything*. Five wrong
  products counted as having found it, so the rung that would have worked never
  ran. A rung now has to return something that satisfies what the label stated.
* nothing said the answer failed to match. A pick that lacks the size or the
  percentage asked for now carries a `caution`, shown in the review step —
  which is the screen where saying no is still free.

Sizes are **dropped on a later rung, never respelled.** Measured against the
live catalogue: `1% Milk gallon` finds the right product first, but `quart heavy
cream` finds *nothing* where `1qt heavy cream` works, and `16 ounce sour cream`
returns confectionery. There is no safe universal rewrite; there is a safe
fallback.

**`gemma3:4b` reports 0.95 on nearly everything.** It answered every item,
inside the timeout, and picked well when the right product was on the menu
(cheapest ripe avocado, the named Bertolli jar, the store-brand corn). But its
confidence is not calibrated, so `MIN_CONFIDENCE` gates almost nothing, and on
the milk it overrode a closer catalogue answer while saying "matches this
exactly". Judgement is worth having and is worth watching; the fallback stays
correct either way.

Two other models were measured on the same real prompts and candidate sets:
`Llama3.2:latest` is quickest (median 4.2s) and the weakest judge — it took the
garlic variant over the exact name, and organic over the plain avocado.
`gemma4:12b` is the strongest reader but answers in ~27s, over the per-item
ceiling, so every item would fall back. `gemma3:4b` (median 7.8s) is the one
that fits.

## Match, review, send — and why it is not one button

The hand-off is three steps, the same three the Amazon one settled on:

| | call | writes |
|---|---|---|
| match | `POST /lists/{id}/harristeeter` | nothing |
| send | `POST /lists/{id}/harristeeter/cart` | the cart |
| bought | `bulk_status` + `move`, client-side | the list |

It used to be one call that matched and filled the cart together. That is fine
for Amazon, where the result is a URL and a bad guess costs nothing until
somebody opens it. It is not fine here: the household has granted cart access,
so a write is a real cart on Kroger's servers — and **Skylight does not reach
back into somebody's shopping to undo its own guess.** So the only honest place
for "no, not that one" is before anything is sent, which is what the review step
is.

The cart call takes upcs and quantities rather than a list id, deliberately.
Re-matching at send time would mean the cart could differ from what was on
screen — a catalogue that moved between the two calls would put something in
the cart that nobody approved.

"Bought these N" then ticks off **exactly** what was in the cart and floats
everything else — no-matches and rejects alike — to the top of the list. The
rule it lives or dies by is #135's: never tick off something that was not in the
cart. Nineteen of twenty bought means the twentieth is the first line on the
list afterwards, not a checked box nobody notices.

### The cache hid a model switch

The choice cache is keyed by `(store, label, provider, model)`. The model was
added on 2026-08-13, after a switch from a local model to Claude changed
nothing: every label already searched kept returning the old model's pick as
"seen before", so the new model was never called. Anthropic's console showed no
usage, and the switch looked simultaneously instant and ineffective.

Keyed this way, a binding change simply misses — which is the version that
cannot be forgotten, unlike remembering to invalidate.

## Two credentials, two flows

The split is the design, not an accident:

* **Products and Locations** use *client credentials* — our own key, no person
  involved. A catalogue lookup needs nobody's consent, which is what lets the
  store picker work **before** anything is connected, exactly when it is needed.
* **Cart** uses the *authorization code* flow with `cart.basic:write`, because
  it writes to a named shopper's cart. That grant belongs to the household and
  is stored encrypted through `crypto.py`, as calendar credentials are.

Configuration is `KROGER_CLIENT_ID` and `KROGER_CLIENT_SECRET`, read through
`config._secret`, never in the repository. The redirect URI is built from
`public_base` — never `asset_base`, which is the origin the *device* reaches us
through via DNS override and which a provider will reject.

## The store is a location id, not an address

Price, size and availability are all per-location on Kroger's API, so the store
*is* the setting. An address would only ever be a way of finding one, so the ZIP
the picker takes is used and discarded; `households.kroger_location_id` is what
persists.

Matching runs against that store for the same reason: a match from a different
shop looks right and is wrong.

## Failure is per item, and setup is per state

A grocery list is free text, so partial matching is the normal case. Every item
comes back with its own outcome — `matched`, `no_match`, `error`, `skipped` —
rather than a count, because "worked, added nothing" being indistinguishable
from "failed" is exactly what made the old Instacart button feel broken (#122).

The three setup states are distinct 409 codes, because each has a different fix:

| code | what it means | what fixes it |
|---|---|---|
| `not_connected` | no account linked | a sign-in |
| `no_store` | linked, no shop chosen | a dropdown |
| `needs_reauth` | the grant died | a reconnect |

A dead refresh token sets `needs_reauth` and **stops** us retrying. Hammering an
auth endpoint with a token that will never work is how accounts get locked —
the same reasoning `CalendarAccount.status` carries.

## Rate limits

Products is 10,000 calls/day, Locations 1,600 per endpoint. A weekly shop is
about twenty calls, so the limit is not a constraint — unless something retries
in a loop, which is why a per-item lookup failure is terminal for that item
rather than retried.
