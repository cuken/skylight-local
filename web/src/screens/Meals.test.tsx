/*
 * Meals — editing a sitting, per-instance scope, and meal types (#71).
 *
 * The scope cases are the ones worth having. "Taco Tuesday" is one row that
 * expands, so editing it without saying which occurrence you meant either
 * rewrites every Tuesday or silently splits the series.
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { MealsScreen } from "./Meals";
import { mockApi, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

const TODAY = new Date();
const KEY = `${TODAY.getFullYear()}-${String(TODAY.getMonth() + 1).padStart(2, "0")}`
  + `-${String(TODAY.getDate()).padStart(2, "0")}`;

function sitting(over: Record<string, unknown> = {}) {
  return {
    id: `3-${KEY}`, sitting_id: 3, date: KEY, summary: "Tacos", note: null,
    recipe_id: null, meal_category_id: 1, recurring: false, ...over,
  };
}

const DINNER = { id: 1, label: "Dinner", color: "#E5A263", enabled: true,
                 position: 0 };
const LUNCH = { id: 2, label: "Lunch", color: "#6E9BE0", enabled: true,
                position: 1 };

function server(sittings: unknown[], categories: unknown[] = [DINNER]) {
  signedIn();
  return mockApi({
    "/meals/sittings": sittings,
    "/meals/categories": categories,
    "/recipes": [],
    "PATCH /meals/sittings/3": sitting(),
    [`PATCH /meals/sittings/3/instances/${KEY}`]: sitting(),
    [`DELETE /meals/sittings/3/instances/${KEY}`]: { deleted: 3 },
    "PATCH /meals/categories/1": DINNER,
    "PATCH /meals/categories/2": LUNCH,
    "DELETE /meals/categories/1": { deleted: 1 },
    "POST /meals/categories": DINNER,
  });
}

describe("Meals", () => {
  it("edits a one-off sitting through the plain route", async () => {
    const api = server([sitting()]);
    renderScreen(<MealsScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /edit tacos/i }));
    const name = await screen.findByLabelText(/^name$/i);
    await userEvent.clear(name);
    await userEvent.type(name, "Burritos");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() =>
      expect(api.lastCall("PATCH", "/meals/sittings/3")).toBeDefined());
    expect((api.lastCall("PATCH", "/meals/sittings/3")!.body as any).summary)
      .toBe("Burritos");
  });

  it("does not ask about scope for a sitting that happens once", async () => {
    server([sitting()]);
    renderScreen(<MealsScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /edit tacos/i }));
    await screen.findByLabelText(/^name$/i);
    // A question with one true answer is not worth asking.
    expect(screen.queryByLabelText(/this change applies to/i))
      .not.toBeInTheDocument();
  });

  it("edits just one occurrence of a repeating meal", async () => {
    const api = server([sitting({ recurring: true })]);
    renderScreen(<MealsScreen />);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for tacos/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /edit/i }));

    // Defaults to the narrow reading: changing every Tuesday should be asked
    // for, not assumed.
    expect((await screen.findByLabelText(/this change applies to/i) as
            HTMLSelectElement).value).toBe("single");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(
      api.lastCall("PATCH", `/meals/sittings/3/instances/${KEY}`)).toBeDefined());
    expect(api.lastCall("PATCH", `/meals/sittings/3/instances/${KEY}`)!.query)
      .toContain("apply_to=single");
  });

  it("edits the whole series when asked to", async () => {
    const api = server([sitting({ recurring: true })]);
    renderScreen(<MealsScreen />);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for tacos/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /edit/i }));
    await userEvent.selectOptions(
      await screen.findByLabelText(/this change applies to/i), "all");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(
      api.lastCall("PATCH", `/meals/sittings/3/instances/${KEY}`)).toBeDefined());
    expect(api.lastCall("PATCH", `/meals/sittings/3/instances/${KEY}`)!.query)
      .toContain("apply_to=all");
  });

  it("asks which occurrences a removal means, for a repeating meal", async () => {
    const api = server([sitting({ recurring: true })]);
    renderScreen(<MealsScreen />);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for tacos/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /remove/i }));
    await userEvent.click(
      await screen.findByRole("button", { name: /just this one/i }));

    await waitFor(() => expect(
      api.lastCall("DELETE", `/meals/sittings/3/instances/${KEY}`)).toBeDefined());
    expect(api.lastCall("DELETE", `/meals/sittings/3/instances/${KEY}`)!.query)
      .toContain("apply_to=single");
  });

  it("removes a one-off without asking anything", async () => {
    const api = server([sitting()]);
    renderScreen(<MealsScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /remove tacos/i }));

    await waitFor(() => expect(
      api.lastCall("DELETE", `/meals/sittings/3/instances/${KEY}`)).toBeDefined());
  });

  it("renames a meal type", async () => {
    const api = server([], [DINNER, LUNCH]);
    renderScreen(<MealsScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /meal types/i }));
    const field = await screen.findByLabelText(/name of dinner/i);
    await userEvent.clear(field);
    await userEvent.type(field, "Supper");
    await userEvent.tab();                       // commit on blur

    await waitFor(() =>
      expect(api.lastCall("PATCH", "/meals/categories/1")).toBeDefined());
    expect((api.lastCall("PATCH", "/meals/categories/1")!.body as any).label)
      .toBe("Supper");
  });

  it("reorders meal types by swapping neighbouring positions", async () => {
    const api = server([], [DINNER, LUNCH]);
    renderScreen(<MealsScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /meal types/i }));
    await userEvent.click(
      await screen.findByRole("button", { name: /move dinner down/i }));

    await waitFor(() =>
      expect(api.lastCall("PATCH", "/meals/categories/1")).toBeDefined());
    expect((api.lastCall("PATCH", "/meals/categories/1")!.body as any).position)
      .toBe(LUNCH.position);
    expect((api.lastCall("PATCH", "/meals/categories/2")!.body as any).position)
      .toBe(DINNER.position);
  });

  it("deletes a meal type", async () => {
    const api = server([], [DINNER, LUNCH]);
    renderScreen(<MealsScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /meal types/i }));
    await userEvent.click(
      await screen.findByRole("button", { name: /delete dinner/i }));

    await waitFor(() =>
      expect(api.lastCall("DELETE", "/meals/categories/1")).toBeDefined());
  });
});
