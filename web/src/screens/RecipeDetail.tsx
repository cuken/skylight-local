/*
 * One recipe, as a page you can cook from.
 *
 * A page rather than a dialog, for the same reason `EventDetail` is one: you
 * stay on it for half an hour with wet hands, and it has to survive a reload
 * and be worth linking to.
 *
 * The body comes from the server pre-sectioned (`sections`), so the headings
 * are read in exactly one place — `services/meals.py` — rather than here as
 * well. Everything the server could not classify arrives as an `other` block
 * and is rendered as written: a recipe typed as prose is still a recipe, and
 * "we could not parse it" is not a reason to refuse to show it (#77).
 */
import { useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  ApiError, api, type MealCategory, type Recipe, type RecipeSection,
} from "../api";
import { Dialog, ErrorNote, tint } from "../components/ui";
import { RecipeDialog } from "../components/RecipeDialog";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import { ChevronLeft, ListIcon, PencilIcon, TrashIcon } from "../components/icons";

export function RecipeDetailScreen() {
  const { recipeId } = useParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const id = Number(recipeId);

  const [editing, setEditing] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  const recipe = useQuery({
    queryKey: ["recipe", id],
    queryFn: () => api.get<Recipe>(`/recipes/${id}`),
    enabled: Number.isFinite(id),
  });
  const categories = useQuery({
    queryKey: ["mealCategories"],
    queryFn: () => api.get<MealCategory[]>("/meals/categories"),
  });

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["recipe", id] });
    queryClient.invalidateQueries({ queryKey: ["recipes"] });
    queryClient.invalidateQueries({ queryKey: ["lists"] });
  };

  const toGroceries = useMutation({
    mutationFn: () => api.post<{ added: number }>(
      `/recipes/${id}/add_to_grocery_list`),
    onSuccess: (result) => {
      setNote(`Added ${result.added} ${result.added === 1 ? "item" : "items"} `
              + "to the grocery list.");
      invalidate();
    },
  });

  const remove = useMutation({
    mutationFn: () => api.del(`/recipes/${id}`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["recipes"] });
      navigate("/recipes");
    },
  });

  const data = recipe.data;
  const category = (categories.data ?? [])
    .find((c) => c.id === data?.meal_category_id);

  return (
    <>
      <div className="page-head">
        <button className="back" aria-label="Back"
                onClick={() => navigate("/recipes")}>
          <ChevronLeft width={20} height={20} />
        </button>
        <h1 className="grow" style={{ flex: 1 }}>{data?.summary ?? "…"}</h1>
        {/* Said where it is read from, not only where it is chosen (#132): a
            wrong quantity is noticed while cooking, and knowing it was a guess
            rather than the site's own markup is what tells you to check. */}
        {data?.inferred ? (
          <span className="pill" title={data.inferred_by
                  ? `Read by ${data.inferred_by}`
                  : "Read by a model"}>
            Inferred
          </span>
        ) : null}
        {data ? (
          <OverflowMenu label={`Actions for ${data.summary}`}>
            {(close) => (
              <>
                <MenuItem icon={<PencilIcon width={18} height={18} />}
                          onClick={() => { close(); setEditing(true); }}>
                  Edit
                </MenuItem>
                <MenuItem icon={<ListIcon width={18} height={18} />}
                          onClick={() => {
                            close(); setNote(null); toGroceries.mutate();
                          }}>
                  Add to grocery list
                </MenuItem>
                <MenuItem danger icon={<TrashIcon width={18} height={18} />}
                          onClick={() => { close(); setConfirming(true); }}>
                  Delete
                </MenuItem>
              </>
            )}
          </OverflowMenu>
        ) : null}
      </div>

      <ErrorNote error={recipe.error ?? toGroceries.error} />
      {note ? <div className="banner">{note}</div> : null}

      {category ? (
        <span className="pill" style={{ background: tint(category.color, 0.4) }}>
          {category.label}
        </span>
      ) : null}

      {data && data.sections.length === 0 && !recipe.isLoading ? (
        <p className="faint" style={{ marginTop: 20 }}>
          This recipe is just a name so far. Edit it to add what goes in it and
          what to do with it.
        </p>
      ) : null}

      <article className="recipe-body">
        {(data?.sections ?? []).map((section, i) => (
          <Section key={i} section={section} />
        ))}
      </article>

      {editing && data ? (
        <RecipeDialog
          recipe={data}
          categories={categories.data ?? []}
          onClose={() => setEditing(false)}
          onSaved={() => { invalidate(); setEditing(false); }}
        />
      ) : null}

      {confirming ? (
        <Dialog title="Delete recipe?" onClose={() => setConfirming(false)}>
          <p className="muted" style={{ marginTop: 0 }}>
            Meals already planned from it keep their own copy, so the plan is
            not affected. This cannot be undone.
          </p>
          {remove.error ? (
            <div className="banner">
              {remove.error instanceof ApiError
                ? remove.error.message : "Could not delete."}
            </div>
          ) : null}
          <div className="actions">
            <button className="btn" onClick={() => setConfirming(false)}>
              Cancel
            </button>
            <button className="btn danger" disabled={remove.isPending}
                    onClick={() => remove.mutate()}>
              {remove.isPending ? "Deleting…" : "Delete"}
            </button>
          </div>
        </Dialog>
      ) : null}
    </>
  );
}

/**
 * One block. Ingredients are a list to check against, steps are a sequence to
 * work through, and anything else is the author's own words — which means its
 * line breaks are the only structure it has, so they are kept.
 */
function Section({ section }: { section: RecipeSection }) {
  const heading = section.heading ? (
    <h2 className="recipe-heading">{section.heading}</h2>
  ) : null;

  if (section.kind === "ingredients") {
    return (
      <section className="recipe-section">
        {heading}
        <ul className="recipe-ingredients">
          {section.items.map((item, i) => <li key={i}>{item}</li>)}
        </ul>
      </section>
    );
  }

  if (section.kind === "steps") {
    return (
      <section className="recipe-section">
        {heading}
        <ol className="recipe-steps">
          {section.items.map((item, i) => <li key={i}>{item}</li>)}
        </ol>
      </section>
    );
  }

  return (
    <section className="recipe-section">
      {heading}
      <p className="recipe-prose">{section.items.join("\n")}</p>
    </section>
  );
}
