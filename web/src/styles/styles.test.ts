/*
 * The stylesheet parses as the author intended.
 *
 * Not a style question — a correctness one. On 2026-08-12 a merge dropped the
 * closing brace of `.countdown .what`, and esbuild closed it silently at EOF:
 * the build passed, the tests passed, and **25 rules** after it — the whole
 * Magic Import block, plus the shop buttons — were swallowed into that rule and
 * never applied. The review screen rendered as unstyled HTML for a day.
 *
 * Nothing else in the pipeline can catch this. A bundler treats it as valid
 * CSS, and a component test asserts on the DOM, which is unchanged.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

const SHEETS = ["app.css", "tokens.css"];

/** Comments can contain braces; they are not structure. */
function withoutComments(css: string): string {
  return css.replace(/\/\*[\s\S]*?\*\//g, "");
}

describe.each(SHEETS)("%s", (name) => {
  const css = withoutComments(
    readFileSync(join(__dirname, name), "utf8"));

  it("closes every block it opens", () => {
    const opened = (css.match(/\{/g) ?? []).length;
    const closed = (css.match(/\}/g) ?? []).length;
    expect({ opened, closed }).toEqual({ opened, closed: opened });
  });

  it("starts every top-level rule at the top level", () => {
    /*
     * The precise form of the bug: depth never went negative, so counting
     * alone would have passed once a later rule happened to close it. What was
     * actually wrong is that `.import-drop` — written flush to the margin, so
     * plainly meant as a top-level rule — began *inside* another block.
     */
    let depth = 0;
    const nested: string[] = [];
    for (const line of css.split("\n")) {
      const startsRule = line.length > 0 && !/^\s/.test(line) && line.includes("{");
      if (startsRule && depth !== 0 && !line.startsWith("@")) {
        nested.push(line.trim().slice(0, 60));
      }
      depth += (line.match(/\{/g) ?? []).length;
      depth -= (line.match(/\}/g) ?? []).length;
    }
    expect(nested).toEqual([]);
  });
});
