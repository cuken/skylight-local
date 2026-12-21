/*
 * Copying a list as text (#241).
 *
 * The formatting is the feature — a copy that does not match the screen it was
 * copied from is worse than no copy at all — so it is pinned here rather than
 * left to a rendering test.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

import { asText, copy } from "./copyList";

function item(over: Record<string, unknown> = {}) {
  return { id: 1, label: "Milk", status: "pending", section: null,
           position: 1, ...over } as never;
}

function list(items: unknown[], over: Record<string, unknown> = {}) {
  return { id: 3, label: "Kindergarten Supplies", kind: "shopping",
           color: "#7BC67B", position: 0, default_grocery_list: false,
           hide_on_device: false, sections: [], items, ...over } as never;
}

describe("asText", () => {
  it("leads with the list name, so a pasted list says what it is", () => {
    expect(asText(list([item()])).split("\n")[0])
      .toBe("Kindergarten Supplies");
  });

  it("keeps the order the screen shows", () => {
    const text = asText(list([
      item({ id: 1, label: "Backpack", position: 1 }),
      item({ id: 2, label: "Tissues", position: 2 }),
      item({ id: 3, label: "Pencils", position: 3 }),
    ]));
    expect(text.split("\n").slice(1))
      .toEqual(["[ ] Backpack", "[ ] Tissues", "[ ] Pencils"]);
  });

  it("marks checked items rather than dropping them", () => {
    /*
     * Someone copying a shopping list mid-trip wants to see what is already in
     * the basket. Dropping them silently loses what the screen was showing.
     */
    const text = asText(list([
      item({ id: 1, label: "Milk", status: "completed" }),
      item({ id: 2, label: "Eggs" }),
    ]));
    expect(text.split("\n").slice(1)).toEqual(["[x] Milk", "[ ] Eggs"]);
  });

  it("groups by section, unsectioned first then alphabetical", () => {
    const text = asText(list([
      item({ id: 1, label: "Produce thing", section: "Produce" }),
      item({ id: 2, label: "Loose", section: null }),
      item({ id: 3, label: "Bakery thing", section: "Bakery" }),
    ]));
    expect(text.split("\n")).toEqual([
      "Kindergarten Supplies",
      "[ ] Loose",
      "",
      "Bakery",
      "[ ] Bakery thing",
      "",
      "Produce",
      "[ ] Produce thing",
    ]);
  });

  it("adds no heading when a list has no sections", () => {
    /* Most lists have none, and a blank line above every item is noise. */
    const text = asText(list([item({ label: "Milk" })]));
    expect(text).toBe("Kindergarten Supplies\n[ ] Milk");
  });

  it("handles an empty list without inventing anything", () => {
    expect(asText(list([]))).toBe("Kindergarten Supplies");
  });
});

describe("copy", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("writes to the clipboard and says it worked", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    expect(await copy("hello")).toBe(true);
    expect(writeText).toHaveBeenCalledWith("hello");
  });

  it("reports failure when there is no clipboard at all", async () => {
    /*
     * `navigator.clipboard` is **absent** outside a secure context rather than
     * throwing — a dev server, or the panel reached by IP. Returning false is
     * what lets the caller say so instead of appearing to have worked.
     */
    vi.stubGlobal("navigator", {});
    expect(await copy("hello")).toBe(false);
  });

  it("reports failure when the write is refused", async () => {
    vi.stubGlobal("navigator", {
      clipboard: { writeText: vi.fn().mockRejectedValue(new Error("denied")) },
    });
    expect(await copy("hello")).toBe(false);
  });
});
