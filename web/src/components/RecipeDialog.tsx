/*
 * The recipe editor, shared by the list and the reading view.
 *
 * It lives here rather than beside either screen because both offer Edit and
 * neither owns it — a recipe opened from the list must be editable from the
 * page it opened, or the page is a dead end you have to back out of.
 */
import { useState } from "react";
import { useMutation } from "@tanstack/react-query";

import {
  ApiError, api,
  type MealCategory, type Recipe, type RecipeCreate, type RecipeUpdate,
} from "../api";
import { Dialog } from "./ui";

export function RecipeDialog({ recipe, categories, onClose, onSaved }: {
  recipe: Recipe | null;
  categories: MealCategory[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const [summary, setSummary] = useState(recipe?.summary ?? "");
  const [description, setDescription] = useState(recipe?.description ?? "");
  const [categoryId, setCategoryId] = useState<number | "">(
    recipe?.meal_category_id ?? "");

  const save = useMutation({
    mutationFn: () => {
      // Typed from the generated schema, so renaming a field on `RecipeCreate`
      // in Python breaks this line rather than the running app (#70).
      const body: RecipeCreate & RecipeUpdate = {
        summary: summary.trim(),
        description,
        meal_category_id: categoryId === "" ? null : categoryId,
      };
      return recipe
        ? api.patch(`/recipes/${recipe.id}`, body)
        : api.post("/recipes", body);
    },
    onSuccess: onSaved,
  });

  return (
    <Dialog title={recipe ? "Edit recipe" : "New recipe"} onClose={onClose}>
      <div className="field">
        <label htmlFor="summary">Name</label>
        <input id="summary" value={summary} autoFocus
               onChange={(e) => setSummary(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="cat">Meal</label>
        <select id="cat" value={categoryId}
                onChange={(e) => setCategoryId(Number(e.target.value) || "")}>
          <option value="">Unassigned</option>
          {categories.map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}
        </select>
      </div>
      <div className="field">
        <label htmlFor="body">Recipe</label>
        <textarea id="body" rows={12} value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder={"Ingredients:\n- 2 eggs\n- Butter\n\n"
                               + "Instructions:\n1. Cook them."} />
        <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
          Start a line with <code>Ingredients:</code> and list them below it —
          that is what "Add to grocery list" reads.
        </div>
      </div>

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={!summary.trim() || save.isPending}
                onClick={() => save.mutate()}>
          {save.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </Dialog>
  );
}
