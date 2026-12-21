/*
 * The review screen (#14).
 *
 * What is pinned here is what a household *reads*: a proposal it can check
 * against the flyer at a glance. The screen's job is not to show everything the
 * extraction produced — it is to show what distinguishes one proposal from
 * another, and nothing else.
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { MagicImportScreen } from "./MagicImport";
import { ApiFailure, mockApi, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

const FILENAME = "758765239_122112972771381375_2785777244092757738_n.jpg";

function batch(over: Record<string, unknown> = {}) {
  return {
    id: 1, source: "email", status: "proposed", error: null,
    original_filename: FILENAME,
    model_provider: "local", model_name: "gemma4:12b",
    created_at: "2026-08-12T20:40:13Z", committed_at: null,
    items: [
      {
        id: 1, code: "E1", kind: "event", status: "proposed",
        confidence: 1.0, preselected: true, error: null,
        committed_type: null, committed_id: null,
        source_quote: "Harmony in the Park Music Festival",
        payload: {
          summary: "Harmony in the Park Music Festival",
          starts_at: "2026-08-15T14:00:00", ends_at: "2026-08-15T20:00:00",
          all_day: false, rrule: null,
          location: "Grace Community Hall, Shelbyville, IL 62565",
          notes: null, assignee: null, list_name: null,
        },
      },
    ],
    ...over,
  };
}

const CHORE = {
  id: 2, code: "C1", kind: "chore", status: "proposed",
  confidence: 0.9, preselected: true, error: null,
  committed_type: null, committed_id: null,
  source_quote: "Join the PTA",
  payload: {
    summary: "Join the PTA", starts_at: null, ends_at: null, all_day: null,
    rrule: null, location: null, notes: null, assignee: null, list_name: null,
  },
};

const PROFILES = [
  { id: 1, label: "Casey", color: "#8FBF5A", position: 0, avatar_url: null,
    selected_for_chore_chart: true, linked_to_profile: false,
    web_username: null },
  { id: 4, label: "Riley", color: "#E695B0", position: 3, avatar_url: null,
    selected_for_chore_chart: true, linked_to_profile: false,
    web_username: null },
];

function server(over: Record<string, unknown> = {}) {
  signedIn();
  return mockApi({
    "/imports": { batches: [batch()] },
    "/imports/1": batch(over),
    "/profiles": PROFILES,
    "POST /imports/1/decisions": batch(over),
    "POST /imports/1/commit": {
      batch: batch({ ...over, status: "committed" }), committed: 1, failed: 0,
    },
  });
}

async function review() {
  await userEvent.click(await screen.findByRole("button", { name: FILENAME }));
}

describe("Magic Import review", () => {
  it("does not quote a line back that is already the title", async () => {
    /*
     * The extraction's `source_quote` is provenance for a *surprising* reading.
     * When it is word for word the summary — the common case for a headline
     * event — repeating it says nothing and costs a row.
     */
    server();
    renderScreen(<MagicImportScreen />);
    await review();

    // The title is editable in place, so it is an input's value, not text.
    expect(await screen.findByDisplayValue("Harmony in the Park Music Festival"))
      .toBeInTheDocument();
    expect(screen.queryByText(/“Harmony in the Park Music Festival”/))
      .not.toBeInTheDocument();
  });

  it("still quotes the source when it differs from the title", async () => {
    server({
      items: [{ ...batch().items[0], source_quote: "Sat 8/15, 2-8pm — benefit concert" }],
    });
    renderScreen(<MagicImportScreen />);
    await review();

    expect(await screen.findByText(/“Sat 8\/15, 2-8pm — benefit concert”/))
      .toBeInTheDocument();
  });

  it("keeps the filename out of the heading", async () => {
    /*
     * A photo from a phone is 40 characters of digits. As a heading it buries
     * the one number that matters and runs off the side of the screen.
     */
    server();
    renderScreen(<MagicImportScreen />);
    await review();

    const heading = await screen.findByRole("heading", { name: /proposal/i });
    expect(heading).toHaveTextContent("1 proposal");
    expect(heading).not.toHaveTextContent(FILENAME);
  });

  it("still says where the proposal came from, and what read it", async () => {
    server();
    renderScreen(<MagicImportScreen />);
    await review();

    // Scoped to the header: the filename is also the button in "Earlier
    // imports", which is a different thing that happens to share a name.
    const header = (await screen.findByRole("heading", { name: /proposal/i }))
      .parentElement!;
    expect(within(header).getByText(new RegExp(FILENAME.slice(0, 20))))
      .toHaveTextContent(/read by gemma4:12b on local/i);
  });
});

describe("Whose import is this", () => {
  /*
   * The gap this closes: an imported event reached the calendar belonging to
   * nobody, because nothing ever wrote the profile join, and a chore only got
   * one when the document happened to print a name. A school calendar is for
   * one child and there was no way to say so — seventy-two events had to be
   * reassigned by hand to find that out.
   */

  it("sends the chosen profile with the item it was chosen for", async () => {
    const api = server({ items: [batch().items[0], CHORE] });
    renderScreen(<MagicImportScreen />);
    await review();

    await userEvent.selectOptions(
      await screen.findByLabelText(/profile for harmony in the park/i), "4");
    await userEvent.click(screen.getByRole("button", { name: /add 2 selected/i }));

    await waitFor(() => expect(api.lastCall("POST", "/imports/1/decisions")).toBeTruthy());
    const sent = api.lastCall("POST", "/imports/1/decisions")!
      .body as { decisions: { code: string; action: string; payload?: Record<string, unknown> }[] };
    expect(sent.decisions).toContainEqual(
      { code: "E1", action: "edit", payload: { category_id: 4 } });
    // The chore was not touched, so it goes as a plain accept rather than an
    // edit carrying somebody else's profile.
    expect(sent.decisions).toContainEqual({ code: "C1", action: "accept" });
  });

  it("puts everything on one profile in a single choice", async () => {
    /*
     * The whole point. One document is one person's, and setting seventy-six
     * rows one at a time is data entry, not review.
     */
    const api = server({ items: [batch().items[0], CHORE] });
    renderScreen(<MagicImportScreen />);
    await review();

    await userEvent.selectOptions(
      await screen.findByLabelText(/put everything on/i), "4");
    await userEvent.click(screen.getByRole("button", { name: /add 2 selected/i }));

    await waitFor(() => expect(api.lastCall("POST", "/imports/1/decisions")).toBeTruthy());
    const sent = api.lastCall("POST", "/imports/1/decisions")!
      .body as { decisions: { code: string; payload?: Record<string, unknown> }[] };
    expect(sent.decisions.map((d) => [d.code, d.payload?.category_id]))
      .toEqual([["E1", 4], ["C1", 4]]);
  });

  it("lets one row disagree with what the batch was set to", async () => {
    const api = server({ items: [batch().items[0], CHORE] });
    renderScreen(<MagicImportScreen />);
    await review();

    await userEvent.selectOptions(
      await screen.findByLabelText(/put everything on/i), "4");
    await userEvent.selectOptions(
      screen.getByLabelText(/profile for join the pta/i), "1");
    await userEvent.click(screen.getByRole("button", { name: /add 2 selected/i }));

    await waitFor(() => expect(api.lastCall("POST", "/imports/1/decisions")).toBeTruthy());
    const sent = api.lastCall("POST", "/imports/1/decisions")!
      .body as { decisions: { code: string; payload?: Record<string, unknown> }[] };
    expect(sent.decisions.map((d) => [d.code, d.payload?.category_id]))
      .toEqual([["E1", 4], ["C1", 1]]);
  });

  it("can put an item back on nobody", async () => {
    /*
     * `null`, not an absent key: the server merges the payload over the
     * proposal, so "leave it alone" and "clear it" have to look different.
     */
    const api = server();
    renderScreen(<MagicImportScreen />);
    await review();

    const picker = await screen.findByLabelText(/profile for harmony in the park/i);
    await userEvent.selectOptions(picker, "4");
    await userEvent.selectOptions(picker, "");
    await userEvent.click(screen.getByRole("button", { name: /add 1 selected/i }));

    await waitFor(() => expect(api.lastCall("POST", "/imports/1/decisions")).toBeTruthy());
    const sent = api.lastCall("POST", "/imports/1/decisions")!
      .body as { decisions: { payload?: Record<string, unknown> }[] };
    expect(sent.decisions[0].payload).toEqual({ category_id: null });
  });

  it("offers no profile on a kind that cannot have one", async () => {
    /*
     * A list item belongs to a list and a meal to a date. The server refuses a
     * profile on either, so offering the control would be offering a 422.
     */
    server({
      items: [{
        ...CHORE, id: 3, code: "L1", kind: "list_item",
        payload: { summary: "Poster board", list_name: "Grocery" },
      }],
    });
    renderScreen(<MagicImportScreen />);
    await review();

    expect(await screen.findByDisplayValue("Poster board")).toBeInTheDocument();
    expect(screen.queryByLabelText(/profile for poster board/i))
      .not.toBeInTheDocument();
  });
});

describe("Importing a link", () => {
  it("sends the link to the server to fetch", async () => {
    /*
     * The fetch is deliberately server-side — that is what lets an `.ics`
     * behind a subscribe link work at all — so the screen's job is only to
     * hand over the URL (#162).
     */
    signedIn();
    const api = mockApi({
      "/imports": { batches: [] },
      "POST /imports/link": batch({ original_filename: "term.ics" }),
    });
    renderScreen(<MagicImportScreen />);

    await userEvent.type(await screen.findByLabelText(/link to a page/i),
                         "https://school.example/term.ics");
    await userEvent.click(screen.getByRole("button", { name: /import link/i }));

    await waitFor(() => expect(api.lastCall("POST", "/imports/link")?.body)
      .toEqual({ url: "https://school.example/term.ics" }));
    expect(await screen.findByRole("heading", { name: /proposal/i }))
      .toBeInTheDocument();
  });

  it("says why a link on our own network is refused", async () => {
    signedIn();
    mockApi({
      "/imports": { batches: [] },
      "POST /imports/link": new ApiFailure(
        422, "unprocessable",
        "localhost is on this network, and links are fetched by the server."),
    });
    renderScreen(<MagicImportScreen />);

    await userEvent.type(await screen.findByLabelText(/link to a page/i),
                         "http://localhost/x");
    await userEvent.click(screen.getByRole("button", { name: /import link/i }));

    expect(await screen.findByText(/fetched by the server/i)).toBeInTheDocument();
  });
});
