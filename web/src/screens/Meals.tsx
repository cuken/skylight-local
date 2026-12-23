/*
 * Meals — the planner, a day at a time across a week.
 *
 * A *sitting* is a recipe placed on a date, and it carries its own rrule, so
 * "Taco Tuesday" is one row that expands the same way a recurring event does.
 *
 * Sittings also render inline on the Calendar behind its Meals toggle — the
 * real product treats them as one view, not two — so the category pill styling
 * here is deliberately the same.
 */
import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  ApiError, api, type MealCategory, type Recipe, type Sitting,
} from "../api";
import {
  Dialog, EmptyState, ErrorNote, Fab, IconButton, PageHead, tint,
} from "../components/ui";
import {
  ChevronLeft, ChevronRight, TodayIcon, TrashIcon,
} from "../components/icons";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import {
  RecurrenceField, buildRule, daysOf, type Repeat,
} from "../components/RecurrenceField";

const dayKey = (d: Date) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`
  + `-${String(d.getDate()).padStart(2, "0")}`;

function addDays(date: Date, days: number): Date {
  const out = new Date(date);
  out.setDate(out.getDate() + days);
  return out;
}
function startOfWeek(date: Date): Date {
  const out = new Date(date);
  out.setHours(0, 0, 0, 0);
  out.setDate(out.getDate() - out.getDay());
  return out;
}

export function MealsScreen() {
  const queryClient = useQueryClient();
  const [anchor, setAnchor] = useState(() => startOfWeek(new Date()));
  const [adding, setAdding] = useState<string | null>(null);
  const [editing, setEditing] = useState<Sitting | null>(null);
  const [deleting, setDeleting] = useState<Sitting | null>(null);
  const [managing, setManaging] = useState(false);

  const days = useMemo(
    () => Array.from({ length: 7 }, (_, i) => addDays(anchor, i)), [anchor]);
  const today = new Date();
  const onThisWeek = dayKey(anchor) === dayKey(startOfWeek(today));

  const sittings = useQuery({
    queryKey: ["sittings", dayKey(anchor)],
    queryFn: () => api.get<Sitting[]>(
      `/meals/sittings?after=${dayKey(anchor)}&before=${dayKey(addDays(anchor, 6))}`),
  });
  const categories = useQuery({
    queryKey: ["mealCategories"],
    queryFn: () => api.get<MealCategory[]>("/meals/categories"),
  });
  const recipes = useQuery({
    queryKey: ["recipes"], queryFn: () => api.get<Recipe[]>("/recipes"),
  });

  const remove = useMutation({
    /*
     * Always through the *instance* route, even for a one-off.
     *
     * `apply_to=single` on a non-recurring sitting drops the row, and on a
     * recurring one excludes just that date — so one call site covers both and
     * the screen never has to decide which endpoint a sitting deserves.
     */
    mutationFn: ({ sitting, scope }:
                 { sitting: Sitting; scope: "single" | "all" }) =>
      api.del(`/meals/sittings/${sitting.sitting_id}/instances/${sitting.date}`
              + `?apply_to=${scope}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["sittings"] }),
  });

  const byDay = useMemo(() => {
    const grouped = new Map<string, Sitting[]>();
    for (const sitting of sittings.data ?? []) {
      grouped.set(sitting.date, [...(grouped.get(sitting.date) ?? []), sitting]);
    }
    return grouped;
  }, [sittings.data]);

  const categoryOf = (id: number | null) =>
    (categories.data ?? []).find((c) => c.id === id);

  const title = `${anchor.toLocaleDateString(undefined, { month: "short", day: "numeric" })}`
    + ` – ${addDays(anchor, 6).toLocaleDateString(undefined, { month: "short", day: "numeric" })}`;

  return (
    <>
      <PageHead title={title}>
        <IconButton icon={<ChevronLeft />} label="Previous"
                    onClick={() => setAnchor(addDays(anchor, -7))} />
        <IconButton icon={<TodayIcon />} label="Today" disabled={onThisWeek}
                    onClick={() => setAnchor(startOfWeek(new Date()))} />
        <IconButton icon={<ChevronRight />} label="Next"
                    onClick={() => setAnchor(addDays(anchor, 7))} />
        <button className="btn" onClick={() => setManaging(true)}>Meal types</button>
      </PageHead>

      <ErrorNote error={sittings.error ?? remove.error} />

      <div className="agenda">
        {days.map((day) => {
          const key = dayKey(day);
          const meals = byDay.get(key) ?? [];
          return (
            <div key={key}
                 className={`agenda-day${key === dayKey(today) ? " today" : ""}`}>
              <div className="agenda-gutter">
                <div className="dow">
                  {day.toLocaleDateString(undefined, { weekday: "short" })}
                </div>
                <div className="num">{day.getDate()}</div>
              </div>
              <div className="agenda-events">
                {meals.map((meal) => {
                  const category = categoryOf(meal.meal_category_id);
                  const colour = category?.color ?? "#E5A263";
                  return (
                    <div key={meal.id} className="row"
                         style={{ background: tint(colour, 0.2) }}>
                      <div className="grow">
                        <div className="title">{meal.summary}</div>
                        {meal.note ? <div className="sub">{meal.note}</div> : null}
                      </div>
                      {category ? (
                        <span className="pill"
                              style={{ background: tint(colour, 0.45) }}>
                          {category.label}
                        </span>
                      ) : null}
                      {meal.recurring ? (
                        <OverflowMenu label={`Actions for ${meal.summary}`}>
                          {(close) => (
                            <>
                              <MenuItem icon={null}
                                        onClick={() => { close(); setEditing(meal); }}>
                                Edit…
                              </MenuItem>
                              <MenuItem icon={null} danger
                                        onClick={() => { close(); setDeleting(meal); }}>
                                Remove…
                              </MenuItem>
                            </>
                          )}
                        </OverflowMenu>
                      ) : (
                        <>
                          <button className="back"
                                  aria-label={`Edit ${meal.summary}`}
                                  onClick={() => setEditing(meal)}>
                            ✎
                          </button>
                          <button className="back"
                                  aria-label={`Remove ${meal.summary}`}
                                  onClick={() => remove.mutate({ sitting: meal,
                                                                 scope: "single" })}>
                            <TrashIcon width={16} height={16} />
                          </button>
                        </>
                      )}
                    </div>
                  );
                })}
                <button className="add-chore" onClick={() => setAdding(key)}>
                  + Add a meal
                </button>
              </div>
            </div>
          );
        })}
      </div>

      {(sittings.data ?? []).length === 0 && !sittings.isLoading ? (
        <EmptyState emoji="🍽️">Nothing planned this week yet.</EmptyState>
      ) : null}

      <Fab onClick={() => setAdding(dayKey(onThisWeek ? today : anchor))}
           label="Add a meal" />

      {adding ? (
        <SittingDialog
          day={adding}
          categories={categories.data ?? []}
          recipes={recipes.data ?? []}
          onClose={() => setAdding(null)}
          onSaved={() => {
            queryClient.invalidateQueries({ queryKey: ["sittings"] });
            setAdding(null);
          }}
        />
      ) : null}

      {editing ? (
        <SittingDialog
          day={editing.date}
          editing={editing}
          categories={categories.data ?? []}
          recipes={recipes.data ?? []}
          onClose={() => setEditing(null)}
          onSaved={() => {
            queryClient.invalidateQueries({ queryKey: ["sittings"] });
            setEditing(null);
          }}
        />
      ) : null}

      {deleting ? (
        <Dialog title={`Remove “${deleting.summary}”?`}
                onClose={() => setDeleting(null)}>
          <div className="stack">
            <button className="btn" onClick={() => {
              remove.mutate({ sitting: deleting, scope: "single" });
              setDeleting(null);
            }}>
              Just this one
            </button>
            <button className="btn" onClick={() => {
              remove.mutate({ sitting: deleting, scope: "all" });
              setDeleting(null);
            }}>
              Every one of them
            </button>
          </div>
          <div className="actions">
            <button className="btn" onClick={() => setDeleting(null)}>Cancel</button>
          </div>
        </Dialog>
      ) : null}

      {managing ? (
        <MealCategoriesDialog
          categories={categories.data ?? []}
          onClose={() => setManaging(false)}
          onChanged={() => {
            queryClient.invalidateQueries({ queryKey: ["mealCategories"] });
            queryClient.invalidateQueries({ queryKey: ["sittings"] });
          }}
        />
      ) : null}
    </>
  );
}

function SittingDialog({ day, editing, categories, recipes, onClose, onSaved }: {
  day: string; editing?: Sitting; categories: MealCategory[]; recipes: Recipe[];
  onClose: () => void; onSaved: () => void;
}) {
  const [recipeId, setRecipeId] = useState<number | "">(editing?.recipe_id ?? "");
  const [summary, setSummary] = useState(editing?.summary ?? "");
  const [note, setNote] = useState(editing?.note ?? "");
  const cache = useQueryClient();
  const [requestId] = useState(() => crypto.randomUUID?.());
  const [finding, setFinding] = useState(false);
  const [term, setTerm] = useState("");
  const search = useMutation({ mutationFn: (q: string) =>
    api.get<{ id: string; name: string }[]>(`/meals/mealie?q=${encodeURIComponent(q)}`) });
  const pick = useMutation({ mutationFn: (id: string) =>
    api.post<Recipe>(`/meals/mealie/${id}`, {}), onSuccess: (recipe) => {
      cache.setQueryData<Recipe[]>(["recipes"], (rows = []) =>
        rows.some(r => r.id === recipe.id) ? rows : [...rows, recipe]);
      setRecipeId(recipe.id); setSummary(recipe.summary); setFinding(false);
    } });
  const [categoryId, setCategoryId] = useState<number | "">(
    editing?.meal_category_id ?? categories[0]?.id ?? "");
  /*
   * Which occurrences an edit lands on.
   *
   * Only asked when it can matter. A one-off has one occurrence, so offering
   * "just this one / all of them" would be a question with one true answer.
   */
  const [scope, setScope] = useState<"single" | "all">("single");

  // The listing carries `recurring` but not the rule itself, so a repeating
  // sitting opens on the preset that matches what this screen can build, and an
  // imported rule drops through to the custom box rather than being guessed at.
  const [repeat, setRepeat] = useState<Repeat>(
    editing?.recurring ? "weekly" : "none");
  const [days, setDays] = useState<string[]>(() => daysOf(null));
  const [custom, setCustom] = useState("");

  // Choosing a recipe fills the name, but the name stays editable: a sitting
  // carries its own summary so the plan survives the recipe being deleted.
  const chooseRecipe = (value: number | "") => {
    setRecipeId(value);
    const recipe = recipes.find((r) => r.id === value);
    if (recipe && !summary.trim()) setSummary(recipe.summary);
  };

  const body = () => ({
    summary: summary.trim(),
    note: note.trim() || null,
    meal_category_id: categoryId === "" ? null : categoryId,
    recipe_id: recipeId === "" ? null : recipeId,
    rrule: buildRule(repeat, days, custom),
  });

  const save = useMutation({
    mutationFn: () => {
      if (!editing) return api.post("/meals/sittings", { ...body(), date: day, request_id: requestId });
      // Editing one occurrence of a series goes through the instance route,
      // which EXDATEs that date and stores the edit as a one-off on it.
      return editing.recurring
        ? api.patch(
            `/meals/sittings/${editing.sitting_id}/instances/${editing.date}`
            + `?apply_to=${scope}`, body())
        : api.patch(`/meals/sittings/${editing.sitting_id}`, body());
    },
    onSuccess: onSaved,
  });

  return (
    <Dialog title={editing ? `Edit meal — ${day}` : `Add a meal — ${day}`}
            onClose={onClose}>
      <div className="field">
        <label htmlFor="recipe">From a recipe</label>
        <select id="recipe" value={recipeId}
                onChange={(e) => chooseRecipe(Number(e.target.value) || "")}>
          <option value="">Just type a name</option>
          {recipes.map((r) => <option key={r.id} value={r.id}>{r.summary}</option>)}
        </select>
        <button type="button" onClick={() => setFinding(!finding)}>Find in Mealie</button>
        {finding && <div>
          <label htmlFor="mealie-search">Recipe name</label>
          <input id="mealie-search" value={term} maxLength={150} onChange={e => setTerm(e.target.value)} />
          <button type="button" disabled={!term.trim() || search.isPending}
                  onClick={() => search.mutate(term.trim())}>Search</button>
          {search.data?.map(hit => <button type="button" key={hit.id} disabled={pick.isPending}
            onClick={() => pick.mutate(hit.id)}>{hit.name}</button>)}
          {search.data?.length === 0 && <p>No recipes found.</p>}
          <ErrorNote error={search.error ?? pick.error} />
        </div>}
      </div>
      <div className="field">
        <label htmlFor="summary">Name</label>
        <input id="summary" value={summary} autoFocus
               onChange={(e) => setSummary(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="note">Note</label>
        <input id="note" value={note}
               onChange={(e) => setNote(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="cat">Meal</label>
        <select id="cat" value={categoryId}
                onChange={(e) => setCategoryId(Number(e.target.value) || "")}>
          <option value="">Unassigned</option>
          {categories.map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}
        </select>
      </div>

      {editing?.recurring ? (
        <div className="field">
          <label htmlFor="scope">This change applies to</label>
          <select id="scope" value={scope}
                  onChange={(e) => setScope(e.target.value as "single" | "all")}>
            <option value="single">Just this one</option>
            <option value="all">Every one of them</option>
          </select>
        </div>
      ) : (
        <RecurrenceField repeat={repeat} onRepeat={setRepeat} days={days}
                         onDays={setDays} custom={custom} onCustom={setCustom}
                         idPrefix="meal" />
      )}

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary"
                disabled={!summary.trim() || save.isPending}
                onClick={() => save.mutate()}>
          {save.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </Dialog>
  );
}

/**
 * Renaming, recolouring, reordering and deleting the meal types.
 *
 * These were create-only, so a typo in "Brekkie" was permanent and the order the
 * device renders them in could not be changed from here at all (#71).
 */
function MealCategoriesDialog({ categories, onClose, onChanged }: {
  categories: MealCategory[]; onClose: () => void; onChanged: () => void;
}) {
  const [adding, setAdding] = useState("");

  const patch = useMutation({
    mutationFn: ({ id, body }: { id: number; body: Record<string, unknown> }) =>
      api.patch(`/meals/categories/${id}`, body),
    onSuccess: onChanged,
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/meals/categories/${id}`),
    onSuccess: onChanged,
  });
  const create = useMutation({
    mutationFn: () => api.post("/meals/categories", { label: adding.trim() }),
    onSuccess: () => { setAdding(""); onChanged(); },
  });

  const ordered = [...categories].sort((a, b) => a.position - b.position);
  /** Swap two neighbours' positions — two patches, because position is a column. */
  const swap = (index: number, delta: number) => {
    const a = ordered[index];
    const b = ordered[index + delta];
    if (!a || !b) return;
    patch.mutate({ id: a.id, body: { position: b.position } });
    patch.mutate({ id: b.id, body: { position: a.position } });
  };

  return (
    <Dialog title="Meal types" onClose={onClose}>
      {patch.error || remove.error || create.error ? (
        <div className="banner">
          {[patch.error, remove.error, create.error]
            .find((e) => e instanceof ApiError) instanceof ApiError
            ? (([patch.error, remove.error, create.error]
                .find((e) => e instanceof ApiError)) as ApiError).message
            : "Could not save."}
        </div>
      ) : null}

      <div className="stack">
        {ordered.map((category, index) => (
          <div className="row" key={category.id}>
            <input
              className="grow"
              defaultValue={category.label}
              aria-label={`Name of ${category.label}`}
              onBlur={(e) => {
                const label = e.target.value.trim();
                if (label && label !== category.label) {
                  patch.mutate({ id: category.id, body: { label } });
                }
              }}
            />
            <label className="faint"
                   style={{ display: "flex", gap: 6, alignItems: "center" }}>
              <input
                type="checkbox"
                checked={category.enabled}
                style={{ width: "auto" }}
                aria-label={`Show ${category.label} on the frame`}
                onChange={(e) => patch.mutate({
                  id: category.id, body: { enabled: e.target.checked } })}
              />
              On frame
            </label>
            <button className="back" aria-label={`Move ${category.label} up`}
                    disabled={index === 0} onClick={() => swap(index, -1)}>
              <ChevronLeft width={16} height={16}
                           style={{ transform: "rotate(90deg)" }} />
            </button>
            <button className="back" aria-label={`Move ${category.label} down`}
                    disabled={index === ordered.length - 1}
                    onClick={() => swap(index, 1)}>
              <ChevronRight width={16} height={16}
                            style={{ transform: "rotate(90deg)" }} />
            </button>
            <button className="back" aria-label={`Delete ${category.label}`}
                    onClick={() => remove.mutate(category.id)}>
              <TrashIcon width={16} height={16} />
            </button>
          </div>
        ))}
      </div>

      <form
        style={{ display: "flex", gap: 8, marginTop: 12 }}
        onSubmit={(e) => { e.preventDefault(); if (adding.trim()) create.mutate(); }}
      >
        <input value={adding} aria-label="New meal type" placeholder="Add a meal type…"
               onChange={(e) => setAdding(e.target.value)} />
        <button className="btn" disabled={!adding.trim() || create.isPending}>
          Add
        </button>
      </form>

      <div className="faint" style={{ marginTop: 8 }}>
        Deleting a meal type leaves the meals filed under it — they just lose
        the label.
      </div>

      <div className="actions">
        <button className="btn primary" onClick={onClose}>Done</button>
      </div>
    </Dialog>
  );
}
