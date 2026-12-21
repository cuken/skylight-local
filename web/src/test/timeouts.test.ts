/*
 * The timeout budget is load-bearing, so it is pinned (#156).
 *
 * 265 `findBy*`/`waitFor` call sites share it. Left at testing-library's 1s
 * default the suite fails a different test each run under parallel load, and
 * every one of those reads as an unrelated one-off flake rather than as the
 * single configuration problem it is.
 */
import { describe, expect, it } from "vitest";
import { getConfig } from "@testing-library/react";

describe("async timeout budget (#156)", () => {
  it("gives a slow screen more than testing-library's 1s default", () => {
    expect(getConfig().asyncUtilTimeout).toBeGreaterThanOrEqual(4000);
  });

  it("stays below the test timeout, so a real miss names the query", () => {
    /*
     * If the poll outlived the test, a genuine failure would surface as an
     * opaque "test timed out" instead of the testing-library error saying
     * which role and name it could not find — which is the message that makes
     * these debuggable at all.
     */
    expect(getConfig().asyncUtilTimeout).toBeLessThan(15000);
  });
});
