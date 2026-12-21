/*
 * Recipes — the recipe box, with the editor the frame cannot offer.
 *
 * The ingredients preview is the same parse `add_to_grocery_list` performs, so
 * what you see is exactly what the button would add. That matters: the old
 * behaviour was to add nothing at all for a free-form description and report
 * success, which is how issue #27 happened. Here an unparseable recipe shows
 * an explicit warning *before* you press anything.
 *
 * A card opens the recipe (#77). The preview stays what it is — an answer to
 * "what would the button add" — and is not the recipe; the page behind the
 * card is.
 *
 * Two ways in: type one out, or paste a URL and let the server read the page's
 * recipe markup (#64). Import is the one that populates the structured
 * `ingredients` column, so an imported recipe's grocery list never has to be
 * guessed at from prose.
 */
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, type MealCategory, type Recipe } from "../api";
import {
  EmptyState, ErrorNote, Fab, IconButton, PageHead, tint,
} from "../components/ui";
import { RecipeDialog } from "../components/RecipeDialog";
import { ImportRecipeDialog } from "../components/ImportRecipeDialog";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import { LinkIcon, ListIcon, PencilIcon, TrashIcon } from "../components/icons";

export function RecipesScreen() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [editing, setEditing] = useState<Recipe | "new" | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [importing, setImporting] = useState(false);

  const recipes = useQuery({
    queryKey: ["recipes"], queryFn: () => api.get<Recipe[]>("/recipes"),
  });
  const categories = useQuery({
    queryKey: ["mealCategories"],
    queryFn: () => api.get<MealCategory[]>("/meals/categories"),
  });

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["recipes"] });
    queryClient.invalidateQueries({ queryKey: ["lists"] });
  };

  const remove = useMutation({
    mutationFn: (recipe: Recipe) => api.del(`/recipes/${recipe.id}`),
    onSuccess: invalidate,
  });

  const toGroceries = useMutation({
    mutationFn: (recipe: Recipe) =>
      api.post<{ added: number }>(`/recipes/${recipe.id}/add_to_grocery_list`),
    onSuccess: (result) => {
      setNote(`Added ${result.added} ${result.added === 1 ? "item" : "items"} `
              + "to the grocery list.");
      invalidate();
    },
  });

  const rows = recipes.data ?? [];
  const categoryOf = (id: number | null) =>
    (categories.data ?? []).find((c) => c.id === id);

  return (
    <>
      <PageHead title="Recipes">
        <IconButton icon={<LinkIcon />} label="Import from URL"
                    onClick={() => { setNote(null); setImporting(true); }} />
      </PageHead>
      <ErrorNote error={recipes.error ?? remove.error ?? toGroceries.error} />
      {note ? <div className="banner">{note}</div> : null}

      {rows.length === 0 && !recipes.isLoading ? (
        <EmptyState
          emoji="📖"
          action={
            <div className="actions" style={{ justifyContent: "center" }}>
              <button className="btn" onClick={() => setImporting(true)}>
                Import from URL
              </button>
              <button className="btn primary" onClick={() => setEditing("new")}>
                Add Recipe
              </button>
            </div>
          }
        >
          Everything you cook, in one place.
        </EmptyState>
      ) : (
        <div className="grid-cards">
          {rows.map((recipe) => {
            const category = categoryOf(recipe.meal_category_id);
            const colour = category?.color ?? "#E5A263";
            return (
              <section key={recipe.id} className="card recipe-card"
                       style={{ background: tint(colour, 0.12) }}
                       onClick={() => navigate(`/recipes/${recipe.id}`)}>
                <div className="row" style={{ background: "transparent", padding: 0 }}>
                  <div className="grow">
                    {/* A real link as well as the card click: keyboard reach,
                        middle-click, and something for a screen reader to
                        announce as navigation. */}
                    <h3>
                      <Link to={`/recipes/${recipe.id}`}
                            onClick={(e) => e.stopPropagation()}>
                        {recipe.summary}
                      </Link>
                    </h3>
                    {category ? (
                      <span className="pill"
                            style={{ background: tint(colour, 0.4) }}>
                        {category.label}
                      </span>
                    ) : null}
                    {/* The page published no recipe markup, so a model read it
                        off the rendered text (#132). Worth saying: "the site
                        stated this" and "a model thought this" deserve
                        different amounts of trust from whoever is cooking. */}
                    {recipe.inferred ? (
                      <span className="pill" title={recipe.inferred_by
                              ? `Read by ${recipe.inferred_by}`
                              : "Read by a model"}>
                        Inferred
                      </span>
                    ) : null}
                  </div>
                  {/* The menu lives inside the card, so its clicks must not
                      also open the recipe under the user's finger. */}
                  <span role="presentation" onClick={(e) => e.stopPropagation()}>
                    <OverflowMenu label={`Actions for ${recipe.summary}`}>
                      {(close) => (
                        <>
                          <MenuItem icon={<PencilIcon width={18} height={18} />}
                                    onClick={() => { close(); setEditing(recipe); }}>
                            Edit
                          </MenuItem>
                          <MenuItem icon={<ListIcon width={18} height={18} />}
                                    onClick={() => {
                                      close(); setNote(null);
                                      toGroceries.mutate(recipe);
                                    }}>
                            Add to grocery list
                          </MenuItem>
                          <MenuItem danger
                                    icon={<TrashIcon width={18} height={18} />}
                                    onClick={() => {
                                      close(); remove.mutate(recipe);
                                    }}>
                            Delete
                          </MenuItem>
                        </>
                      )}
                    </OverflowMenu>
                  </span>
                </div>

                <div style={{ marginTop: 12 }}>
                  {recipe.parsed_ingredients.length ? (
                    <ul className="ingredients">
                      {recipe.parsed_ingredients.map((item, i) => (
                        <li key={i}>{item}</li>
                      ))}
                    </ul>
                  ) : (
                    <div className="faint">
                      No ingredients could be read — "Add to grocery list" will
                      not work until there is an <code>Ingredients:</code>{" "}
                      section.
                    </div>
                  )}
                </div>
              </section>
            );
          })}
        </div>
      )}

      <Fab onClick={() => setEditing("new")} label="Add recipe" />

      {importing ? (
        <ImportRecipeDialog
          onClose={() => setImporting(false)}
          onImported={() => { invalidate(); setImporting(false); }}
        />
      ) : null}

      {editing ? (
        <RecipeDialog
          recipe={editing === "new" ? null : editing}
          categories={categories.data ?? []}
          onClose={() => setEditing(null)}
          onSaved={() => { invalidate(); setEditing(null); }}
        />
      ) : null}
    </>
  );
}
