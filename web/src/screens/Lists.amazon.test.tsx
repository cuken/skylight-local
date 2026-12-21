/*
 * Sending a list to Amazon (#122).
 *
 * The behaviour worth pinning is what happens when matching goes *badly*, which
 * is the normal case for a grocery list: a search page is a guess, and the
 * design commits to showing that guess rather than hiding it. So the cases here
 * are "some items did not match" and "product lookup is off entirely", not just
 * the happy path.
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ListsScreen } from "./Lists";
import { mockApi, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

function list(over: Record<string, unknown> = {}) {
  return {
    id: 1, label: "Groceries", kind: "shopping", color: "#6E9BE0", position: 0,
    default_grocery_list: true, hide_on_device: false, sections: [],
    items: [
      { id: 10, label: "milk", status: "pending", section: null, position: 1 },
      { id: 11, label: "unobtainium", status: "pending", section: null, position: 2 },
    ],
    ...over,
  };
}

function handoff(over: Record<string, unknown> = {}) {
  return {
    list_id: 1,
    cart_urls: ["https://www.amazon.com/associates/addtocart?ASIN.1=B00000MILK"],
    matched: 1,
    unmatched: 1,
    search_enabled: true,
    items: [
      { item_id: 10, label: "milk", status: "matched", asin: "B00000MILK",
        title: "Happy Belly Whole Milk", price: "$3.46",
        add_url: "https://www.amazon.com/wishlist/add?u=x&t=milk", detail: null },
      { item_id: 11, label: "unobtainium", status: "no_match", asin: null,
        title: null, price: null,
        add_url: "https://www.amazon.com/wishlist/add?u=y&t=unobtainium",
        detail: "No product matched." },
    ],
    ...over,
  };
}

function server(lists: unknown[], result: unknown = handoff()) {
  signedIn();
  return mockApi({
    "/lists": lists,
    "POST /lists/1/amazon": result,
    // Rebuilt server-side, so the stub echoes whichever ASINs survived.
    "POST /lists/1/amazon/cart": (call: any) => ({
      cart_urls: call.body.asins.length
        ? [`https://www.amazon.com/associates/addtocart?${
            call.body.asins.map((a: string, n: number) =>
              `ASIN.${n + 1}=${a}&Quantity.${n + 1}=1`).join("&")
          }&AssociateTag=skylightlocal-20`]
        : [],
    }),
    "POST /lists/items/10/move": {},
    "POST /lists/items/11/move": {},
    "POST /lists/items/bulk_status": [],
  });
}

async function openDialog() {
  await userEvent.click(await screen.findByRole("button", { name: "Amazon" }));
  return await screen.findByRole("dialog");
}

describe("Send a list to Amazon", () => {
  it("offers one cart link for everything that matched", async () => {
    server([list()]);
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    const cart = await within(dialog).findByRole("link", { name: /add 1 to amazon cart/i });
    expect(cart).toHaveAttribute(
      "href", "https://www.amazon.com/associates/addtocart?ASIN.1=B00000MILK");
    // New tab, and no window.opener back into the app.
    expect(cart).toHaveAttribute("rel", expect.stringContaining("noopener"));
  });

  it("shows what each item actually became", async () => {
    server([list()]);
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    // The guess is visible: "milk" resolved to a specific product, at a price.
    expect(await within(dialog).findByText("Happy Belly Whole Milk")).toBeInTheDocument();
    expect(within(dialog).getByText("$3.46")).toBeInTheDocument();
  });

  it("gives unmatched items their own link rather than dropping them", async () => {
    server([list()]);
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    expect(await within(dialog).findByText(/1 staying on the list/i))
      .toBeInTheDocument();
    expect(within(dialog).getByRole("link", { name: /search/i }))
      .toHaveAttribute("href", "https://www.amazon.com/wishlist/add?u=y&t=unobtainium");
  });

  it("explains itself when product lookup is off", async () => {
    server([list()], handoff({
      cart_urls: [], matched: 0, unmatched: 2, search_enabled: false,
      items: handoff().items.map((i) => ({ ...i, status: "blocked", asin: null })),
    }));
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    expect(await within(dialog).findByText(/product lookup is off/i)).toBeInTheDocument();
    expect(within(dialog).queryByRole("link", { name: /amazon cart/i })).toBeNull();
  });

  it("splits a list too long for one URL into several links", async () => {
    server([list()], handoff({
      cart_urls: ["https://www.amazon.com/associates/addtocart?ASIN.1=A",
                  "https://www.amazon.com/associates/addtocart?ASIN.1=B"],
      matched: 2, unmatched: 0,
    }));
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    expect(await within(dialog).findByRole("link", { name: /1 of 2/ })).toBeInTheDocument();
    expect(within(dialog).getByRole("link", { name: /2 of 2/ })).toBeInTheDocument();
  });

  it("says to retry when Amazon throttles the lookup", async () => {
    server([list()], handoff({
      cart_urls: [], matched: 0, unmatched: 2, search_enabled: true,
      items: handoff().items.map((i) => ({
        ...i, status: "blocked", asin: null, title: null, price: null,
        detail: "Amazon refused the search request.",
      })),
    }));
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    expect(await within(dialog).findByText(/turned the lookup away/i))
      .toBeInTheDocument();
    expect(within(dialog).getByText(/try again in a minute/i)).toBeInTheDocument();
    // Still actionable while throttled — the per-item links need no lookup.
    expect(within(dialog).getAllByRole("link", { name: /search/i })).toHaveLength(2);
  });

  it("drops a rejected match from the cart link and keeps it on the list", async () => {
    const { calls } = server([list()]);
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    await within(dialog).findByText("Happy Belly Whole Milk");
    await userEvent.click(within(dialog).getByRole("button",
      { name: /not a match: milk/i }));

    // The cart link no longer carries the rejected ASIN — otherwise the
    // correction is cosmetic and you buy it anyway.
    await waitFor(() => {
      const cart = within(dialog).queryByRole("link", { name: /amazon cart/i });
      expect(cart?.getAttribute("href") ?? "").not.toContain("B00000MILK");
    });

    // And it was floated to the top of the list rather than ticked off.
    expect(calls.some((c) => c.path === "/lists/items/10/move"
      && (c.body as any).after_item_id === null)).toBe(true);
    expect(calls.some((c) => c.path === "/lists/items/bulk_status")).toBe(false);
  });

  it("rejecting the only match removes the cart button entirely", async () => {
    server([list()], handoff({
      cart_urls: ["https://www.amazon.com/associates/addtocart?ASIN.1=B00000MILK"],
      matched: 1, unmatched: 1,
    }));
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    await userEvent.click(await within(dialog).findByRole("button",
      { name: /not a match: milk/i }));

    await waitFor(() => {
      expect(within(dialog).queryByRole("link", { name: /amazon cart/i })).toBeNull();
    });
  });

  it("ticks off only what was in the cart, and floats the rest to the top", async () => {
    const { calls } = server([list()]);
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    await userEvent.click(await within(dialog).findByRole("button",
      { name: /bought these 1/i }));

    await waitFor(() => {
      const tick = calls.find((c) => c.path === "/lists/items/bulk_status");
      expect(tick).toBeDefined();
      // item 10 matched; item 11 did not and must survive as pending. This is
      // the requirement the whole feature exists for.
      expect((tick!.body as any).item_ids).toEqual([10]);
      expect((tick!.body as any).status).toBe("completed");
    });
    expect(calls.some((c) => c.path === "/lists/items/11/move")).toBe(true);
  });

  it("labels the button with the count, not a claim about the whole list", async () => {
    server([list()]);
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    // One matched of two pending — the label must not say "all".
    expect(await within(dialog).findByRole("button", { name: /bought these 1/i }))
      .toBeInTheDocument();
  });

  it("offers nothing to tick off when nothing matched", async () => {
    server([list()], handoff({
      cart_urls: [], matched: 0, unmatched: 2,
      items: handoff().items.map((i) => ({ ...i, status: "no_match", asin: null })),
    }));
    renderScreen(<ListsScreen />);

    const dialog = await openDialog();
    await within(dialog).findByText(/staying on the list/i);
    expect(within(dialog).queryByRole("button", { name: /bought/i })).toBeNull();
  });

  it("is not offered on a to-do list", async () => {
    server([list({ kind: "to_do" })]);
    renderScreen(<ListsScreen />);

    await screen.findByRole("heading", { name: "Groceries" });
    expect(screen.queryByRole("button", { name: "Amazon" })).toBeNull();
  });

  it("is not offered when everything is already checked off", async () => {
    server([list({ items: [
      { id: 10, label: "milk", status: "completed", section: null, position: 1 },
    ] })]);
    renderScreen(<ListsScreen />);

    await screen.findByRole("heading", { name: "Groceries" });
    expect(screen.queryByRole("button", { name: "Amazon" })).toBeNull();
  });
});

describe("Amazon: why this product", () => {
  it("says when the model chose, and what it was thinking", async () => {
    /*
     * Amazon has no catalogue, so the match is a guess off a search page. A
     * guess you cannot see is one you cannot correct (#131).
     */
    const { list: aList } = { list };
    signedIn();
    mockApi({
      "/lists": [aList()],
      "POST /lists/1/amazon": {
        list_id: 1, cart_urls: ["https://www.amazon.com/gp/aws/cart/add.html"],
        search_enabled: true, matched: 1, unmatched: 0,
        items: [{ item_id: 10, label: "pack of 10 colored markers",
                  status: "matched", asin: "B0BBBBBBBB",
                  title: "Colored Markers, 10 count", price: "$8.49",
                  add_url: null, detail: null, chosen_by: "model",
                  confidence: 0.9, why: "they asked for 10" }],
      },
    });
    renderScreen(<ListsScreen />);

    await userEvent.click(
      await screen.findByRole("button", { name: /amazon/i }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/picked for you — they asked for 10/))
      .toBeInTheDocument();
  });
});
