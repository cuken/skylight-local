/*
 * Lists — sections, reordering and bulk actions (#71).
 *
 * The reorder cases drive the buttons rather than dragging: jsdom has no drag,
 * and the buttons exist anyway because a list you can only reorder with a mouse
 * is one half the household cannot reorder. Both paths call the same mutation.
 */
import { describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ListsScreen } from "./Lists";
import { mockApi, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

function item(over: Record<string, unknown> = {}) {
  return { id: 1, label: "Milk", status: "pending", section: null,
           position: 1, ...over };
}

function list(over: Record<string, unknown> = {}) {
  return {
    id: 5, label: "Groceries", kind: "shopping", color: "#6E9BE0", position: 0,
    default_grocery_list: true, hide_on_device: false, items: [], sections: [],
    ...over,
  };
}

function server(lists: unknown[]) {
  signedIn();
  return mockApi({
    "/lists": lists,
    "POST /lists/items/1/move": item(),
    "POST /lists/items/2/move": item({ id: 2 }),
    "POST /lists/items/bulk_destroy": { deleted: [1, 2] },
    "POST /lists/items/bulk_section": [],
    "POST /lists/5/clear_completed": list(),
    "PATCH /lists/5": list(),
  });
}

/** The card for one list. */
async function card(name: string) {
  const heading = await screen.findByRole("heading", { name });
  return heading.closest("section") as HTMLElement;
}

describe("Lists", () => {
  it("groups items under their section headings", async () => {
    server([list({
      sections: ["Dairy", "Produce"],
      items: [
        item({ id: 1, label: "Bread" }),
        item({ id: 2, label: "Milk", section: "Dairy", position: 1 }),
        item({ id: 3, label: "Apples", section: "Produce", position: 1 }),
      ],
    })]);
    renderScreen(<ListsScreen />);

    const groceries = await card("Groceries");
    expect(within(groceries).getByRole("heading", { name: "Dairy" }))
      .toBeInTheDocument();
    expect(within(groceries).getByRole("heading", { name: "Produce" }))
      .toBeInTheDocument();
    // Unsectioned items still render, with no heading of their own.
    expect(within(groceries).getByText("Bread")).toBeInTheDocument();
  });

  it("moves an item down by placing it after the next one", async () => {
    const api = server([list({
      items: [item({ id: 1, label: "Milk", position: 1 }),
              item({ id: 2, label: "Eggs", position: 2 })],
    })]);
    renderScreen(<ListsScreen />);

    const groceries = await card("Groceries");
    await userEvent.click(
      within(groceries).getByRole("button", { name: /move milk down/i }));

    await waitFor(() =>
      expect(api.lastCall("POST", "/lists/items/1/move")).toBeDefined());
    expect((api.lastCall("POST", "/lists/items/1/move")!.body as any).after_item_id)
      .toBe(2);
  });

  it("moves an item to the top by anchoring on nothing", async () => {
    const api = server([list({
      items: [item({ id: 1, label: "Milk", position: 1 }),
              item({ id: 2, label: "Eggs", position: 2 })],
    })]);
    renderScreen(<ListsScreen />);

    const groceries = await card("Groceries");
    await userEvent.click(
      within(groceries).getByRole("button", { name: /move eggs up/i }));

    await waitFor(() =>
      expect(api.lastCall("POST", "/lists/items/2/move")).toBeDefined());
    // `null` is "first in the section", which is what the server expects.
    expect((api.lastCall("POST", "/lists/items/2/move")!.body as any).after_item_id)
      .toBeNull();
  });

  it("cannot move the first item up or the last item down", async () => {
    server([list({
      items: [item({ id: 1, label: "Milk", position: 1 }),
              item({ id: 2, label: "Eggs", position: 2 })],
    })]);
    renderScreen(<ListsScreen />);

    const groceries = await card("Groceries");
    expect(within(groceries).getByRole("button", { name: /move milk up/i }))
      .toBeDisabled();
    expect(within(groceries).getByRole("button", { name: /move eggs down/i }))
      .toBeDisabled();
  });

  it("bulk-moves the selected items into a section", async () => {
    const api = server([list({
      sections: ["Dairy"],
      items: [item({ id: 1, label: "Milk" }), item({ id: 2, label: "Eggs" })],
    })]);
    renderScreen(<ListsScreen />);

    const groceries = await card("Groceries");
    await userEvent.click(within(groceries).getByLabelText(/select milk/i));
    await userEvent.click(within(groceries).getByLabelText(/select eggs/i));
    expect(within(groceries).getByText(/2 selected/i)).toBeInTheDocument();

    await userEvent.selectOptions(
      within(groceries).getByLabelText(/move selected to section/i), "Dairy");

    await waitFor(() =>
      expect(api.lastCall("POST", "/lists/items/bulk_section")).toBeDefined());
    const body = api.lastCall("POST", "/lists/items/bulk_section")!.body as any;
    expect(body.item_ids.sort()).toEqual([1, 2]);
    expect(body.section).toBe("Dairy");
  });

  it("bulk-deletes the selected items in one call", async () => {
    const api = server([list({
      items: [item({ id: 1, label: "Milk" }), item({ id: 2, label: "Eggs" })],
    })]);
    renderScreen(<ListsScreen />);

    const groceries = await card("Groceries");
    await userEvent.click(within(groceries).getByLabelText(/select milk/i));
    await userEvent.click(within(groceries).getByLabelText(/select eggs/i));
    await userEvent.click(within(groceries).getByRole("button", { name: /^delete$/i }));

    await waitFor(() =>
      expect(api.lastCall("POST", "/lists/items/bulk_destroy")).toBeDefined());
    expect((api.lastCall("POST", "/lists/items/bulk_destroy")!.body as any)
      .item_ids.sort()).toEqual([1, 2]);
  });

  it("adds an item straight into a section", async () => {
    const api = mockApi({
      "/lists": [list({ sections: ["Dairy"] })],
      "POST /lists/5/items": item({ section: "Dairy" }),
    });
    signedIn();
    renderScreen(<ListsScreen />);

    const groceries = await card("Groceries");
    await userEvent.type(within(groceries).getByLabelText(/add an item/i), "Butter");
    await userEvent.type(within(groceries).getByLabelText(/^section$/i), "Dairy");
    await userEvent.click(within(groceries).getByRole("button", { name: /^add$/i }));

    await waitFor(() =>
      expect(api.lastCall("POST", "/lists/5/items")).toBeDefined());
    expect((api.lastCall("POST", "/lists/5/items")!.body as any).section)
      .toBe("Dairy");
  });

  it("clears the checked items from the list menu", async () => {
    const api = server([list({
      items: [item({ id: 1, label: "Milk", status: "completed" })],
    })]);
    renderScreen(<ListsScreen />);

    const groceries = await card("Groceries");
    await userEvent.click(
      within(groceries).getByRole("button", { name: /actions for groceries/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /clear checked/i }));

    await waitFor(() =>
      expect(api.lastCall("POST", "/lists/5/clear_completed")).toBeDefined());
  });

  it("renames a list and can nominate it for recipe ingredients", async () => {
    const api = server([list({ default_grocery_list: false })]);
    renderScreen(<ListsScreen />);

    const groceries = await card("Groceries");
    await userEvent.click(
      within(groceries).getByRole("button", { name: /actions for groceries/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /rename/i }));

    const name = await screen.findByLabelText(/name/i);
    await userEvent.clear(name);
    await userEvent.type(name, "Big Shop");
    await userEvent.click(screen.getByLabelText(/recipe ingredients/i));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => expect(api.lastCall("PATCH", "/lists/5")).toBeDefined());
    const body = api.lastCall("PATCH", "/lists/5")!.body as any;
    expect(body.label).toBe("Big Shop");
    expect(body.default_grocery_list).toBe(true);
  });
});

describe("Copy list (#241)", () => {
  const groceries = () => list({
    label: "Groceries",
    items: [
      { id: 1, label: "Milk", status: "completed", section: null, position: 1 },
      { id: 2, label: "Eggs", status: "pending", section: null, position: 2 },
    ],
  });

  async function openMenuFor(label: string) {
    await userEvent.click(await screen.findByRole(
      "button", { name: new RegExp(`actions for ${label}`, "i") }));
  }

  it("puts the whole list on the clipboard from the ⋯ menu", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    server([groceries()]);
    renderScreen(<ListsScreen />);

    await openMenuFor("Groceries");
    await userEvent.click(screen.getByRole("menuitem", { name: /copy list/i }));

    await waitFor(() => expect(writeText).toHaveBeenCalled());
    expect(writeText.mock.calls[0][0])
      .toBe("Groceries\n[x] Milk\n[ ] Eggs");
    vi.unstubAllGlobals();
  });

  it("says it copied, because the clipboard shows nothing itself", async () => {
    vi.stubGlobal("navigator", {
      ...navigator, clipboard: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    server([groceries()]);
    renderScreen(<ListsScreen />);

    await openMenuFor("Groceries");
    await userEvent.click(screen.getByRole("menuitem", { name: /copy list/i }));

    const note = await screen.findByRole("status");
    expect(note.textContent).toContain("Copied");
    expect(note.textContent).toContain("2 items");
    vi.unstubAllGlobals();
  });

  it("says so when there is no clipboard, instead of looking successful", async () => {
    /*
     * `navigator.clipboard` is absent outside a secure context. A menu item
     * that closes silently is indistinguishable from one that worked, which is
     * the failure this message exists to prevent.
     */
    vi.stubGlobal("navigator", { ...navigator, clipboard: undefined });
    server([groceries()]);
    renderScreen(<ListsScreen />);

    await openMenuFor("Groceries");
    await userEvent.click(screen.getByRole("menuitem", { name: /copy list/i }));

    const note = await screen.findByRole("status");
    expect(note.textContent).toMatch(/could not copy/i);
    expect(note.textContent).toMatch(/https/i);
    vi.unstubAllGlobals();
  });
});
