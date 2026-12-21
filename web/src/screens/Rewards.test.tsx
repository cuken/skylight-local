/*
 * Rewards — editing, deleting and undoing a redemption (#71).
 *
 * The undo case is the one with a sharp edge: a refund is a ledger row, and the
 * server decides whether there is a redemption to undo. The screen's job is to
 * send the right profile — the stars come back to whoever spent them.
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { RewardsScreen } from "./Rewards";
import { mockApi, profile, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

const ALEX = profile({ id: 1, label: "Alex", color: "#6E9BE0" });

function reward(over: Record<string, unknown> = {}) {
  return { id: 9, name: "Ice cream", point_value: 4, description: null,
           emoji_icon: null, category_id: 1, respawn_on_redemption: true,
           redeemed_at: null, ...over };
}

function server() {
  signedIn();
  return mockApi({
    "/profiles": [ALEX],
    "/rewards": [reward()],
    "/reward_points": [{ category_id: 1, current_point_balance: 10,
                         lifetime_points_earned: 10 }],
    "PATCH /rewards/9": reward({ name: "Big ice cream" }),
    "DELETE /rewards/9": { deleted: 9 },
    "POST /rewards/9/unredeem": { reward: reward(), category_id: 1, balance: 14 },
    "POST /reward_points/adjust": { category_id: 1, balance: 13 },
  });
}

describe("Rewards — manage", () => {
  it("edits a reward", async () => {
    const api = server();
    renderScreen(<RewardsScreen />);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for ice cream/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /edit/i }));

    const name = await screen.findByLabelText(/^name$/i);
    await userEvent.clear(name);
    await userEvent.type(name, "Big ice cream");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("PATCH", "/rewards/9")).toBeDefined());
    expect((api.lastCall("PATCH", "/rewards/9")!.body as any).name)
      .toBe("Big ice cream");
  });

  it("deletes a reward", async () => {
    const api = server();
    renderScreen(<RewardsScreen />);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for ice cream/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /delete/i }));

    await waitFor(() => expect(api.lastCall("DELETE", "/rewards/9")).toBeDefined());
  });

  it("undoes a redemption for the profile whose stars were spent", async () => {
    const api = server();
    renderScreen(<RewardsScreen />);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for ice cream/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /undo a redemption/i }));

    await waitFor(() =>
      expect(api.lastCall("POST", "/rewards/9/unredeem")).toBeDefined());
    expect((api.lastCall("POST", "/rewards/9/unredeem")!.body as any).category_id)
      .toBe(ALEX.id);
  });
});

describe("Rewards — a number box can be emptied while it is being retyped", () => {
  /*
   * The Stars field on Tasks had this bug and these two have its shape: state
   * held a number, so the empty string a cleared box sends came back through
   * `Number(...) || 0` as the old value, redrawn under the cursor. Reported
   * from an iPad, where selecting-and-overwriting is the fiddly way out.
   */
  it("lets the cost be cleared, and saves what is typed next", async () => {
    const api = server();
    renderScreen(<RewardsScreen />);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for ice cream/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /edit/i }));

    const cost = await screen.findByLabelText(/cost in stars/i) as HTMLInputElement;
    await userEvent.clear(cost);
    expect(cost.value).toBe("");

    await userEvent.type(cost, "7");
    expect(cost.value).toBe("7");

    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(api.lastCall("PATCH", "/rewards/9")).toBeDefined());
    expect((api.lastCall("PATCH", "/rewards/9")!.body as any).point_value).toBe(7);
  });

  it("lets the amount be cleared, and still never gives fewer than one star",
     async () => {
    const api = server();
    renderScreen(<RewardsScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /give stars/i }));
    const amount = await screen.findByLabelText(/how many/i) as HTMLInputElement;

    await userEvent.clear(amount);
    expect(amount.value).toBe("");

    await userEvent.click(screen.getByRole("button", { name: /^apply$/i }));
    await waitFor(() =>
      expect(api.lastCall("POST", "/reward_points/adjust")).toBeDefined());
    expect((api.lastCall("POST", "/reward_points/adjust")!.body as any).delta)
      .toBe(1);
  });
});
