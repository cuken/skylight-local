import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    /*
     * Headroom above testing-library's `asyncUtilTimeout` (#156).
     *
     * The two interact: vitest's default is 5s and the poll budget is 4s, so a
     * test that does any work before a query that genuinely cannot resolve
     * would hit *this* limit first and fail as an opaque "test timed out"
     * instead of the testing-library error naming the query it was looking
     * for. The order has to be poll-then-test, with room between them, or the
     * clearer message is the one you never see.
     */
    testTimeout: 15000,
    // Screens render date-dependent UI, so a test run must not depend on the
    // machine's zone. America/New_York is the household's, and it is the zone
    // the UTC-vs-local day bug actually showed up in.
    env: { TZ: "America/New_York" },
    coverage: { provider: "v8", include: ["src/**/*.{ts,tsx}"] },
  },
});
