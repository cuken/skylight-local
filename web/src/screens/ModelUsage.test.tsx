/*
 * The usage page (#167).
 *
 * What is pinned here is the honesty, not the layout: an unpriced model must
 * never read as a free one, and a total that omits something must say so.
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ModelUsageScreen } from "./ModelUsage";
import { mockApi, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

function usage(over: Record<string, unknown> = {}) {
  return {
    since: "2026-07-14",
    days: [
      { day: "2026-08-12", calls: 8, input_tokens: 9000, output_tokens: 400,
        seconds: 6.2, failed: 0 },
      { day: "2026-08-13", calls: 2, input_tokens: 2000, output_tokens: 90,
        seconds: 1.4, failed: 1 },
    ],
    tasks: [
      { task: "shopping_match", calls: 9, input_tokens: 10000,
        output_tokens: 450, seconds: 6.6, failed: 1 },
      { task: "magic_import", calls: 1, input_tokens: 1000, output_tokens: 40,
        seconds: 1.0, failed: 0 },
    ],
    models: [
      { provider: "anthropic", model: "claude-haiku-4-5-20251001", calls: 9,
        input_tokens: 10000, output_tokens: 450, seconds: 6.6, failed: 1,
        cost: 0.012 },
    ],
    total: { calls: 10, input_tokens: 11000, output_tokens: 490, seconds: 7.6,
             failed: 1, cost: 0.012, unpriced_models: [] },
    rates_as_of: "2026-08-13", rates_source: "litellm",
    ...over,
  };
}

function server(over: Record<string, unknown> = {}) {
  signedIn();
  return mockApi({ "/llm_usage": usage(over) });
}

describe("Model usage", () => {
  it("leads with what it cost, and what that bought", async () => {
    server();
    renderScreen(<ModelUsageScreen />);

    // Scoped to the headline block: every one of these numbers appears again
    // in the tables below, which is not what "leads with" means.
    await screen.findByText("estimated");
    const headline = within(document.querySelector(".usage-totals")!);
    expect(headline.getByText("$0.01")).toBeInTheDocument();
    expect(headline.getByText("10")).toBeInTheDocument();
    expect(headline.getByText(/1 failed/)).toBeInTheDocument();
  });

  it("does not round a sub-cent total down to nothing", async () => {
    /*
     * Early on every real total is fractions of a cent, and "$0.00" reads as
     * "this page is not recording anything".
     */
    server({ total: { calls: 3, input_tokens: 900, output_tokens: 20,
                      seconds: 1.2, failed: 0, cost: 0.0004,
                      unpriced_models: [] } });
    renderScreen(<ModelUsageScreen />);

    expect(await screen.findByText("$0.0004")).toBeInTheDocument();
  });

  it("says a model is unpriced rather than showing it as free", async () => {
    server({
      models: [
        { provider: "local", model: "gemma3:4b", calls: 4, input_tokens: 500,
          output_tokens: 40, seconds: 30.1, failed: 0, cost: 0 },
        { provider: "mystery", model: "who-knows", calls: 1, input_tokens: 10,
          output_tokens: 2, seconds: 0.4, failed: 0, cost: null },
      ],
      total: { calls: 5, input_tokens: 510, output_tokens: 42, seconds: 30.5,
               failed: 0, cost: 0, unpriced_models: ["who-knows"] },
    });
    renderScreen(<ModelUsageScreen />);

    expect(await screen.findByText("unpriced")).toBeInTheDocument();
    // ...and the total admits it is a floor, not a figure.
    expect(screen.getByText(/at least/)).toBeInTheDocument();
    expect(screen.getByText(/No published rate for who-knows/))
      .toBeInTheDocument();
  });

  it("asks the server for a different window when one is picked", async () => {
    const api = server();
    renderScreen(<ModelUsageScreen />);

    await screen.findByText("estimated");
    await userEvent.click(screen.getByRole("button", { name: "7 days" }));

    await waitFor(() => expect(
      api.calls.some((c) => c.path === "/llm_usage" && c.query.includes("days=7")))
      .toBe(true));
  });

  it("says where the prices came from and when they were checked", async () => {
    /*
     * A cost figure with no provenance invites being trusted. The prices are
     * refreshed from a published table, and a stale one should be able to
     * admit it (#170).
     */
    server();
    renderScreen(<ModelUsageScreen />);

    expect(await screen.findByText(/Prices from litellm, checked 2026-08-13/))
      .toBeInTheDocument();
  });

  it("says so plainly when nothing has run", async () => {
    server({ days: [], tasks: [], models: [],
             total: { calls: 0, input_tokens: 0, output_tokens: 0, seconds: 0,
                      failed: 0, cost: null, unpriced_models: [] } });
    renderScreen(<ModelUsageScreen />);

    expect(await screen.findByText(/nothing has used a model/i))
      .toBeInTheDocument();
  });

  it("breaks usage down by feature, so a costly one can be found", async () => {
    server();
    renderScreen(<ModelUsageScreen />);

    const row = (await screen.findByText("shopping match")).closest("tr")!;
    expect(within(row).getByText(/10,450/)).toBeInTheDocument();
  });
});
