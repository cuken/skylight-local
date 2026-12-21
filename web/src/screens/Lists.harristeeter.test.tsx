/*
 * Sending a list to Harris Teeter (#137).
 *
 * The cases worth pinning are the *setup* ones. Unlike Amazon, this holds a
 * credential and a chosen store, so a household can be in three states that each
 * need a different action — and collapsing them into one "something went wrong"
 * is what makes an integration feel broken rather than unfinished.
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ListsScreen } from "./Lists";
import { ApiFailure, mockApi, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

function list(over: Record<string, unknown> = {}) {
  return {
    id: 1, label: "Groceries", kind: "shopping", color: "#6E9BE0", position: 0,
    default_grocery_list: true, hide_on_device: false, sections: [],
    items: [
      { id: 10, label: "whole milk", status: "pending", section: null, position: 1 },
      { id: 11, label: "flibbertigibbet", status: "pending", section: null,
        position: 2 },
    ],
    ...over,
  };
}

const READY = { configured: true, connected: true, status: "active",
                store_id: "09700205",
                store_name: "Harris Teeter - Fifth and Poplar" };

function result(over: Record<string, unknown> = {}) {
  return {
    store: "Harris Teeter - Fifth and Poplar",
    items: [
      { item_id: 10, label: "whole milk", status: "matched",
        upc: "0007203673810", title: "Harris Teeter Vitamin D Whole Milk",
        size: "1/2 gal", price: "$1.79", detail: null },
      { item_id: 11, label: "flibbertigibbet", status: "no_match", upc: null,
        title: null, size: null, price: null, detail: "Nothing matched." },
    ],
    ...over,
  };
}

function server(status: unknown = READY, extra: Record<string, unknown> = {}) {
  signedIn();
  return mockApi({
    "/lists": [list()],
    "/kroger/status": status,
    "POST /lists/1/harristeeter": result(),
    "POST /lists/1/harristeeter/cart": {
      added: 1, cart_url: "https://www.harristeeter.com/cart" },
    "POST /lists/items/bulk_status": { updated: 1 },
    "POST /lists/items/10/move": {},
    "POST /lists/items/11/move": {},
    ...extra,
  });
}

async function openDialog() {
  await userEvent.click(
    await screen.findByRole("button", { name: /harris teeter/i }));
  return await screen.findByRole("dialog");
}

describe("Send a list to Harris Teeter", () => {
  it("sits beside the Amazon button on a shopping list", async () => {
    server();
    renderScreen(<ListsScreen />);

    expect(await screen.findByRole("button", { name: /harris teeter/i }))
      .toBeInTheDocument();
    expect(screen.getByRole("button", { name: /amazon/i })).toBeInTheDocument();
  });

  it("is not offered on a to-do list", async () => {
    signedIn();
    mockApi({ "/lists": [list({ kind: "to_do" })], "/kroger/status": READY });
    renderScreen(<ListsScreen />);

    await screen.findByRole("heading", { name: "Groceries" });
    expect(screen.queryByRole("button", { name: /harris teeter/i }))
      .not.toBeInTheDocument();
  });

  it("is not offered when everything is checked off", async () => {
    signedIn();
    mockApi({
      "/lists": [list({ items: [{ id: 10, label: "milk", status: "completed",
                                  section: null, position: 1 }] })],
      "/kroger/status": READY,
    });
    renderScreen(<ListsScreen />);

    await screen.findByRole("heading", { name: "Groceries" });
    expect(screen.queryByRole("button", { name: /harris teeter/i }))
      .not.toBeInTheDocument();
  });

  it("shows what each item became, and what it cost", async () => {
    server();
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    await waitFor(() =>
      expect(within(dialog).getByText(/check these 1/i)).toBeInTheDocument());
    expect(within(dialog).getByText(/Vitamin D Whole Milk/)).toBeInTheDocument();
    expect(within(dialog).getByText("$1.79")).toBeInTheDocument();
  });

  it("shows what did not match rather than dropping it", async () => {
    /*
     * The rule #122 wrote down: a list that silently omits what it could not
     * find is one you cannot trust to be complete.
     */
    server();
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    await waitFor(() =>
      expect(within(dialog).getByText(/not going in the cart/i))
        .toBeInTheDocument());
    expect(within(dialog).getByText("flibbertigibbet")).toBeInTheDocument();
    expect(within(dialog).getByText("Nothing matched.")).toBeInTheDocument();
  });

  it("offers a cart link once items have landed", async () => {
    server();
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    await userEvent.click(
      await within(dialog).findByRole("button", { name: /add 1 to cart/i }));

    const link = await within(dialog).findByRole("link", { name: /open cart/i });
    expect(link).toHaveAttribute("href", "https://www.harristeeter.com/cart");
  });

  // -------------------------------------------------------------------------
  // review, then send, then tick off (parity with Amazon: #134, #135)
  // -------------------------------------------------------------------------

  it("sends nothing until the household says so", async () => {
    /*
     * The property the whole flow rests on. A Kroger cart is real and we do not
     * edit it afterwards, so opening the dialog must not put anything in it.
     */
    const api = server();
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    await within(dialog).findByRole("button", { name: /add 1 to cart/i });
    expect(api.calls.some((c) => c.path.endsWith("/harristeeter/cart")))
      .toBe(false);
  });

  it("a rejected match never reaches the cart", async () => {
    const api = server({ ...READY }, {
      "POST /lists/1/harristeeter": result({
        items: [
          { item_id: 10, label: "whole milk", status: "matched",
            upc: "0007203673810", title: "Harris Teeter Vitamin D Whole Milk",
            size: "1/2 gal", price: "$1.79", detail: null, quantity: 1 },
          { item_id: 11, label: "large eggs", status: "matched",
            upc: "0007203663220", title: "Harris Teeter Large Grade A Eggs",
            size: "12 ct", price: "$1.99", detail: null, quantity: 1 },
        ],
      }),
    });
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    await userEvent.click(
      await within(dialog).findByRole("button", { name: /do not add whole milk/i }));
    await userEvent.click(
      await within(dialog).findByRole("button", { name: /add 1 to cart/i }));

    await waitFor(() => expect(
      api.lastCall("POST", "/lists/1/harristeeter/cart")?.body)
      .toEqual({ picks: [{ upc: "0007203663220", quantity: 1 }] }));
  });

  it("says why a rejected item is still on the list", async () => {
    server();
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    await userEvent.click(
      await within(dialog).findByRole("button", { name: /do not add whole milk/i }));
    expect(within(dialog).getByText(/you said no to this match/i))
      .toBeInTheDocument();
  });

  it("cannot un-add once it is in the cart", async () => {
    /*
     * There is no way to take something back out of a Kroger cart, so a ✕ that
     * remained would be a button that lies.
     */
    server();
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    await userEvent.click(
      await within(dialog).findByRole("button", { name: /add 1 to cart/i }));

    await within(dialog).findByRole("button", { name: /bought these 1/i });
    expect(within(dialog).queryByRole("button", { name: /do not add/i }))
      .not.toBeInTheDocument();
  });

  it("ticks off exactly what was in the cart, and floats the rest to the top",
     async () => {
    /*
     * #135's rule: never tick off something that was not in the cart. The
     * unmatched item is not bought — it is the first thing on the list after.
     */
    const api = server();
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    await userEvent.click(
      await within(dialog).findByRole("button", { name: /add 1 to cart/i }));
    await userEvent.click(
      await within(dialog).findByRole("button", { name: /bought these 1/i }));

    await waitFor(() => expect(
      api.lastCall("POST", "/lists/items/bulk_status")?.body)
      .toEqual({ item_ids: [10], status: "completed" }));
    // The one that did not match is not ticked off — it floats to the top.
    expect(api.calls.some((c) => c.path === "/lists/items/11/move")).toBe(true);
    expect(api.calls.some((c) => c.path === "/lists/items/10/move")).toBe(false);
  });

  it("says when the store has nothing in the size that was asked for", async () => {
    /*
     * `1% Milk 1gal` at a store with no 1% gallon. The closest match is still
     * offered — an empty answer helps nobody — but this is the screen where
     * saying no is free, so it has to say so here (#161).
     */
    server({ ...READY }, {
      "POST /lists/1/harristeeter": result({
        items: [
          { item_id: 10, label: "1% Milk 1gal", status: "matched",
            upc: "0001111042856", title: "Simple Truth Organic Skim Fat Free Milk",
            size: "1/2 gal", price: "$4.29", detail: null, quantity: 1,
            caution: "Nothing here matched the size or type asked for." },
        ],
      }),
    });
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    expect(await within(dialog).findByText(/nothing here matched the size/i))
      .toBeInTheDocument();
    // Still offered, not withheld.
    expect(within(dialog).getByRole("button", { name: /add 1 to cart/i }))
      .toBeEnabled();
  });

  // -------------------------------------------------------------------------
  // the three setup states
  // -------------------------------------------------------------------------

  it("asks you to sign in when nothing is connected — and sends nothing", async () => {
    const api = server({ configured: true, connected: false, status: null,
                         store_id: null, store_name: null });
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    expect(await within(dialog).findByRole("button",
                                           { name: /connect harris teeter/i }))
      .toBeInTheDocument();
    // Firing the hand-off just to render its failure would be asking the server
    // a question we already know the answer to.
    expect(api.lastCall("POST", "/lists/1/harristeeter")).toBeUndefined();
  });

  it("asks which shop when connected but no store is chosen", async () => {
    const api = server({ configured: true, connected: true, status: "active",
                         store_id: null, store_name: null });
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    expect(await within(dialog).findByLabelText(/zip code/i)).toBeInTheDocument();
    expect(api.lastCall("POST", "/lists/1/harristeeter")).toBeUndefined();
  });

  it("finds stores by ZIP and remembers the one you pick", async () => {
    const api = server(
      { configured: true, connected: true, status: "active", store_id: null,
        store_name: null },
      { "/kroger/stores": [
          { location_id: "09700205", name: "Harris Teeter - Fifth and Poplar",
            address: "325 W 6th St, Charlotte, NC" }],
        "PUT /kroger/store": READY });
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    await userEvent.type(await within(dialog).findByLabelText(/zip code/i), "28202");
    await userEvent.click(within(dialog).getByRole("button", { name: /find/i }));

    await userEvent.click(
      await within(dialog).findByRole("button", { name: /fifth and poplar/i }));

    await waitFor(() =>
      expect(api.lastCall("PUT", "/kroger/store")).toBeDefined());
    expect((api.lastCall("PUT", "/kroger/store")!.body as any).location_id)
      .toBe("09700205");
  });

  it("asks you to reconnect when the grant has died", async () => {
    server({ configured: true, connected: true, status: "needs_reauth",
             store_id: "09700205", store_name: "Harris Teeter" });
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    expect(await within(dialog).findByText(/sign-in has expired/i))
      .toBeInTheDocument();
  });

  it("says so plainly when the server has no credentials at all", async () => {
    server({ configured: false, connected: false, status: null,
             store_id: null, store_name: null });
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    expect(await within(dialog).findByText(/no harris teeter credentials/i))
      .toBeInTheDocument();
    expect(within(dialog).queryByRole("button",
                                      { name: /connect harris teeter/i }))
      .not.toBeInTheDocument();
  });

  it("surfaces a real failure from the hand-off", async () => {
    server(READY, {
      "POST /lists/1/harristeeter": new ApiFailure(
        502, "error", "Kroger returned 503."),
    });
    renderScreen(<ListsScreen />);
    const dialog = await openDialog();

    expect(await within(dialog).findByText(/Kroger returned 503/))
      .toBeInTheDocument();
  });
});
