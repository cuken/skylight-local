/*
 * Reading a recipe.
 *
 * The case worth protecting is the free-form one. #27 taught us to fail loudly
 * when a recipe cannot be parsed *into a shopping list*; the trap when adding
 * this screen is to carry that rule over to reading, and show someone a warning
 * where their recipe should be. A recipe you typed yourself must open and be
 * legible whether or not a parser can section it.
 */
import { describe, expect, it } from "vitest";
import { Route, Routes } from "react-router-dom";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { RecipeDetailScreen } from "./RecipeDetail";
import { RecipesScreen } from "./Recipes";
import { ApiFailure, mockApi, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

const PIZZA = {
  id: 7,
  summary: "Pizza",
  description: "Ingredients:\n- Dough\n- Cheese\n\nInstructions:\n1. Bake it.",
  ingredients: null,
  parsed_ingredients: ["Dough", "Cheese"],
  sections: [
    { heading: "Ingredients", kind: "ingredients", items: ["Dough", "Cheese"] },
    { heading: "Instructions", kind: "steps", items: ["Bake it.", "Eat it."] },
  ],
  meal_category_id: 1,
};

const VIBES = {
  id: 8,
  summary: "Vibes",
  description: "Just wing it, honestly.",
  ingredients: null,
  parsed_ingredients: [],
  sections: [{ heading: null, kind: "other",
               items: ["Just wing it, honestly.", "", "Tip: don't burn it."] }],
  meal_category_id: null,
};

const CATEGORIES = [{ id: 1, label: "Dinner", color: "#C05B4D",
                      enabled: true, position: 0 }];

function server(recipe: unknown, extra: Record<string, unknown> = {}) {
  signedIn();
  return mockApi({
    "/meals/categories": CATEGORIES,
    [`/recipes/${(recipe as { id: number }).id}`]: recipe,
    ...extra,
  });
}

function renderDetail(id: number) {
  return renderScreen(
    <Routes>
      <Route path="/recipes/:recipeId" element={<RecipeDetailScreen />} />
    </Routes>,
    { route: `/recipes/${id}` },
  );
}

describe("RecipeDetail", () => {
  it("shows the ingredients and the method, both of them", async () => {
    server(PIZZA);
    renderDetail(PIZZA.id);

    expect(await screen.findByRole("heading", { name: "Pizza" }))
      .toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Ingredients" }))
      .toBeInTheDocument();
    // The method is the whole point of the screen: it existed only inside the
    // edit form's textarea before #77.
    expect(screen.getByRole("heading", { name: "Instructions" }))
      .toBeInTheDocument();

    for (const text of ["Dough", "Cheese", "Bake it.", "Eat it."]) {
      expect(screen.getByText(text)).toBeInTheDocument();
    }
  });

  it("renders steps as an ordered list and ingredients as a plain one", async () => {
    server(PIZZA);
    const { container } = renderDetail(PIZZA.id);

    await screen.findByText("Bake it.");
    const ol = container.querySelector("ol.recipe-steps") as HTMLElement;
    const ul = container.querySelector("ul.recipe-ingredients") as HTMLElement;

    expect(within(ol).getAllByRole("listitem").map((li) => li.textContent))
      .toEqual(["Bake it.", "Eat it."]);
    expect(within(ul).getAllByRole("listitem").map((li) => li.textContent))
      .toEqual(["Dough", "Cheese"]);
  });

  it("shows a free-form recipe as written rather than warning about it", async () => {
    server(VIBES);
    const { container } = renderDetail(VIBES.id);

    const prose = await waitFor(() => {
      const el = container.querySelector(".recipe-prose");
      if (!el) throw new Error("not yet");
      return el as HTMLElement;
    });

    // Line breaks are the only structure this text has, so they are preserved.
    expect(prose.textContent)
      .toBe("Just wing it, honestly.\n\nTip: don't burn it.");
    // #27's warning belongs on the grocery-list button, not on reading.
    expect(screen.queryByText(/no ingredients could be read/i)).toBeNull();
  });

  it("offers the recipe's actions, so the page is not a dead end", async () => {
    const api = server(PIZZA, {
      "POST /recipes/7/add_to_grocery_list": { added: 2 },
    });
    renderDetail(PIZZA.id);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for pizza/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /grocery list/i }));

    expect(await screen.findByText(/added 2 items/i)).toBeInTheDocument();
    expect(api.lastCall("POST", "/recipes/7/add_to_grocery_list")).toBeDefined();
  });

  it("can edit without leaving the page", async () => {
    server(PIZZA, { "PATCH /recipes/7": { ...PIZZA, summary: "Deep dish" } });
    renderDetail(PIZZA.id);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for pizza/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /edit/i }));

    // The editor is the same one the list uses, pre-filled from this recipe.
    expect((await screen.findByLabelText(/name/i) as HTMLInputElement).value)
      .toBe("Pizza");
    // Exact: the dialog itself is labelled "Edit recipe".
    expect((screen.getByLabelText("Recipe") as HTMLTextAreaElement).value)
      .toContain("Instructions:");
  });
});

describe("Recipes list", () => {
  it("opens the recipe when the card is clicked", async () => {
    signedIn();
    mockApi({ "/recipes": [PIZZA], "/meals/categories": CATEGORIES,
              "/recipes/7": PIZZA });

    renderScreen(
      <Routes>
        <Route path="/recipes" element={<RecipesScreen />} />
        <Route path="/recipes/:recipeId" element={<RecipeDetailScreen />} />
      </Routes>,
      { route: "/recipes" },
    );

    const title = await screen.findByRole("link", { name: "Pizza" });
    await userEvent.click(title.closest("section") as HTMLElement);

    expect(await screen.findByRole("heading", { name: "Instructions" }))
      .toBeInTheDocument();
  });

  it("does not open the recipe when the overflow menu is used", async () => {
    // The menu sits inside the card; without stopping propagation, opening it
    // would navigate away from the list under the user's finger.
    signedIn();
    mockApi({ "/recipes": [PIZZA], "/meals/categories": CATEGORIES,
              "/recipes/7": PIZZA });

    renderScreen(
      <Routes>
        <Route path="/recipes" element={<RecipesScreen />} />
        <Route path="/recipes/:recipeId" element={<RecipeDetailScreen />} />
      </Routes>,
      { route: "/recipes" },
    );

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for pizza/i }));

    expect(screen.getByRole("menuitem", { name: /edit/i })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Instructions" })).toBeNull();
  });
});

describe("Importing a recipe", () => {
  const IMPORTED = { ...PIZZA, id: 12, summary: "Margherita" };

  function renderRecipes(routes: Record<string, unknown>) {
    signedIn();
    const api = mockApi({
      "/recipes": [], "/meals/categories": CATEGORIES, ...routes,
    });
    renderScreen(
      <Routes>
        <Route path="/recipes" element={<RecipesScreen />} />
        <Route path="/recipes/:recipeId" element={<RecipeDetailScreen />} />
      </Routes>,
      { route: "/recipes" },
    );
    return api;
  }

  it("posts the pasted URL and opens what came back", async () => {
    const api = renderRecipes({
      "POST /recipes/import": IMPORTED,
      "/recipes/12": IMPORTED,
    });

    await userEvent.click(
      await screen.findByRole("button", { name: /import from url/i }));
    await userEvent.type(await screen.findByLabelText(/recipe url/i),
                         "https://example.com/pizza");
    await userEvent.click(screen.getByRole("button", { name: "Import" }));

    // Lands on the imported recipe, not back on the list: importing is an act
    // of intent about one recipe.
    expect(await screen.findByRole("heading", { name: "Margherita" }))
      .toBeInTheDocument();
    expect(api.lastCall("POST", "/recipes/import")?.body)
      .toEqual({ url: "https://example.com/pizza" });
  });

  it("shows the server's reason when a page has no recipe data", async () => {
    // The 422 the SSRF guard and the parser both answer with — the message is
    // the whole value, so it has to reach the screen rather than becoming
    // "something went wrong".
    renderRecipes({
      "POST /recipes/import": new ApiFailure(
        422, "unprocessable",
        "No recipe data found on that page.", "url"),
    });

    await userEvent.click(
      await screen.findByRole("button", { name: /import from url/i }));
    await userEvent.type(await screen.findByLabelText(/recipe url/i),
                         "https://example.com/blog");
    await userEvent.click(screen.getByRole("button", { name: "Import" }));

    expect(await screen.findByText(/no recipe data found/i)).toBeInTheDocument();
    // Still open, so the URL can be corrected rather than retyped.
    expect(screen.getByLabelText(/recipe url/i)).toBeInTheDocument();
  });

  it("offers import from the empty state, where it is most useful", async () => {
    renderRecipes({});
    expect(await screen.findByRole("button", { name: "Import from URL" }))
      .toBeInTheDocument();
  });
});

describe("an inferred recipe says so (#132)", () => {
  it("marks a recipe a model read off a page with no markup", async () => {
    server({ ...PIZZA, inferred: true, inferred_by: "ollama/gemma4:12b" });
    renderDetail(PIZZA.id);
    const badge = await screen.findByText("Inferred");
    expect(badge.getAttribute("title")).toContain("ollama/gemma4:12b");
  });

  it("says nothing for a recipe parsed from the site's own markup", async () => {
    /*
     * The badge has to mean something. On every recipe it is decoration; only
     * on the guessed ones does it tell you to check the quantities.
     */
    server({ ...PIZZA, inferred: false, inferred_by: null });
    renderDetail(PIZZA.id);
    await screen.findByRole("heading", { name: "Pizza" });
    expect(screen.queryByText("Inferred")).toBeNull();
  });
});
