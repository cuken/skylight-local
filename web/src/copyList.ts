/*
 * A list as plain text, and getting it onto the clipboard (#241).
 *
 * Kept out of the screen so the formatting is testable without rendering
 * anything, and because "what a copied list looks like" is a decision worth
 * being able to read in one place.
 */
import type { ListItem, TodoList } from "./api";

/**
 * The order the screen shows: unsectioned first, then sections alphabetically.
 *
 * Deliberately the same rule as `Lists.tsx`'s `bySection`, because a copy that
 * does not match the screen it was copied from is worse than no copy at all.
 * Not shared with it: that one groups React nodes for rendering and this one
 * produces text, and hoisting a two-line sort to serve both would couple a
 * rendering detail to a text format. If a third caller appears, hoist it then.
 */
function grouped(items: ListItem[]): [string | null, ListItem[]][] {
  const groups = new Map<string | null, ListItem[]>();
  for (const item of items) {
    const key = item.section ?? null;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)!.push(item);
  }
  return [...groups.entries()].sort(([a], [b]) => {
    if (a === null) return -1;
    if (b === null) return 1;
    return a.localeCompare(b);
  });
}

/**
 * The list as text, ready to paste into a message.
 *
 * Checked items are marked rather than dropped: someone copying a shopping
 * list mid-trip wants to see what is already in the basket, and silently
 * losing them would lose information the screen was showing.
 */
export function asText(list: TodoList): string {
  const lines: string[] = [list.label];
  for (const [section, items] of grouped(list.items ?? [])) {
    // Only when there is one. Most lists have no sections at all, and a blank
    // heading line above every item is noise in a pasted message.
    if (section) lines.push("", section);
    for (const item of items) {
      lines.push(`${item.status === "completed" ? "[x]" : "[ ]"} ${item.label}`);
    }
  }
  return lines.join("\n");
}

/**
 * Put `text` on the clipboard, or report that it did not happen.
 *
 * `navigator.clipboard` exists only in a **secure context**, so it is simply
 * absent over plain HTTP — a dev server, or the panel reached by IP. Returning
 * false rather than throwing is what lets the caller tell the truth about it:
 * a menu item that closes silently is indistinguishable from one that worked.
 */
export async function copy(text: string): Promise<boolean> {
  try {
    // Belt and braces: the `catch` below would handle a missing `clipboard`
    // anyway, since reading `writeText` off `undefined` throws. This is here to
    // say out loud that absent-is-expected, so nobody later reads the catch as
    // covering only permission errors and "tidies" this away.
    if (!navigator.clipboard?.writeText) return false;
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // Denied by permissions policy, or the document was not focused. Both mean
    // "it did not happen", which is all the caller needs to know.
    return false;
  }
}
