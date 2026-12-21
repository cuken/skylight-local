/*
 * Tasks.
 *
 * Both cases here were reported from the live app, and both are the kind that
 * look fine in a screenshot:
 *
 *  - "Add Chore" under Riley opened a dialog defaulted to Jordan.
 *  - "Add Chore" disappeared as soon as a column had anything in it — and
 *    because checking a chore *moves* it into the collapsed section rather
 *    than deleting it, a column could reach a state where the per-column
 *    button was unreachable for good.
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { TasksScreen } from "./Tasks";
import { mockApi, profile, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

const JORDAN = profile({ id: 1, label: "Jordan", color: "#6E9BE0" });
const RILEY = profile({ id: 2, label: "Riley", color: "#C05B4D" });

function chore(over: Record<string, unknown> = {}) {
  return {
    id: "10", chore_id: 10, summary: "Dishes", emoji: null, category_id: 1,
    date: null, start_time: null, kind: "anytime", status: "pending",
    star_value: 0, up_for_grabs: false, recurring: false, ...over,
  };
}

function server(chores: unknown[] = []) {
  signedIn();
  return mockApi({
    "/profiles": [JORDAN, RILEY],
    "/chores": { chores, completion: {}, today: "2026-08-09" },
    "POST /chores": (call: any) => ({ ...chore(), ...(call.body as object) }),
    "POST /chores/10/status": chore({ status: "completed" }),
  });
}

/** The card for one profile column. */
async function column(name: string) {
  const heading = await screen.findByRole("heading", { name });
  return heading.closest("section") as HTMLElement;
}

describe("Tasks", () => {
  it("pre-fills the profile of the column that opened the dialog", async () => {
    server();
    renderScreen(<TasksScreen />);

    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));

    // The reported bug: this defaulted to the first profile regardless of
    // which column was clicked. "Who" is now a multi-select — assigning one
    // chore to several people is one grouped assignment (#71) — so the
    // pre-fill shows as exactly that profile's chip being pressed.
    expect(await screen.findByRole("button", { name: "Riley", pressed: true }))
      .toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Jordan", pressed: false }))
      .toBeInTheDocument();
  });

  it("still pre-fills correctly once the column has chores in it", async () => {
    // The empty-state button and the persistent one must agree; they are
    // separate call sites and only one was fixed at first.
    server([chore({ category_id: RILEY.id })]);
    renderScreen(<TasksScreen />);

    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));
    expect(await screen.findByRole("button", { name: "Riley", pressed: true }))
      .toBeInTheDocument();
  });

  it("keeps Add Chore reachable when a column has chores", async () => {
    server([chore({ category_id: JORDAN.id })]);
    renderScreen(<TasksScreen />);

    const jordan = await column("Jordan");
    expect(within(jordan).getByRole("button", { name: /add chore/i }))
      .toBeInTheDocument();
  });

  it("keeps Add Chore reachable when everything is checked off", async () => {
    /*
     * The compounding case. A completed chore is not deleted — it is a star
     * ledger event — so it moves into the collapsed section and the column is
     * never "empty" again. With the button only in the empty state, this
     * column had no way to add anything, ever.
     */
    server([chore({ category_id: JORDAN.id, status: "completed" })]);
    renderScreen(<TasksScreen />);

    const jordan = await column("Jordan");
    expect(within(jordan).getByRole("button", { name: /add chore/i }))
      .toBeInTheDocument();
    expect(within(jordan).getByText(/all done/i)).toBeInTheDocument();
  });

  it("moves a checked chore into the collapsed section rather than deleting it", async () => {
    server([chore({ category_id: JORDAN.id, summary: "Dishes", status: "completed" })]);
    renderScreen(<TasksScreen />);

    const jordan = await column("Jordan");
    // Out of the working list...
    expect(within(jordan).queryByText("Dishes")).not.toBeInTheDocument();
    // ...but still there, and countable.
    const disclosure = within(jordan).getByRole("button", { name: /1 checked item/i });
    await userEvent.click(disclosure);
    expect(within(jordan).getByText("Dishes")).toBeInTheDocument();
  });

  it("sends the column's profile when the chore is saved", async () => {
    const api = server();
    renderScreen(<TasksScreen />);

    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Laundry");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("POST", "/chores")).toBeDefined());
    expect((api.lastCall("POST", "/chores")!.body as any).category_id)
      .toBe(RILEY.id);
  });

  it("says what to do first when there are no profiles at all", async () => {
    signedIn();
    mockApi({ "/profiles": [],
              "/chores": { chores: [], completion: {}, today: "2026-08-09" } });
    renderScreen(<TasksScreen />);
    expect(await screen.findByText(/add a profile first/i)).toBeInTheDocument();
  });
});

describe("Tasks — editing, groups and recurrence (#71)", () => {
  function editable(over: Record<string, unknown> = {}) {
    return chore({ chore_id: 10, group: "10", series: "10", routine_block: null,
                   completed_at: null, ...over });
  }

  it("assigns one chore to several people as a single grouped assignment", async () => {
    /*
     * The database-shaped half of this feature. Three people is three rows
     * sharing a `group`, and the client's serialiser drops a row whose group is
     * null — so a form that posted three independent chores would look right on
     * screen and be wrong underneath.
     */
    const api = server();
    renderScreen(<TasksScreen />);

    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Dishes");
    await userEvent.click(screen.getByRole("button", { name: "Jordan", pressed: false }));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() =>
      expect(api.lastCall("POST", "/chores/create_multiple")).toBeDefined());
    const body = api.lastCall("POST", "/chores/create_multiple")!.body as any;
    expect(body.category_ids.sort()).toEqual([RILEY.id, JORDAN.id].sort());
    // ...and emphatically not N separate creates.
    expect(api.lastCall("POST", "/chores")).toBeUndefined();
  });

  it("sends a plain create when only one person is picked", async () => {
    const api = server();
    renderScreen(<TasksScreen />);

    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Laundry");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("POST", "/chores")).toBeDefined());
    expect(api.lastCall("POST", "/chores/create_multiple")).toBeUndefined();
  });

  it("builds a weekly rule from the day picker", async () => {
    const api = server();
    renderScreen(<TasksScreen />);

    const jordan = await column("Jordan");
    await userEvent.click(within(jordan).getByRole("button", { name: /add chore/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Bins");
    await userEvent.selectOptions(screen.getByLabelText(/repeats/i), "weekly");
    await userEvent.click(screen.getByRole("button", { name: "Monday" }));
    await userEvent.click(screen.getByRole("button", { name: "Thursday" }));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("POST", "/chores")).toBeDefined());
    expect((api.lastCall("POST", "/chores")!.body as any).recurrence_set)
      .toBe("RRULE:FREQ=WEEKLY;BYDAY=MO,TH");
  });

  it("edits a chore in place", async () => {
    const api = mockApi({
      "/profiles": [JORDAN, RILEY],
      "/chores": { chores: [editable({ summary: "Dishes" })], completion: {},
                   today: "2026-08-09" },
      "PATCH /chores/10": editable({ summary: "Dishes properly" }),
    });
    signedIn();
    renderScreen(<TasksScreen />);

    const jordan = await column("Jordan");
    await userEvent.click(within(jordan).getByRole("button",
                                                { name: /actions for dishes/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /edit/i }));

    const what = await screen.findByLabelText(/what/i);
    await userEvent.clear(what);
    await userEvent.type(what, "Dishes properly");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("PATCH", "/chores/10")).toBeDefined());
    expect((api.lastCall("PATCH", "/chores/10")!.body as any).summary)
      .toBe("Dishes properly");
  });

  it("asks which rows a delete means when a chore is shared", async () => {
    /*
     * A row can belong to a series and to a multi-profile group at once, and
     * "delete" means something different for each. Guessing either leaves rows
     * behind or removes the chore from two other children as well.
     */
    signedIn();
    mockApi({
      "/profiles": [JORDAN, RILEY],
      "/chores": {
        chores: [editable({ summary: "Dishes", group: "7", recurring: true })],
        completion: {}, today: "2026-08-09",
      },
    });
    renderScreen(<TasksScreen />);

    const jordan = await column("Jordan");
    await userEvent.click(within(jordan).getByRole("button",
                                                { name: /actions for dishes/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /delete/i }));

    expect(await screen.findByRole("button", { name: /just this one/i }))
      .toBeInTheDocument();
    expect(screen.getByRole("button", { name: /stop it repeating/i }))
      .toBeInTheDocument();
    expect(screen.getByRole("button", { name: /everyone it was assigned to/i }))
      .toBeInTheDocument();
  });

  it("offers only a plain delete for a chore that belongs to nothing else", async () => {
    signedIn();
    mockApi({
      "/profiles": [JORDAN, RILEY],
      "/chores": { chores: [editable({ summary: "Dishes" })], completion: {},
                   today: "2026-08-09" },
    });
    renderScreen(<TasksScreen />);

    const jordan = await column("Jordan");
    await userEvent.click(within(jordan).getByRole("button",
                                                { name: /actions for dishes/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /delete/i }));

    expect(await screen.findByRole("button", { name: /delete it/i }))
      .toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /stop it repeating/i }))
      .not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /everyone it was assigned to/i }))
      .not.toBeInTheDocument();
  });

  it("shows routine block and up-for-grabs on the row", async () => {
    signedIn();
    mockApi({
      "/profiles": [JORDAN, RILEY],
      "/chores": {
        chores: [editable({ summary: "Teeth", routine_block: "morning",
                            up_for_grabs: true })],
        completion: {}, today: "2026-08-09",
      },
    });
    renderScreen(<TasksScreen />);

    const jordan = await column("Jordan");
    const row = within(jordan).getByText("Teeth").closest(".row") as HTMLElement;
    expect(within(row).getByText(/Morning/)).toBeInTheDocument();
    expect(within(row).getByText(/Up for grabs/)).toBeInTheDocument();
  });
  // ---- up for grabs (#158) -------------------------------------------------

  it("creates a task nobody owns, without naming anybody", async () => {
    /*
     * Reported from live use: there was no way to make one. Save stayed
     * disabled until a profile was chosen, which is the one thing "up for
     * grabs" means you are not doing.
     */
    const api = server();
    renderScreen(<TasksScreen />);

    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Empty the dishwasher");

    // Drop the pre-filled profile, then say it is for anybody.
    await userEvent.click(screen.getByRole("button", { name: "Riley", pressed: true }));
    await userEvent.click(screen.getByLabelText(/up for grabs/i));

    const save = screen.getByRole("button", { name: /^save$/i });
    expect(save).toBeEnabled();
    await userEvent.click(save);

    await waitFor(() => expect(api.lastCall("POST", "/chores")?.body).toMatchObject({
      summary: "Empty the dishwasher", up_for_grabs: true, category_id: null,
    }));
  });

  it("does not name an owner even when one is still selected", async () => {
    /*
     * Ticking the box with a profile still chosen is the contradiction the
     * server refuses to store — flagged for anybody, assigned to somebody.
     * What the person asked for is the flag.
     */
    const api = server();
    renderScreen(<TasksScreen />);

    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Bins");
    await userEvent.click(screen.getByLabelText(/up for grabs/i));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("POST", "/chores")?.body)
      .toMatchObject({ up_for_grabs: true, category_id: null }));
  });

  it("still needs somebody when it is not up for grabs", async () => {
    server();
    renderScreen(<TasksScreen />);

    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Bins");
    await userEvent.click(screen.getByRole("button", { name: "Riley", pressed: true }));

    expect(screen.getByRole("button", { name: /^save$/i })).toBeDisabled();
  });
});

describe("Tasks — the first column, and dating a task (#187, #189)", () => {
  it("puts unowned chores in Up for Grabs, and nobody else's there", async () => {
    // It used to be an "All profiles" column holding every chore unfiltered, so
    // an assigned chore appeared twice — here and under its owner — and the
    // unowned ones had no column of their own. The frame shows Up for Grabs.
    server([
      chore({ id: "1", chore_id: 1, summary: "Nobody's job", category_id: null,
              up_for_grabs: true }),
      chore({ id: "2", chore_id: 2, summary: "Jordan's job", category_id: 1 }),
    ]);
    renderScreen(<TasksScreen />);

    const grabs = await column("Up for Grabs");
    expect(within(grabs).getByText("Nobody's job")).toBeInTheDocument();
    expect(within(grabs).queryByText("Jordan's job")).not.toBeInTheDocument();

    // ...and it still belongs to its owner.
    const jordan = await column("Jordan");
    expect(within(jordan).getByText("Jordan's job")).toBeInTheDocument();
  });

  it("counts Up for Grabs itself, because the server will not", async () => {
    // `completion_by_category` skips up-for-grabs chores on purpose — "they
    // aren't committed to anybody yet" — so there is no key to look up and the
    // fraction has to be counted from what is rendered, as the frame does.
    server([
      chore({ id: "1", chore_id: 1, summary: "A", category_id: null,
              up_for_grabs: true, status: "completed" }),
      chore({ id: "2", chore_id: 2, summary: "B", category_id: null,
              up_for_grabs: true }),
    ]);
    renderScreen(<TasksScreen />);

    const grabs = await column("Up for Grabs");
    expect(within(grabs).getByText("1/2")).toBeInTheDocument();
  });

  it("sends the date chosen in the form, not the day on screen", async () => {
    // The reported bug: there was no date field at all, so a task could only be
    // made for whichever day the screen happened to be showing.
    const api = server();
    renderScreen(<TasksScreen />);

    const jordan = await column("Jordan");
    await userEvent.click(within(jordan).getByRole("button", { name: /add chore/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Dentist");

    const date = await screen.findByLabelText("Date");
    await userEvent.clear(date);
    await userEvent.type(date, "2026-09-03");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("POST", "/chores")).toBeDefined());
    expect((api.lastCall("POST", "/chores")!.body as any).date).toBe("2026-09-03");
  });
});

describe("Tasks — chore or routine, mirroring the frame (#222)", () => {
  it("groups a column the way the panel does, with a heading per part of day", async () => {
    server([
      chore({ id: "1", chore_id: 1, summary: "Make Bed",
              routine_block: "morning", recurring: true }),
      chore({ id: "2", chore_id: 2, summary: "Run the Dishwasher",
              routine_block: "evening", recurring: true }),
      chore({ id: "3", chore_id: 3, summary: "Organize Closet" }),
    ]);
    renderScreen(<TasksScreen />);
    const jordan = await column("Jordan");

    // Blocks in the order the day happens, then the ones that belong to no
    // block at all -- exactly the panel's order.
    const heads = within(jordan).getAllByRole("heading", { level: 4 })
      .map((h) => h.textContent);
    expect(heads).toEqual(["Morning", "Evening", "Chores"]);
  });

  it("does not label a column that is only ever chores", async () => {
    server([
      chore({ id: "1", chore_id: 1, summary: "Organize Closet" }),
      chore({ id: "2", chore_id: 2, summary: "Take out bins" }),
    ]);
    renderScreen(<TasksScreen />);
    const jordan = await column("Jordan");
    expect(within(jordan).queryByRole("heading", { level: 4 })).toBeNull();
  });

  it("offers Chore or Routine, and asks for a part of day only for a routine",
     async () => {
    server();
    renderScreen(<TasksScreen />);
    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));

    // A chore is dated and timed; it has no part of day.
    expect(screen.getByLabelText("Date")).toBeTruthy();
    expect(screen.queryByRole("group", { name: "In the" })).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Routine" }));

    // A routine is the other way round.
    expect(screen.getByRole("group", { name: "In the" })).toBeTruthy();
    expect(screen.queryByLabelText("Date")).toBeNull();
    expect(screen.queryByLabelText("Time")).toBeNull();
  });

  it("sends a routine as a block, and never as a date", async () => {
    const api = server();
    renderScreen(<TasksScreen />);
    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Hooked on Phonics");
    await userEvent.click(screen.getByRole("button", { name: "Routine" }));
    await userEvent.click(screen.getByRole("button", { name: "Evening" }));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("POST", "/chores")).toBeDefined());
    const body = api.lastCall("POST", "/chores")!.body as Record<string, unknown>;
    expect(body.routine_block).toBe("evening");
    expect(body.date).toBeNull();
    expect(body.start_time).toBeNull();
    // A routine that repeats on nothing is not a routine.
    expect(body.recurrence_set).toBeTruthy();
  });

  it("sends a chore with no block, so it lands under Chores", async () => {
    const api = server();
    renderScreen(<TasksScreen />);
    const riley = await column("Riley");
    await userEvent.click(within(riley).getByRole("button", { name: /add chore/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Organize Closet");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("POST", "/chores")).toBeDefined());
    const body = api.lastCall("POST", "/chores")!.body as Record<string, unknown>;
    expect(body.routine_block).toBeNull();
  });

  it("opens an existing routine as a routine", async () => {
    server([chore({ id: "1", chore_id: 1, summary: "Make Bed",
                    routine_block: "morning", recurring: true })]);
    renderScreen(<TasksScreen />);
    await userEvent.click(await screen.findByRole("button",
                                                  { name: /actions for make bed/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /edit/i }));

    expect(screen.getByRole("button", { name: "Routine" }).getAttribute("aria-pressed"))
      .toBe("true");
    expect(screen.getByRole("button", { name: "Morning" }).getAttribute("aria-pressed"))
      .toBe("true");
  });
});

describe("Tasks — an edit sends only what it changed (#221)", () => {
  const existing = () => chore({
    id: "7", chore_id: 7, summary: "Hooked on Phonics", category_id: RILEY.id,
    star_value: 2, routine_block: "morning", recurring: true,
  });

  async function openEdit(summary: string) {
    await userEvent.click(await screen.findByRole(
      "button", { name: new RegExp(`actions for ${summary}`, "i") }));
    await userEvent.click(screen.getByRole("menuitem", { name: /edit/i }));
  }

  it("does not resend a field the form never touched", async () => {
    /*
     * The reported bug, in its exact shape: 2 stars set from one device, then
     * an unrelated edit from a second whose cached copy still said 0. Every
     * field went on every save, so the second save reverted the first — with a
     * cheerful 200 carrying the reverted value.
     */
    const api = server([existing()]);
    renderScreen(<TasksScreen />);
    await openEdit("Hooked on Phonics");
    await userEvent.clear(screen.getByLabelText(/what/i));
    await userEvent.type(screen.getByLabelText(/what/i), "Phonics");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("PATCH", "/chores/7")).toBeDefined());
    const body = api.lastCall("PATCH", "/chores/7")!.body as Record<string, unknown>;
    expect(body).toEqual({ summary: "Phonics" });
    expect("star_value" in body).toBe(false);
  });

  it("still sends a field the form did touch", async () => {
    const api = server([existing()]);
    renderScreen(<TasksScreen />);
    await openEdit("Hooked on Phonics");
    await userEvent.clear(screen.getByLabelText("Stars"));
    await userEvent.type(screen.getByLabelText("Stars"), "3");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("PATCH", "/chores/7")).toBeDefined());
    const body = api.lastCall("PATCH", "/chores/7")!.body as Record<string, unknown>;
    expect(body.star_value).toBe(3);
    expect("summary" in body).toBe(false);
  });

  it("lets the stars box be emptied while it is being edited", async () => {
    /*
     * Reported from an iPad: the "0" in Stars could not be deleted, only
     * selected and typed over. The field held a number, so clearing it sent
     * "" through `Number(...) || 0` and the 0 reappeared under the cursor —
     * and typing after it gave "05" rather than "5".
     */
    server([existing()]);
    renderScreen(<TasksScreen />);
    await openEdit("Hooked on Phonics");
    const stars = screen.getByLabelText("Stars") as HTMLInputElement;

    await userEvent.clear(stars);
    expect(stars.value).toBe("");

    await userEvent.type(stars, "5");
    expect(stars.value).toBe("5");
  });

  it("saves an emptied stars box as no stars", async () => {
    const api = server([existing()]);
    renderScreen(<TasksScreen />);
    await openEdit("Hooked on Phonics");
    await userEvent.clear(screen.getByLabelText("Stars"));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("PATCH", "/chores/7")).toBeDefined());
    const body = api.lastCall("PATCH", "/chores/7")!.body as Record<string, unknown>;
    expect(body.star_value).toBe(0);
  });

  it("sends the block when a chore is turned into a routine", async () => {
    const api = server([chore({ id: "8", chore_id: 8, summary: "Tidy",
                                category_id: RILEY.id })]);
    renderScreen(<TasksScreen />);
    await openEdit("Tidy");
    await userEvent.click(screen.getByRole("button", { name: "Routine" }));
    await userEvent.click(screen.getByRole("button", { name: "Evening" }));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("PATCH", "/chores/8")).toBeDefined());
    const body = api.lastCall("PATCH", "/chores/8")!.body as Record<string, unknown>;
    expect(body.routine_block).toBe("evening");
  });

  it("sends nothing at all when nothing was edited", async () => {
    /*
     * Opening a task and pressing Save must be a no-op. Before, it rewrote
     * every field from the form's idea of them — which is how a stale tab did
     * its damage without anybody meaning to change a thing.
     */
    const api = server([existing()]);
    renderScreen(<TasksScreen />);
    await openEdit("Hooked on Phonics");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("PATCH", "/chores/7")).toBeDefined());
    expect(api.lastCall("PATCH", "/chores/7")!.body).toEqual({});
  });
});
