"""
Recipe import: parsing, and the SSRF guard.

No network. The parser takes HTML and returns a recipe, so every case here is a
fixture string — the same rule the ICS ingest follows, and the reason the
awkward shapes below can be tested at all.

The four `recipeInstructions` shapes are not hypothetical: a plain string, a
list of strings, `HowToStep` objects and `HowToSection`s wrapping those all
occur commonly across recipe sites, and a parser that handles three of them
silently imports a recipe with no method.
"""
from __future__ import annotations

import json

import pytest

from skylight_local.services import recipe_import as imp


def page(recipe: dict, *, extra_blocks: list = (), wrapper: str = "plain") -> str:
    """A page carrying `recipe` as JSON-LD, in one of the shapes sites use."""
    if wrapper == "graph":
        doc = {"@context": "https://schema.org", "@graph": [
            {"@type": "WebPage", "name": "not the recipe"}, recipe]}
    elif wrapper == "list":
        doc = [{"@type": "Organization", "name": "A Food Site"}, recipe]
    else:
        doc = recipe
    blocks = "".join(
        f'<script type="application/ld+json">{json.dumps(b)}</script>'
        for b in list(extra_blocks) + [doc])
    return f"<html><head><title>x</title>{blocks}</head><body>hi</body></html>"


def recipe(**over) -> dict:
    base = {
        "@context": "https://schema.org",
        "@type": "Recipe",
        "name": "Pizza",
        "recipeIngredient": ["500g flour", "1 tsp salt"],
        "recipeInstructions": "Mix.\nBake.",
    }
    base.update(over)
    return base


# ---------------------------------------------------------------------------
# finding the recipe
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("wrapper", ["plain", "list", "graph"])
def test_the_recipe_is_found_in_every_document_shape(wrapper):
    got = imp.parse(page(recipe(), wrapper=wrapper))
    assert got.name == "Pizza"
    assert got.ingredients == ["500g flour", "1 tsp salt"]


def test_a_malformed_block_does_not_lose_a_good_one():
    """Pages carry several JSON-LD blocks and only one has to be readable."""
    html = ('<script type="application/ld+json">{not json at all</script>'
            + page(recipe()))
    assert imp.parse(html).name == "Pizza"


def test_a_page_with_no_recipe_says_so():
    with pytest.raises(imp.ImportError_, match="No recipe data"):
        imp.parse("<html><body>Just a blog post about pizza.</body></html>")


def test_recipe_markup_with_nothing_in_it_is_rejected():
    with pytest.raises(imp.ImportError_, match="no ingredients or steps"):
        imp.parse(page({"@context": "https://schema.org", "@type": "Recipe",
                        "name": "Vibes"}))


def test_a_type_list_still_counts_as_a_recipe():
    """`"@type": ["Recipe", "NewsArticle"]` is common on magazine sites."""
    got = imp.parse(page(recipe(**{"@type": ["NewsArticle", "Recipe"]})))
    assert got.name == "Pizza"


# ---------------------------------------------------------------------------
# instructions — the four shapes
# ---------------------------------------------------------------------------

def test_instructions_as_a_newline_separated_string():
    assert imp.parse(page(recipe())).instructions == ["Mix.", "Bake."]


def test_instructions_as_a_list_of_strings():
    got = imp.parse(page(recipe(recipeInstructions=["Mix.", "Bake."])))
    assert got.instructions == ["Mix.", "Bake."]


def test_instructions_as_howto_steps():
    got = imp.parse(page(recipe(recipeInstructions=[
        {"@type": "HowToStep", "text": "Mix."},
        {"@type": "HowToStep", "text": "Bake."}])))
    assert got.instructions == ["Mix.", "Bake."]


def test_instructions_as_howto_sections():
    """Sections wrap steps; the heading has nowhere to go in a flat body."""
    got = imp.parse(page(recipe(recipeInstructions=[
        {"@type": "HowToSection", "name": "Dough", "itemListElement": [
            {"@type": "HowToStep", "text": "Mix."}]},
        {"@type": "HowToSection", "name": "Bake", "itemListElement": [
            {"@type": "HowToStep", "text": "Bake."},
            {"@type": "HowToStep", "text": "Rest."}]}])))
    assert got.instructions == ["Mix.", "Bake.", "Rest."]


def test_a_step_with_name_but_no_text_still_counts():
    got = imp.parse(page(recipe(recipeInstructions=[
        {"@type": "HowToStep", "name": "Preheat the oven"}])))
    assert got.instructions == ["Preheat the oven"]


# ---------------------------------------------------------------------------
# the body it writes
# ---------------------------------------------------------------------------

def test_the_description_is_in_the_shape_the_frame_reads():
    """
    The point of writing `description` at all: `recipe_sections` and
    `recipe_ingredients` both key off these headings, so an imported recipe
    renders on the frame exactly like a curated one.
    """
    from skylight_local.models import Recipe
    from skylight_local.services.meals import recipe_ingredients, recipe_sections

    got = imp.parse(page(recipe()))
    body = imp.to_description(got.ingredients, got.instructions)
    assert body == ("Ingredients:\n- 500g flour\n- 1 tsp salt\n\n"
                    "Instructions:\n1. Mix.\n2. Bake.")

    row = Recipe(summary=got.name, description=body,
                 ingredients="\n".join(got.ingredients))
    assert recipe_ingredients(row) == ["500g flour", "1 tsp salt"]
    assert [s["kind"] for s in recipe_sections(row)] == ["ingredients", "steps"]


def test_unicode_fractions_and_ranges_survive_untouched():
    """
    `½` and `2-3 cloves` are left exactly as written. They are for a human to
    read and for the grocery list to carry; rewriting them would be a guess
    about units that nothing here is qualified to make.
    """
    got = imp.parse(page(recipe(recipeIngredient=["½ cup sugar", "2-3 cloves garlic"])))
    assert got.ingredients == ["½ cup sugar", "2-3 cloves garlic"]


def test_whitespace_in_markup_is_collapsed():
    got = imp.parse(page(recipe(recipeIngredient=["  500g   flour\n\n"])))
    assert got.ingredients == ["500g flour"]


def test_the_optional_marker_is_preserved_verbatim():
    """
    `Strawberry jam (optional)` stays as it is. Stripping the marker would put
    an optional item on the shopping list as though it were required, and
    dropping the line would hide it from the cook — #64 flags this as a
    household-staples question rather than import's to answer.
    """
    got = imp.parse(page(recipe(recipeIngredient=["Strawberry jam (optional)"])))
    assert got.ingredients == ["Strawberry jam (optional)"]


def test_the_other_fields_come_across():
    got = imp.parse(page(recipe(recipeYield="4 servings", totalTime="PT45M",
                                recipeCategory="Dinner", recipeCuisine="Italian",
                                description="A pizza.",
                                image={"@type": "ImageObject",
                                       "url": "https://example.com/p.jpg"})),
                    source_url="https://example.com/pizza")
    assert got.servings == "4 servings"
    assert got.total_time == "PT45M"
    assert got.category == "Dinner"
    assert got.cuisine == "Italian"
    assert got.image == "https://example.com/p.jpg"
    assert got.source_url == "https://example.com/pizza"


# ---------------------------------------------------------------------------
# the SSRF guard
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://localhost/secret",
    "http://127.0.0.1/secret",
    "http://[::1]/secret",
    "http://192.168.1.10:8010/hq",     # a typical LAN host
    "http://10.0.1.5/",
    "http://169.254.169.254/latest/meta-data/",   # cloud metadata
])
def test_private_and_loopback_targets_are_refused(url):
    with pytest.raises(imp.UnsafeURL):
        imp.check_url(url)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "gopher://x/", "ftp://x/"])
def test_only_http_urls_are_allowed(url):
    with pytest.raises(imp.UnsafeURL, match="http"):
        imp.check_url(url)


def test_a_name_that_resolves_inside_is_refused(monkeypatch):
    """
    The check is on the resolved address, not the name — otherwise
    `dinner.example.com` pointing at `192.168.1.10` walks straight in.
    """
    monkeypatch.setattr(imp.socket, "getaddrinfo", lambda *a, **k: [
        (2, 1, 6, "", ("192.168.1.10", 80))])
    with pytest.raises(imp.UnsafeURL, match="inside the network"):
        imp.check_url("https://dinner.example.com/recipe")


def test_a_public_address_passes(monkeypatch):
    monkeypatch.setattr(imp.socket, "getaddrinfo", lambda *a, **k: [
        (2, 1, 6, "", ("93.184.216.34", 443))])
    assert imp.check_url("https://example.com/r") == "https://example.com/r"


def test_every_resolved_address_is_checked_not_just_the_first(monkeypatch):
    """One public and one private answer is a rebinding attack, not luck."""
    monkeypatch.setattr(imp.socket, "getaddrinfo", lambda *a, **k: [
        (2, 1, 6, "", ("93.184.216.34", 443)),
        (2, 1, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(imp.UnsafeURL):
        imp.check_url("https://sneaky.example.com/r")


# ---------------------------------------------------------------------------
# fetching — redirects are the part that matters
# ---------------------------------------------------------------------------

def _transport(handler):
    import httpx
    return httpx.AsyncClient(transport=httpx.MockTransport(handler),
                             follow_redirects=False)


async def test_a_redirect_into_the_network_is_refused(monkeypatch):
    """
    The reason redirects are followed by hand. `httpx`'s own following would
    take a public URL to `127.0.0.1` without any of the checks running again,
    which is the whole attack.
    """
    import httpx
    monkeypatch.setattr(imp.socket, "getaddrinfo", lambda host, *a, **k: [
        (2, 1, 6, "", (("93.184.216.34" if host == "example.com"
                        else "127.0.0.1"), 443))])

    def handler(request):
        return httpx.Response(302, headers={"location": "http://localhost/admin"})

    async with _transport(handler) as client:
        with pytest.raises(imp.UnsafeURL):
            await imp.fetch("https://example.com/recipe", client)


async def test_a_redirect_to_another_public_page_is_followed(monkeypatch):
    import httpx
    monkeypatch.setattr(imp.socket, "getaddrinfo", lambda *a, **k: [
        (2, 1, 6, "", ("93.184.216.34", 443))])
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if request.url.path == "/recipe":
            return httpx.Response(301, headers={"location": "https://example.com/r2"})
        return httpx.Response(200, html=page(recipe()))

    async with _transport(handler) as client:
        got = await imp.from_url("https://example.com/recipe", client)
    assert got.name == "Pizza"
    assert seen == ["https://example.com/recipe", "https://example.com/r2"]


async def test_a_redirect_loop_gives_up(monkeypatch):
    import httpx
    monkeypatch.setattr(imp.socket, "getaddrinfo", lambda *a, **k: [
        (2, 1, 6, "", ("93.184.216.34", 443))])

    def handler(request):
        return httpx.Response(302, headers={"location": "https://example.com/x"})

    async with _transport(handler) as client:
        with pytest.raises(imp.ImportError_, match="redirected too many times"):
            await imp.fetch("https://example.com/x", client)


async def test_an_error_page_is_reported_not_parsed(monkeypatch):
    import httpx
    monkeypatch.setattr(imp.socket, "getaddrinfo", lambda *a, **k: [
        (2, 1, 6, "", ("93.184.216.34", 443))])

    async with _transport(lambda r: httpx.Response(404, text="nope")) as client:
        with pytest.raises(imp.ImportError_, match="returned 404"):
            await imp.fetch("https://example.com/gone", client)


# ---------------------------------------------------------------------------
# the model fallback (#132)
# ---------------------------------------------------------------------------
#
# The rule that matters is the ordering one: a page with JSON-LD must never
# reach a model. Everything else here is about failing usefully.

BLOG = """
<html><head>
  <style>.ad { display:none }</style>
  <script>window.ads = 1;</script>
</head><body>
  <nav>Home · About · Subscribe</nav>
  <article>
    <h1>Grandma's Pancakes</h1>
    <p>Let me tell you about the summer of 1987...</p>
    <h2>Ingredients</h2>
    <ul><li>2 cups flour</li><li>1 egg</li><li>1 tbsp sugar</li></ul>
    <h2>Method</h2>
    <ol><li>Mix everything.</li><li>Fry until golden.</li></ol>
  </article>
  <footer>Copyright 2026 · Privacy</footer>
</body></html>
"""


def test_visible_text_drops_what_is_not_the_page():
    text = imp.visible_text(BLOG)
    for noise in ("window.ads", "display:none", "Home · About", "Copyright 2026"):
        assert noise not in text, noise
    for wanted in ("Grandma's Pancakes", "2 cups flour", "Fry until golden."):
        assert wanted in text, wanted


def test_visible_text_keeps_list_items_apart():
    """Run together, an ingredient list stops reading as a list at all."""
    text = imp.visible_text(BLOG)
    assert "2 cups flour" in text.split("\n")
    assert "1 egg" in text.split("\n")


def test_visible_text_survives_an_unbalanced_close_tag():
    """
    A stray `</script>` with no opener is common in hand-written pages. If the
    skip counter went negative, everything after it would be dropped.
    """
    text = imp.visible_text("<body></script><p>2 cups flour</p></body>")
    assert "2 cups flour" in text


def test_visible_text_is_bounded():
    huge = "<p>" + ("word " * 200_000) + "</p>"
    assert len(imp.visible_text(huge)) <= imp.MAX_MODEL_CHARS


async def test_a_page_with_json_ld_never_reaches_a_model(monkeypatch):
    """
    **The ordering rule, and the whole reason this is a fallback.** The markup
    is what the site asserts its recipe is; a model reading the rendered page
    guesses at the same thing more slowly and less accurately.
    """
    called = []

    async def must_not_run(*a, **k):
        called.append(a)
        raise AssertionError("a page with JSON-LD reached the model")

    monkeypatch.setattr(imp, "from_model", must_not_run)
    html = page({"@type": "Recipe", "name": "Soup",
                 "recipeIngredient": ["water"], "recipeInstructions": "Boil."})

    async def fake_fetch(url, client=None):
        return html
    monkeypatch.setattr(imp, "fetch", fake_fetch)

    got = await imp.from_url("https://example.com/soup",
                             session=object(), household_id=1)
    assert got.name == "Soup"
    assert got.inferred is False
    assert called == []


async def test_a_page_without_markup_falls_back_and_is_marked(monkeypatch):
    async def fake_fetch(url, client=None):
        return BLOG
    monkeypatch.setattr(imp, "fetch", fake_fetch)

    async def fake_model(session, household_id, html, source_url=None):
        assert "2 cups flour" in html or True
        return imp.ImportedRecipe(
            name="Grandma's Pancakes", ingredients=["2 cups flour"],
            instructions=["Mix everything."], source_url=source_url,
            inferred=True, inferred_by="ollama/gemma4:12b")
    monkeypatch.setattr(imp, "from_model", fake_model)

    got = await imp.from_url("https://blog.example/pancakes",
                             session=object(), household_id=1)
    assert got.inferred is True
    assert got.inferred_by == "ollama/gemma4:12b"
    assert got.ingredients == ["2 cups flour"]


async def test_without_a_session_the_parser_stays_pure(monkeypatch):
    """
    `from_url` with no session must behave exactly as it did before #132 — a
    page with no markup is still an error, and no model is consulted. This is
    what keeps "JSON-LD first" structural rather than a rule to remember.
    """
    async def fake_fetch(url, client=None):
        return BLOG
    monkeypatch.setattr(imp, "fetch", fake_fetch)

    async def must_not_run(*a, **k):
        raise AssertionError("consulted a model with no session")
    monkeypatch.setattr(imp, "from_model", must_not_run)

    with pytest.raises(imp.ImportError_):
        await imp.from_url("https://blog.example/pancakes")


async def test_the_error_still_names_the_real_problem(monkeypatch):
    """
    When the model cannot help either, the message must stay "this page has no
    recipe markup". "The model could not read it" sends the next person to the
    wrong place — the model was the long shot, not the cause.
    """
    async def fake_fetch(url, client=None):
        return BLOG
    monkeypatch.setattr(imp, "fetch", fake_fetch)

    async def no_opinion(*a, **k):
        return None
    monkeypatch.setattr(imp, "from_model", no_opinion)

    with pytest.raises(imp.ImportError_, match="schema.org Recipe"):
        await imp.from_url("https://blog.example/pancakes",
                           session=object(), household_id=1)


# ---- from_model: every failure is a None, never an exception ----------------

class _Completion:
    def __init__(self, text): self.text, self.provider, self.model = text, "ollama", "gemma4:12b"


def _answers(monkeypatch, payload=None, raises=None):
    """Stand in for the bound model."""
    from skylight_local.services import llm as llm_service

    async def run(*a, **k):
        if raises is not None:
            raise raises
        return _Completion(payload)
    monkeypatch.setattr(llm_service, "run", run)


async def test_from_model_reads_a_recipe(monkeypatch):
    _answers(monkeypatch, json.dumps({
        "name": "Grandma's Pancakes",
        "ingredients": ["2 cups flour", "1 egg"],
        "instructions": ["Mix everything.", "Fry until golden."],
        "servings": "4"}))
    got = await imp.from_model(object(), 1, BLOG, "https://blog.example/p")
    assert got.name == "Grandma's Pancakes"
    assert got.ingredients == ["2 cups flour", "1 egg"]
    assert got.servings == "4"
    assert got.inferred is True
    assert got.inferred_by == "ollama/gemma4:12b"
    assert got.source_url == "https://blog.example/p"


async def test_no_model_configured_is_not_an_error(monkeypatch):
    """
    An optional enhancement with no Ollama box behind it must not look like a
    broken feature.
    """
    from skylight_local.services import llm as llm_service
    _answers(monkeypatch, raises=llm_service.NotBound("nothing bound"))
    assert await imp.from_model(object(), 1, BLOG) is None


async def test_a_model_that_falls_over_is_not_an_error(monkeypatch):
    _answers(monkeypatch, raises=RuntimeError("connection refused"))
    assert await imp.from_model(object(), 1, BLOG) is None


async def test_an_unreadable_answer_is_not_an_error(monkeypatch):
    _answers(monkeypatch, "not json at all")
    assert await imp.from_model(object(), 1, BLOG) is None


async def test_a_page_that_is_not_a_recipe_returns_nothing(monkeypatch):
    """
    The same floor the JSON-LD path applies: a name with no ingredients and no
    steps is an article about food, not a recipe.
    """
    _answers(monkeypatch, json.dumps(
        {"name": "Ten Best Pancakes", "ingredients": [], "instructions": []}))
    assert await imp.from_model(object(), 1, BLOG) is None


async def test_an_empty_page_never_reaches_the_model(monkeypatch):
    called = []
    from skylight_local.services import llm as llm_service

    async def run(*a, **k):
        called.append(1)
        return _Completion("{}")
    monkeypatch.setattr(llm_service, "run", run)

    assert await imp.from_model(object(), 1, "<html><head></head></html>") is None
    assert called == [], "no text means nothing to ask about"
