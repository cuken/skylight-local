"""
Kroger, and so Harris Teeter: turning a shopping list into a real cart (#137).

The third route to "order this list", and the first where **both halves are a
published API**. #122 resolves items by reading Amazon's search page and hands
back a cart URL; #76 is parked because Instacart's `robots.txt` is `Disallow: /`
for everyone and its key needs a 30-40 day partner application. Here, matching
is `GET /products` and the cart is `PUT /cart/add` — endpoints whose purpose is
to be called.

Harris Teeter is a Kroger banner (`www.harristeeter.com` resolves through
`krogercdn.com` to `www.kroger.com`'s edge), so it is reachable through Kroger's
developer platform, which is self-serve and free.

Two credentials, two flows, and the distinction matters:

* **Products and Locations** use *client credentials* — our own key, no person
  involved. Catalogue lookups need nobody's consent.
* **Cart** uses the *authorization code* flow with `cart.basic:write`, because
  it writes to a named shopper's cart. That token belongs to the household and
  is stored encrypted, exactly as calendar credentials are.

Errors are plain Python, as everywhere else in `services/`; adapters translate.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import logging
import re
import secrets
import urllib.parse
from typing import Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crypto
from ..config import settings
from ..llm.base import LLMTask
from ..models import GroceryAccount, Household, ListItem, OAuthState
from . import llm
from . import shopping_match

log = logging.getLogger("skylight_local")

API = "https://api.kroger.com/v1"
AUTHORIZE = f"{API}/connect/oauth2/authorize"
TOKEN = f"{API}/connect/oauth2/token"

#: Harris Teeter's banner code. **Not `HARRISTEETER`** — that spelling returns
#: `200` with an empty list rather than an error, which reads exactly like "this
#: banner is not supported" and is not. It cost a round trip to find; hence the
#: constant and this note.
HARRIS_TEETER = "HART"

#: Catalogue reads. `product.compact` is the smallest scope that returns price
#: and size, which is everything the hand-off shows.
CATALOGUE_SCOPE = "product.compact"

#: Writing to a person's cart. The only scope that needs their consent.
CART_SCOPE = "cart.basic:write"

#: How long a handshake may sit unfinished.
STATE_TTL = dt.timedelta(minutes=15)

#: Kroger caps a cart write; a weekly shop is far below it, but a list is
#: user-supplied and unbounded, so it is enforced rather than assumed.
MAX_CART_ITEMS = 50

#: Products is 10,000 calls/day, Locations 1,600. One list is ~20, so the limit
#: is not a constraint — unless something retries in a loop, which is why the
#: per-item failure below is terminal for that item rather than retried.
#:
#: 25, not 5. `1% Milk 1gal` was unmatchable at 5: the right product — Harris
#: Teeter 1% Low Fat Milk, 1 gal — sits at **rank 13** behind five organic
#: half-gallons, so it was never on the menu for anything downstream to choose
#: (#161). This costs no extra requests; it is the same call with a bigger page,
#: which is also why paging with `filter.start` would be the wrong answer.
PRODUCT_SEARCH_LIMIT = 25


class KrogerError(RuntimeError):
    """Something went wrong that a person can act on."""


class NotConnected(KrogerError):
    """No Harris Teeter account is linked to this household."""


class NoStoreChosen(KrogerError):
    """Linked, but no store picked — prices and stock are per-location."""


class NeedsReauth(KrogerError):
    """The stored grant no longer works; the household must reconnect."""


def configured() -> bool:
    return bool(settings.kroger_client_id and settings.kroger_client_secret)


def redirect_uri() -> str:
    """
    Where Kroger sends the browser back.

    Built from `public_base`, never `asset_base` — the latter is the origin the
    *device* reaches us through via DNS override (literally
    `app.ourskylight.com`), and handing it to a provider gets it rejected. The
    same note exists in `services/calendar_accounts.py`, for the same reason.
    """
    return f"{settings.public_base}/api/v1/kroger/callback"


def _basic() -> str:
    raw = f"{settings.kroger_client_id}:{settings.kroger_client_secret}"
    return base64.b64encode(raw.encode()).decode()


# ---- tokens -----------------------------------------------------------------

async def catalogue_token() -> str:
    """A client-credentials token for Products and Locations. No person needed."""
    if not configured():
        raise KrogerError("Harris Teeter is not configured on this server.")
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(TOKEN, headers={
            "Authorization": f"Basic {_basic()}",
            "Content-Type": "application/x-www-form-urlencoded",
        }, data={"grant_type": "client_credentials", "scope": CATALOGUE_SCOPE})
    if response.status_code != 200:
        raise KrogerError(
            f"Kroger refused our credentials ({response.status_code}).")
    return response.json()["access_token"]


def authorize_url(state: str) -> str:
    query = urllib.parse.urlencode({
        "client_id": settings.kroger_client_id,
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": CART_SCOPE,
        "state": state,
    })
    return f"{AUTHORIZE}?{query}"


async def begin_connect(session: AsyncSession, household_id: int,
                        subject: Optional[str], return_to: Optional[str]) -> str:
    """Mint a single-use state row and return the URL to send the browser to."""
    if not configured():
        raise KrogerError("Harris Teeter is not configured on this server.")
    state = secrets.token_urlsafe(32)[:64]
    session.add(OAuthState(
        state=state, household_id=household_id, subject=subject,
        provider="kroger", code_verifier=None, redirect_uri=redirect_uri(),
        return_to=return_to,
        expires_at=dt.datetime.now(dt.timezone.utc) + STATE_TTL,
    ))
    await session.flush()
    return authorize_url(state)


async def _exchange(data: dict) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(TOKEN, headers={
            "Authorization": f"Basic {_basic()}",
            "Content-Type": "application/x-www-form-urlencoded",
        }, data=data)
    if response.status_code != 200:
        raise KrogerError(
            f"Kroger rejected the sign-in ({response.status_code}).")
    return response.json()


async def complete_connect(session: AsyncSession, *, state: str,
                           code: str) -> GroceryAccount:
    """Redeem the code, and store the grant encrypted."""
    row = (await session.execute(
        select(OAuthState).where(OAuthState.state == state,
                                 OAuthState.provider == "kroger")
    )).scalars().first()
    if row is None:
        raise KrogerError("That sign-in link has already been used.")
    expires = row.expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=dt.timezone.utc)
    await session.delete(row)          # single use, enforced by deletion
    if expires is not None and expires < dt.datetime.now(dt.timezone.utc):
        raise KrogerError("That sign-in link expired; please try again.")

    tokens = await _exchange({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": row.redirect_uri,
    })
    return await _store_tokens(session, row.household_id, tokens)


async def _store_tokens(session: AsyncSession, household_id: int,
                        tokens: dict) -> GroceryAccount:
    account = await account_for(session, household_id, required=False)
    if account is None:
        account = GroceryAccount(household_id=household_id, provider="kroger")
        session.add(account)

    account.access_token = crypto.encrypt(tokens["access_token"])
    if tokens.get("refresh_token"):
        account.refresh_token = crypto.encrypt(tokens["refresh_token"])
    account.token_expires_at = (
        dt.datetime.now(dt.timezone.utc)
        + dt.timedelta(seconds=int(tokens.get("expires_in", 1800))))
    account.scopes = tokens.get("scope") or CART_SCOPE
    account.status = "active"
    account.last_error = None
    await session.flush()
    return account


async def account_for(session: AsyncSession, household_id: int,
                      required: bool = True) -> Optional[GroceryAccount]:
    account = (await session.execute(
        select(GroceryAccount).where(GroceryAccount.household_id == household_id,
                                     GroceryAccount.provider == "kroger")
    )).scalars().first()
    if account is None and required:
        raise NotConnected("No Harris Teeter account is connected yet.")
    return account


async def cart_token(session: AsyncSession, account: GroceryAccount) -> str:
    """
    The shopper's token, refreshed when it has expired.

    A dead refresh token sets `needs_reauth` and stops us trying again —
    hammering an auth endpoint with a token that will never work is how accounts
    get locked, which is the same reasoning `CalendarAccount.status` carries.
    """
    if account.status == "needs_reauth":
        raise NeedsReauth("Harris Teeter needs to be reconnected.")

    expires = account.token_expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=dt.timezone.utc)
    fresh = expires is not None and expires > (
        dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=60))
    if fresh and account.access_token:
        return crypto.decrypt(account.access_token)

    refresh = crypto.decrypt(account.refresh_token) if account.refresh_token else None
    if not refresh:
        account.status = "needs_reauth"
        raise NeedsReauth("Harris Teeter needs to be reconnected.")
    try:
        tokens = await _exchange({"grant_type": "refresh_token",
                                  "refresh_token": refresh})
    except KrogerError as exc:
        account.status = "needs_reauth"
        account.last_error = str(exc)
        raise NeedsReauth("Harris Teeter needs to be reconnected.")
    await _store_tokens(session, account.household_id, tokens)
    return crypto.decrypt(account.access_token)



# ---- reading a shopping-list line -------------------------------------------
#
# A list item is whatever somebody typed on a wall panel: "Alfredo sauce x2
# (bertoli brand)". Kroger's `filter.term` is a literal search, not a language
# model — it matched nothing for that, and nothing for the *exact* product name
# with `x2` on the end either. So the quantity has to come out of the term and
# go where it belongs, and a long term needs somewhere to fall back to.

#: `x2`, `X2`, `×2`, `2x` — a multiplier, standing alone rather than inside a
#: word. Deliberately narrow: `2 lb carrots` and `12 ct eggs` are *sizes*, and
#: stripping those would search for "carrots" and buy one carrot.
_QUANTITY = re.compile(r"(?<![\w])(?:[x×]\s*(\d{1,2})|(\d{1,2})\s*[x×])(?![\w])",
                       re.IGNORECASE)

#: A parenthetical aside: "(bertoli brand)", "(the green one)". Sometimes it is
#: the most useful word in the line and sometimes it is a note to a human, so it
#: is tried and then dropped rather than guessed about.
_PAREN = re.compile(r"[\(\[]([^\)\]]*)[\)\]]")

#: Words that carry no search signal on their own.
_NOISE = {"brand", "any", "some", "the", "a", "an", "please", "pls"}

#: Cap sent to Kroger. A list line is user input and the API rejects a very long
#: term outright, which would read as "no match" rather than "too long".
MAX_TERM = 64


def quantity_of(label: str) -> tuple[str, int]:
    """
    Split a line into what to search for and how many to buy.

    Returns the label with the multiplier removed, and the count (default 1).
    """
    text = label or ""
    found = 1
    match = _QUANTITY.search(text)
    if match:
        found = int(match.group(1) or match.group(2) or 1)
        text = _QUANTITY.sub(" ", text, count=1)
    return " ".join(text.split()), max(1, min(found, 24))


def _clean(text: str) -> str:
    words = [w for w in text.split() if w.lower().strip(".,") not in _NOISE]
    return " ".join(words).strip(" ,.-")[:MAX_TERM]


def search_terms(label: str) -> list[str]:
    """
    What to try at Kroger, best guess first.

    A ladder rather than one shot, because their search is literal: the whole
    line, then the line without its parenthetical aside, then the aside's own
    words in front of the head noun. `"Alfredo sauce (bertoli brand)"` misses;
    `"Alfredo sauce"` and `"bertoli Alfredo sauce"` do not.

    Deduplicated and non-empty, so a plain `"milk"` is still exactly one call.
    """
    base, _ = quantity_of(label)
    aside = " ".join(m.group(1) for m in _PAREN.finditer(base))
    without = _PAREN.sub(" ", base)

    candidates = [
        _clean(_PAREN.sub(lambda m: f" {m.group(1)} ", base)),   # parens unwrapped
        _clean(without),                                          # aside dropped
        _clean(f"{aside} {without}") if aside else "",            # aside first
        # Size dropped. Their search is literal about it in a way that is not
        # worth guessing at: `1% Milk 1gal` finds five organic half-gallons,
        # `1% Milk gallon` finds the right one first, and `quart heavy cream`
        # finds *nothing* where `1qt heavy cream` works. Measured, 2026-08-12.
        # So the size is not rewritten — it is dropped, on a later rung, which
        # widens the search to the right product in every size and leaves the
        # choosing to `choose`, which can read a size.
        _clean(shopping_match._SIZE.sub(" ", without)),
    ]
    out: list[str] = []
    for term in candidates:
        if term and term not in out:
            out.append(term)
    return out


async def _get(url: str, token: str,
               client: Optional["httpx.AsyncClient"] = None) -> dict:
    """
    One catalogue read, over a shared connection when the caller has one.

    A list is twenty searches, and opening a TLS connection for each of them
    costs more than the searches do. `match_list` opens one client for the run
    and hands it down; everything else keeps the old behaviour.
    """
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if client is not None:
        response = await client.get(url, headers=headers)
    else:
        async with httpx.AsyncClient(timeout=30) as own:
            response = await own.get(url, headers=headers)
    if response.status_code == 401:
        raise NeedsReauth("Kroger rejected the token.")
    if response.status_code != 200:
        raise KrogerError(f"Kroger returned {response.status_code}.")
    return response.json()


async def find_stores(zip_code: str, limit: int = 10) -> list[dict]:
    """Harris Teeter stores near a postal code, for the picker."""
    code = "".join(ch for ch in str(zip_code) if ch.isdigit())[:5]
    if len(code) != 5:
        raise KrogerError("Enter a 5-digit ZIP code.")

    token = await catalogue_token()
    data = await _get(
        f"{API}/locations?filter.zipCode.near={code}"
        f"&filter.chain={HARRIS_TEETER}&filter.limit={int(limit)}", token)
    out = []
    for row in data.get("data") or []:
        address = row.get("address") or {}
        out.append({
            "location_id": row.get("locationId"),
            "name": row.get("name"),
            "address": ", ".join(part for part in (
                address.get("addressLine1"), address.get("city"),
                address.get("state")) if part),
        })
    return out


#: Kroger's rows carry a real size field, which is why `satisfies` reads one —
#: see `services/shopping_match.py`. Re-exported so this module stays the one
#: place a Kroger caller has to look.
satisfies = shopping_match.satisfies


def _product(hit: dict) -> dict:
    """One search result, flattened to what the hand-off shows."""
    items = hit.get("items") or [{}]
    price = (items[0].get("price") or {}).get("regular")
    return {
        "upc": hit.get("upc"),
        "title": hit.get("description"),
        "size": items[0].get("size"),
        "price": f"${price:.2f}" if isinstance(price, (int, float)) else None,
    }


async def candidates_for(label: str, location_id: str, token: str,
                         client: Optional["httpx.AsyncClient"] = None
                         ) -> tuple[list[dict], str]:
    """
    The products worth considering for a label at *that store*, and the term
    that found them.

    Searched per-location deliberately: price, size and stock are all
    per-location, and a match from a different shop is worse than an honest miss
    because it looks right.

    Walks `search_terms` and stops at the first rung that returns something the
    label would actually accept, so the common case is a single call and only an
    awkward line costs two or three. Returns several, because choosing between
    them is a separate question — see `choose`.

    **"Returned rows" is not the same as "found it".** The ladder used to stop
    at the first rung with any results at all, which is how `1% Milk 1gal` came
    to resolve to a half gallon of organic skim: five wrong products counted as
    success, so the rungs that would have found the right one never ran (#161).
    A rung now has to produce at least one candidate that satisfies what the
    label stated.

    Candidates that satisfy it come first, so the catalogue's own answer — the
    one used when no model is bound — improves too.
    """
    fallback: tuple[list[dict], str] = ([], "")
    for term in search_terms(label):
        data = await _get(
            f"{API}/products?filter.term={urllib.parse.quote(term)}"
            f"&filter.locationId={location_id}"
            f"&filter.limit={PRODUCT_SEARCH_LIMIT}", token, client)
        products = [_product(h) for h in (data.get("data") or [])]
        if not products:
            continue

        good = [p for p in products if satisfies(label, p)]
        if good:
            return good + [p for p in products if p not in good], term
        if not fallback[0]:
            # Nothing here matches what was asked for, but it is still the best
            # thing seen. Kept in case every rung is like this — an honest
            # "closest we found" beats an empty answer, and the review step is
            # where a household says no to it.
            fallback = (products, term)
    return fallback


async def match_item(label: str, location_id: str, token: str) -> Optional[dict]:
    """The catalogue's own first answer. Kept for callers that want no judgement."""
    found, term = await candidates_for(label, location_id, token)
    if not found:
        return None
    best = dict(found[0])
    best["matched_on"] = term
    return best



# ---- choosing between candidates (#131) -------------------------------------
#
# The catalogue answers "what is called something like this"; it does not answer
# "which of these did they mean". `"Alfredo sauce (bertoli brand)"` returns five
# jars and the first is not reliably the right one — that judgement is what a
# small model is good at and a regex is not.
#
# Three rules, from #131, and they are what make this safe to switch on:
#
#   * **Degrade, never guess.** No model bound, a low confidence, a timeout, a
#     malformed answer — every one of them falls back to the catalogue's own
#     first result, which is exactly today's behaviour. An unresolved item is a
#     visible miss; a *wrongly* resolved one is the household buying the wrong
#     thing, and they find out when it arrives.
#   * **Never hold up the hand-off.** One item's judgement failing is that
#     item's problem, so this catches broadly and returns `None`.
#   * **Do not pay twice.** Households re-add the same groceries every week.

# ---- judging ----------------------------------------------------------------
#
# The judgement itself is shared with Amazon (#131) — same question, two shops.
# What is Kroger's alone is the shape of an option and the scope a cached
# choice belongs to, which is the *store*: price, size and stock are all
# per-location, so "which milk did they mean" is a different question in a
# different shop.

SEARCH_CONCURRENCY = 6

#: Loading a model is not answering a question, and is allowed to take longer
#: than one. Paid at most once per run, and only for lists with something to
#: choose between.
WARM_TIMEOUT = 90.0

MIN_CONFIDENCE = shopping_match.MIN_CONFIDENCE
CHOICE_TIMEOUT = shopping_match.CHOICE_TIMEOUT
MODEL_OPTIONS = shopping_match.MODEL_OPTIONS


async def choose(session: AsyncSession, household_id: int, label: str,
                 options: list[dict], location_id: str) -> Optional[dict]:
    """Which of these products, at this store. See `shopping_match.choose`."""
    offered = [{**option, "id": option["upc"]} for option in options]
    picked = await shopping_match.choose(
        session, household_id, label, offered, scope=location_id,
        what="supermarket product")
    if picked is None:
        return None
    return {key: value for key, value in picked.items() if key != "id"}


# ---- the hand-off -----------------------------------------------------------

async def add_to_cart(items: list[dict], token: str) -> None:
    """`PUT /cart/add`. Answers 204 with no body."""
    if not items:
        return
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.put(f"{API}/cart/add", headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }, json={"items": items})
    if response.status_code == 401:
        raise NeedsReauth("Kroger rejected the token.")
    if response.status_code not in (200, 204):
        raise KrogerError(
            f"Kroger would not add the items ({response.status_code}).")


async def match_list(session: AsyncSession, household_id: int,
                     items: list[ListItem]) -> dict:
    """
    Work out what a list means at the household's store. **Writes nothing.**

    Matching is a guess — a search ranking, sometimes overridden by a model —
    and a guess you cannot see is one you cannot correct. So this is where the
    guessing stops: the household reviews what was found, drops what is wrong,
    and only then is a cart written by `add_basket`.

    That split is deliberate and is the difference from the first version, which
    added to the cart the moment the button was pressed. A Kroger cart is a real
    cart on their servers, and Skylight is not going to reach back in and edit
    somebody's shopping — so the only honest place for "no, not that one" is
    *before* anything is sent.

    **A partial result is the normal case**, so every item comes back with its
    own outcome rather than a count. That is the lesson #122 wrote down: the old
    Instacart button looked broken precisely because "worked, added nothing" and
    "failed" were indistinguishable.
    """
    # Order matters: connecting comes before choosing a store, so a household
    # that has done neither is told to sign in rather than to pick a shop it
    # cannot reach yet. The two states have different fixes — one is a sign-in,
    # the other a dropdown — which is why they are distinct codes at all.
    account = await account_for(session, household_id)

    household = await session.get(Household, household_id)
    if household is None or not household.kroger_location_id:
        raise NoStoreChosen("Pick which Harris Teeter you shop at first.")

    # The grant is checked here even though nothing is written yet: a household
    # that would have to reconnect should find that out while reviewing, not
    # after picking through twenty matches.
    await cart_token(session, account)
    catalogue = await catalogue_token()

    # Get the model on its feet before the loop, not inside somebody's item.
    # A local model that has gone cold takes longer to *load* than `choose` is
    # willing to wait for an answer, so without this the first few items of
    # every run silently fall back to the catalogue — which is precisely the
    # "worked, added nothing" failure #122 was written to avoid. Best effort:
    # `warm` never raises, and a list still goes through if it does nothing.
    if len(items) > 1:
        await llm.warm(session, household_id=household_id,
                       task=LLMTask.SHOPPING_MATCH, timeout=WARM_TIMEOUT)

    wanted = items[:MAX_CART_ITEMS]

    # Searching is IO and the searches do not depend on each other, so a list is
    # one round trip's worth of waiting rather than twenty. Bounded, because
    # twenty at once is a burst against somebody else's API for no gain — and
    # over one client, so the connection is opened once instead of per search.
    async with httpx.AsyncClient(timeout=30) as client:
        gate = asyncio.Semaphore(SEARCH_CONCURRENCY)

        async def look_up(item: ListItem):
            async with gate:
                try:
                    return await candidates_for(
                        item.label, household.kroger_location_id, catalogue,
                        client)
                except (NeedsReauth, KrogerError) as exc:
                    return exc

        found = await asyncio.gather(*(look_up(item) for item in wanted))

    outcomes: list[dict] = []
    for item, result in zip(wanted, found):
        try:
            if isinstance(result, BaseException):
                raise result
            options, term = result
            product = dict(options[0], matched_on=term,
                           chosen_by="catalogue") if options else None
            if product is not None:
                # The model only ever *overrides* a working answer, so a failure
                # here costs nothing (#131).
                better = await choose(session, household_id, item.label, options,
                                      household.kroger_location_id)
                if better is not None:
                    product = dict(better, matched_on=term)
        except NeedsReauth:
            raise
        except KrogerError as exc:
            # One item's lookup failing is not the list failing — same reasoning
            # as Amazon's per-item `blocked` state.
            outcomes.append({"item_id": item.id, "label": item.label,
                             "status": "error", "detail": str(exc)})
            continue
        if product is None:
            outcomes.append({"item_id": item.id, "label": item.label,
                             "status": "no_match", "detail": "Nothing matched."})
            continue
        _, count = quantity_of(item.label)
        outcomes.append({
            "item_id": item.id, "label": item.label, "status": "matched",
            "quantity": count,
            # Said out loud rather than left for somebody to notice in the
            # cart. When nothing at this store has the size or the percentage
            # that was asked for, the best match is still shown — but it is not
            # what they asked for, and the review step is exactly where that
            # belongs (#161).
            "caution": None if satisfies(item.label, product) else
                       "Nothing here matched the size or type asked for.",
            **product})

    if len(items) > MAX_CART_ITEMS:
        for item in items[MAX_CART_ITEMS:]:
            outcomes.append({
                "item_id": item.id, "label": item.label, "status": "skipped",
                "detail": f"Only the first {MAX_CART_ITEMS} items were sent."})

    return {
        "store": household.kroger_location_name or household.kroger_location_id,
        "items": outcomes,
    }


async def add_basket(session: AsyncSession, household_id: int,
                     picks: list[dict], modality: str = "PICKUP") -> dict:
    """
    Put exactly what the household kept into their cart.

    Takes upcs and quantities rather than list items on purpose: by this point
    the decision of *what* has been made and reviewed, and re-deriving it here
    would mean matching twice and risking a different answer the second time —
    the cart would then hold something nobody approved.

    Quantities are still clamped, because this is the call that spends money.
    """
    account = await account_for(session, household_id)
    token = await cart_token(session, account)

    basket = [{"upc": str(pick["upc"]),
               "quantity": max(1, min(int(pick.get("quantity") or 1), 24)),
               "modality": modality}
              for pick in picks[:MAX_CART_ITEMS]]
    if basket:
        await add_to_cart(basket, token)
    return {
        "added": len(basket),
        # Where to go and check out. Not a deep link into a cart id — Kroger
        # carts are per-shopper and the site resolves it from the session.
        "cart_url": "https://www.harristeeter.com/cart",
    }
