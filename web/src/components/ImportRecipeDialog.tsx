/*
 * Paste a URL, get a recipe.
 *
 * The server reads the page's schema.org Recipe markup (#64), so this is a
 * one-field form over `POST /recipes/import` — no preview step, because there
 * is nothing to choose between: either the page publishes recipe data or it
 * does not, and the error says which.
 *
 * On success it opens the imported recipe rather than returning to the list.
 * Importing is an act of intent about one recipe, and the thing you want next
 * is to look at what you got.
 */
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { useMutation } from "@tanstack/react-query";

import { ApiError, api, type Recipe } from "../api";
import { Dialog } from "./ui";

export function ImportRecipeDialog({ onClose, onImported }: {
  onClose: () => void;
  onImported: () => void;
}) {
  const [url, setUrl] = useState("");
  const navigate = useNavigate();

  const run = useMutation({
    mutationFn: () => api.post<Recipe>("/recipes/import", { url: url.trim() }),
    onSuccess: (recipe) => {
      onImported();
      navigate(`/recipes/${recipe.id}`);
    },
  });

  const submit = () => {
    if (url.trim() && !run.isPending) run.mutate();
  };

  return (
    <Dialog title="Import a recipe" onClose={onClose}>
      <div className="field">
        <label htmlFor="url">Recipe URL</label>
        <input
          id="url"
          type="url"
          inputMode="url"
          autoFocus
          value={url}
          placeholder="https://…"
          onChange={(e) => setUrl(e.target.value)}
          // Enter submits: this is a one-field form and reaching for the mouse
          // to press a single button is the wrong shape.
          onKeyDown={(e) => e.key === "Enter" && submit()}
        />
        <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
          Reads the recipe data the page publishes. Works on most recipe sites;
          most personal blogs do not publish any.
        </div>
      </div>

      {run.error ? (
        <div className="banner">
          {run.error instanceof ApiError
            ? run.error.message
            : "Could not import that page."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={!url.trim() || run.isPending}
                onClick={submit}>
          {run.isPending ? "Importing…" : "Import"}
        </button>
      </div>
    </Dialog>
  );
}
