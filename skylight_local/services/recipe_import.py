"""
Import a recipe from a URL, via its schema.org/Recipe JSON-LD.

Nearly every recipe site publishes `application/ld+json` with a `Recipe` object,
because that is what drives Google's recipe cards. It is a documented contract
rather than per-site HTML archaeology, so this reads that and nothing else — no
per-domain scrapers, which are a maintenance treadmill (#64).

What it is *for* is making the `ingredients` column live. `recipe_ingredients`
already prefers it and only falls back to scraping an `Ingredients:` block out
of prose; nothing has ever populated it, because the device's `RecipeRequest`
cannot carry one. Once import fills it, `add_to_grocery_list` reads a structured
list instead of parsing text, and **#27 stops applying to imported recipes at
all** — deterministically, with no model involved.

Both fields are written, each for its own consumer: `description` in upstream's
`Ingredients:` / `Instructions:` shape so the frame renders an imported recipe
exactly like a curated one, and `ingredients` as the structured list.

Parsing is pure and takes HTML, so the tests run against fixtures with no
network — the same rule the ICS ingest follows.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import socket
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

import httpx

#: Generous enough for a recipe page with its ads, small enough that a hostile
#: URL cannot stream us out of memory.
MAX_BYTES = 4 * 1024 * 1024

#: Recipe sites redirect (canonical host, AMP, trailing slash) but not deeply,
#: and every hop is re-checked against the SSRF rules.
MAX_REDIRECTS = 5

TIMEOUT = 15.0

#: Identifying rather than pretending to be a browser. Sites that block this are
#: telling us not to fetch them, and honouring that is cheaper than an arms race.
USER_AGENT = "skylight-local/1.0 (+recipe import)"

log = logging.getLogger("skylight_local")


class ImportError_(Exception):
    """The URL could not be turned into a recipe. Message is user-facing."""


class UnsafeURL(ImportError_):
    """Refused before any request was made. See `check_url`."""


@dataclass
class ImportedRecipe:
    name: str
    ingredients: list[str] = field(default_factory=list)
    instructions: list[str] = field(default_factory=list)
    description: Optional[str] = None
    servings: Optional[str] = None
    total_time: Optional[str] = None
    image: Optional[str] = None
    category: Optional[str] = None
    cuisine: Optional[str] = None
    source_url: Optional[str] = None
    #: True when a model read the page because it published no JSON-LD (#132).
    #: Carried through to the row so the UI can say the fields were inferred,
    #: and so a wrong ingredient is traceable to a guess rather than to a
    #: contract the site actually published.
    inferred: bool = False
    #: Which model did the inferring, for the same reason.
    inferred_by: Optional[str] = None


# ---------------------------------------------------------------------------
# JSON-LD extraction
# ---------------------------------------------------------------------------

class _JsonLdCollector(HTMLParser):
    """
    Collect the text of every `<script type="application/ld+json">`.

    `HTMLParser` rather than a regex because the contents are JSON, which is
    full of braces and quotes and newlines, and rather than a parser dependency
    because one script tag does not justify pulling in lxml.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self._capturing = False
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "script":
            return
        kind = {k.lower(): (v or "") for k, v in attrs}.get("type", "")
        if kind.strip().lower() == "application/ld+json":
            self._capturing = True
            self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._capturing:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._capturing:
            self._capturing = False
            self.blocks.append("".join(self._buffer))


def json_ld_blocks(html: str) -> list[Any]:
    """Every JSON-LD document on the page. Unparseable blocks are skipped."""
    collector = _JsonLdCollector()
    collector.feed(html)
    out: list[Any] = []
    for raw in collector.blocks:
        try:
            out.append(json.loads(raw.strip()))
        except ValueError:
            # A malformed block is common and is not a reason to fail the
            # import: pages often carry several, and only one has to be good.
            continue
    return out


def _types(node: Any) -> set[str]:
    raw = node.get("@type") if isinstance(node, dict) else None
    if isinstance(raw, str):
        return {raw.lower()}
    if isinstance(raw, list):
        return {str(t).lower() for t in raw}
    return set()


def find_recipe(documents: Iterable[Any]) -> Optional[dict]:
    """
    The first `Recipe` in any of the documents.

    Three shapes all occur: the document *is* the Recipe, the document is a list
    containing one, or it is a `@graph` of nodes with the Recipe among them.
    """
    stack: list[Any] = list(documents)
    while stack:
        node = stack.pop(0)
        if isinstance(node, list):
            stack = list(node) + stack
        elif isinstance(node, dict):
            if "recipe" in _types(node):
                return node
            graph = node.get("@graph")
            if isinstance(graph, list):
                stack = list(graph) + stack
    return None


# ---------------------------------------------------------------------------
# normalisation
# ---------------------------------------------------------------------------

def _text(value: Any) -> Optional[str]:
    """A scalar string out of the several shapes a field arrives in."""
    if value is None:
        return None
    if isinstance(value, str):
        return " ".join(value.split()) or None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        for item in value:
            got = _text(item)
            if got:
                return got
        return None
    if isinstance(value, dict):
        for key in ("name", "text", "url", "@id"):
            got = _text(value.get(key))
            if got:
                return got
    return None


def _strings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        cleaned = _text(value)
        return [cleaned] if cleaned else []
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            out.extend(_strings(item))
        return out
    got = _text(value)
    return [got] if got else []


def instructions_of(value: Any) -> list[str]:
    """
    Steps, flattened.

    `recipeInstructions` is a plain string on some sites, a list of strings on
    others, `HowToStep` objects on most, and `HowToSection`s wrapping those on
    the rest. All four occur commonly, so all four are handled rather than
    detected.

    A single string containing newlines is split on them — that is one site's
    way of expressing several steps, and keeping it as one blob would put the
    whole method on a single line.
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if "\n" in text:
            return [" ".join(line.split()) for line in text.splitlines()
                    if line.strip()]
        cleaned = _text(text)
        return [cleaned] if cleaned else []
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            out.extend(instructions_of(item))
        return out
    if isinstance(value, dict):
        if "howtosection" in _types(value):
            # A section's steps are the useful part; its name is a heading we
            # have nowhere to put, since `description` is a flat block.
            return instructions_of(value.get("itemListElement"))
        step = _text(value.get("text")) or _text(value.get("name"))
        return [step] if step else []
    return []


def to_description(ingredients: list[str], instructions: list[str]) -> str:
    """
    The body in upstream's shape.

    This is the whole reason import writes `description` as well as the
    structured column: the frame reads `description`, and
    `services.meals.recipe_sections` reads these exact headings, so an imported
    recipe renders identically to a curated one on both surfaces (#77).
    """
    parts: list[str] = []
    if ingredients:
        parts.append("Ingredients:\n" + "\n".join(f"- {i}" for i in ingredients))
    if instructions:
        parts.append("Instructions:\n"
                     + "\n".join(f"{n}. {s}" for n, s in enumerate(instructions, 1)))
    return "\n\n".join(parts)


def normalise(recipe: dict, source_url: Optional[str] = None) -> ImportedRecipe:
    name = _text(recipe.get("name")) or "Imported recipe"
    ingredients = _strings(recipe.get("recipeIngredient")
                           or recipe.get("ingredients"))
    return ImportedRecipe(
        name=name,
        ingredients=ingredients,
        instructions=instructions_of(recipe.get("recipeInstructions")),
        description=_text(recipe.get("description")),
        servings=_text(recipe.get("recipeYield")),
        total_time=_text(recipe.get("totalTime")),
        image=_text(recipe.get("image")),
        category=_text(recipe.get("recipeCategory")),
        cuisine=_text(recipe.get("recipeCuisine")),
        source_url=source_url,
    )


def parse(html: str, source_url: Optional[str] = None) -> ImportedRecipe:
    """HTML in, recipe out. Raises `ImportError_` if the page has no Recipe."""
    recipe = find_recipe(json_ld_blocks(html))
    if recipe is None:
        raise ImportError_(
            "No recipe data found on that page. It needs schema.org Recipe "
            "markup, which most recipe sites publish and most blogs do not.")
    got = normalise(recipe, source_url)
    if not got.ingredients and not got.instructions:
        raise ImportError_(
            "That page has recipe markup but no ingredients or steps in it.")
    return got


# ---------------------------------------------------------------------------
# fetching — see the SSRF note in #64
# ---------------------------------------------------------------------------

def check_url(url: str) -> str:
    """
    Refuse anything that could reach the local network, before a request is made.

    This container usually shares a network with other services, so a
    fetcher that will retrieve any URL a user pastes is a pivot into the whole
    network. Every hostname is resolved and **every** address it resolves to is
    checked: a name that returns one public and one private address is a
    rebinding attack, not a coincidence.

    Returns the URL unchanged so it can be used inline.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURL("Only http and https URLs can be imported.")
    if not parsed.hostname:
        raise UnsafeURL("That URL has no host in it.")

    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or
                                   (443 if parsed.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise UnsafeURL(f"Could not resolve {parsed.hostname}.")

    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (address.is_private or address.is_loopback or address.is_link_local
                or address.is_reserved or address.is_multicast
                or address.is_unspecified):
            raise UnsafeURL(
                f"{parsed.hostname} resolves to {address}, which is inside the "
                f"network. Only public addresses can be imported from.")
    return url


async def fetch(url: str, client: Optional[httpx.AsyncClient] = None) -> str:
    """
    Retrieve a page, with the guards #64 asks for.

    Redirects are followed by hand rather than by httpx so that each hop goes
    through `check_url` — following them automatically would let a public URL
    redirect to `127.0.0.1` and skip every check above.
    """
    owned = client is None
    client = client or httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False)
    try:
        seen = url
        for _ in range(MAX_REDIRECTS + 1):
            check_url(seen)
            response = await client.get(
                seen, headers={"User-Agent": USER_AGENT,
                               "Accept": "text/html,application/xhtml+xml"})
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    raise ImportError_("That page redirected to nowhere.")
                seen = str(response.next_request.url if response.next_request
                           else location)
                continue

            response.raise_for_status()
            body = response.content
            if len(body) > MAX_BYTES:
                raise ImportError_("That page is too large to import.")
            return body.decode(response.encoding or "utf-8", errors="replace")

        raise ImportError_("That URL redirected too many times.")
    except httpx.HTTPStatusError as exc:
        raise ImportError_(
            f"That page returned {exc.response.status_code}.") from exc
    except httpx.HTTPError as exc:
        raise ImportError_(f"Could not fetch that page: {exc}.") from exc
    finally:
        if owned:
            await client.aclose()




# ---------------------------------------------------------------------------
# model fallback — only for pages that publish nothing (#132)
# ---------------------------------------------------------------------------
#
# **JSON-LD is always tried first and a page that has it never reaches a
# model.** That is not a performance note, it is the accuracy argument: the
# markup is what the site asserts its recipe *is*, and a model reading the
# rendered page is guessing at the same thing more slowly and less reliably.
# This exists only because a page with no markup is otherwise a dead end, which
# is most food blogs.
#
# The fallback is *additive* to #64's decision, not a reversal of it: still no
# per-domain scrapers, still one code path, and the SSRF guards and `MAX_BYTES`
# are untouched — putting a model downstream changes nothing about which URLs
# we are willing to fetch.

#: Plenty for a recipe, and a bound on what a hostile page can spend of the
#: model's context. Recipes live near the top of the article; boilerplate,
#: comments and related-post rails are what gets cut.
MAX_MODEL_CHARS = 24_000

#: Long, because a local model on a modest box is doing real extraction work
#: here, and the alternative to waiting is a failed import.
MODEL_TIMEOUT = 120.0

#: Tags whose text is never part of a recipe. Dropped wholesale rather than
#: filtered afterwards, because their contents are noise by construction.
_SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "header", "footer",
              "form", "button", "aside", "iframe", "template"}

#: Where a block of text ends. Without these the page collapses into one run-on
#: line and an ingredient list becomes unreadable to the model as a list.
_BREAK_TAGS = {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
               "section", "article", "ul", "ol", "table", "figcaption"}

RECIPE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "ingredients": {"type": "array", "items": {"type": "string"}},
        "instructions": {"type": "array", "items": {"type": "string"}},
        "servings": {"type": "string"},
        "total_time": {"type": "string"},
    },
    "required": ["name", "ingredients", "instructions"],
}

PROMPT = """\
Extract the recipe from this web page.

Rules:
- Copy the ingredients and steps as written. Do not convert units, scale
  quantities, correct spelling, or tidy the wording.
- One ingredient per entry, including its quantity: "2 cups flour".
- One step per entry, in order. Drop step numbers themselves.
- Ignore navigation, adverts, comments, related recipes and the author's story.
- If the page is not a recipe, return an empty ingredients list rather than
  inventing one.

Page:
---
{text}
"""


class _VisibleText(HTMLParser):
    """
    The page as a reader sees it: no markup, no scripts, blocks kept apart.

    Deliberately crude. Anything cleverer is per-site HTML archaeology by
    another name, and the model is the thing that is supposed to cope with
    messy input — the job here is only to stop feeding it markup.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _BREAK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            # Never below zero: a stray `</script>` with no opener is common in
            # hand-written pages and must not unbalance everything after it.
            self._skip = max(0, self._skip - 1)
        elif tag in _BREAK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip and data.strip():
            self.parts.append(data.strip())


def visible_text(html: str, limit: int = MAX_MODEL_CHARS) -> str:
    """The readable text of a page, collapsed and truncated."""
    parser = _VisibleText()
    parser.feed(html)
    text = " ".join(parser.parts)
    lines = [ln.strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)[:limit]


async def from_model(session, household_id: int, html: str,
                     source_url: Optional[str] = None) -> Optional[ImportedRecipe]:
    """
    Ask the bound model to read a page that published no recipe markup.

    Returns `None` rather than raising for every failure — no model configured,
    model down, unreadable answer, nothing recipe-shaped on the page. The
    caller's next move is the same in all of those cases: report that the page
    could not be imported. Turning a missing Ollama box into a stack trace
    would make an optional enhancement look like a broken feature.
    """
    from ..llm import base as llm_base
    from . import llm as llm_service

    text = visible_text(html)
    if not text:
        return None

    try:
        completion = await llm_service.run(
            session, household_id=household_id,
            task=llm_base.LLMTask.RECIPE_IMPORT,
            prompt=PROMPT.format(text=text), schema=RECIPE_SCHEMA,
            timeout=MODEL_TIMEOUT)
    except llm_service.LLMConfigError:
        return None                       # nothing bound: not an error here
    except Exception as exc:              # noqa: BLE001 — a fallback may not raise
        log.info("recipe import: model failed for %r: %s: %s",
                 source_url, type(exc).__name__, exc)
        return None

    try:
        answer = json.loads(completion.text)
        name = _text(answer.get("name")) or "Imported recipe"
        ingredients = _strings(answer.get("ingredients"))
        instructions = _strings(answer.get("instructions"))
    except (TypeError, ValueError, AttributeError) as exc:
        log.info("recipe import: unreadable model answer for %r: %s",
                 source_url, exc)
        return None

    # The same floor the JSON-LD path applies. A model that returns a name and
    # nothing else has found an article about food, not a recipe, and saying so
    # beats storing an empty one.
    if not ingredients and not instructions:
        return None

    return ImportedRecipe(
        name=name,
        ingredients=ingredients,
        instructions=instructions,
        servings=_text(answer.get("servings")),
        total_time=_text(answer.get("total_time")),
        source_url=source_url,
        inferred=True,
        inferred_by=f"{completion.provider}/{completion.model}",
    )


async def from_url(url: str, client: Optional[httpx.AsyncClient] = None,
                   *, session=None, household_id: Optional[int] = None
                   ) -> ImportedRecipe:
    """
    Fetch and parse, falling back to a model only when the page has no markup.

    `session`/`household_id` are optional so the deterministic path stays
    callable with neither a database nor a model — which is what keeps the
    parser's tests pure, and what makes "JSON-LD first" structural rather than
    a rule somebody has to remember.
    """
    html = await fetch(url, client)
    try:
        return parse(html, source_url=url)
    except ImportError_ as no_markup:
        if session is None or household_id is None:
            raise
        got = await from_model(session, household_id, html, source_url=url)
        if got is None:
            # The original message names the real problem — the page publishes
            # no recipe markup. "The model could not read it" would send the
            # next person to the wrong place.
            raise no_markup
        return got
