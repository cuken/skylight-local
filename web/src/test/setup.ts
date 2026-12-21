import "@testing-library/jest-dom/vitest";
import { cleanup, configure } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";

/*
 * How long `findBy*` and `waitFor` may poll before giving up (#156).
 *
 * Testing-library's default is **1000ms**, and a screen that waits on three
 * queries before it can render a row does not reliably fit three round trips
 * and a React render inside a second when the suite is running in parallel.
 * A Meals test failed on its very first line that way, then passed twice on
 * re-run — a load race, not a logic bug.
 *
 * This is not one test's problem: every `findBy*` and `waitFor` in the suite
 * shares the budget, so it surfaces as a different test each time and reads
 * as unrelated one-off flakes. Raising the one that happened to fail would be
 * treating the symptom.
 *
 * **A longer ceiling costs nothing when tests pass.** The poll returns the
 * moment the element appears, so this is only reached by a genuine failure —
 * it buys slower failures, never slower successes. Deliberately well under
 * vitest's own 5s test timeout so a real miss still fails as a clear
 * testing-library error naming the query, rather than as an opaque timeout.
 */
configure({ asyncUtilTimeout: 4000 });

// jsdom has no crypto.subtle, which auth.ts needs for the PKCE challenge.
import { webcrypto } from "node:crypto";
if (!globalThis.crypto?.subtle) {
  Object.defineProperty(globalThis, "crypto", { value: webcrypto });
}

/*
 * Give the suite back its `localStorage` and `sessionStorage`.
 *
 * Node 26 ships globals by those names, and they are `undefined` unless the
 * process was started with `--localstorage-file`. Vitest's jsdom environment
 * copies a window property onto the global *only if the global does not
 * already have one* — so Node's undefined wins, and since that environment
 * also makes `window` the global, `window.localStorage` is undefined too.
 * Every web suite then dies in the `beforeEach` below with "Cannot read
 * properties of undefined", saying nothing about the code under test.
 *
 * The real jsdom window is still reachable: the environment leaves the JSDOM
 * instance on `globalThis.jsdom`. Take the storages from there. `api.ts` and
 * `auth.ts` use the bare globals, so it is the globals that have to be right
 * — pointing this file at `window` would fix the file and not the app.
 */
const jsdomWindow = (globalThis as { jsdom?: { window: Window } }).jsdom?.window;
for (const key of ["localStorage", "sessionStorage"] as const) {
  if (!globalThis[key] && jsdomWindow?.[key]) {
    Object.defineProperty(globalThis, key, {
      value: jsdomWindow[key], configurable: true, writable: true,
    });
  }
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});
