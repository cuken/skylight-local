/*
 * The shell's authentication branches.
 *
 * These are the paths that stranded a real user: signing in as somebody the
 * realm knew but who held no skylight role showed a clear 403 and then trapped
 * them — no sign-out on that screen, and reloading re-authenticated against the
 * still-live Keycloak session straight back into the same error. The only way
 * out was clearing cookies by hand.
 *
 * 401 and 403 are deliberately *different*: one means try again, the other
 * means try as somebody else, and treating the second like the first is what
 * builds the loop.
 */
import { describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { App } from "./App";
import { setToken } from "./api";
import { ApiFailure, AUTH_STATIC, mockApi } from "./test/server";
import { renderScreen } from "./test/render";

/*
 * Under OIDC the app's session lives in memory in `auth.ts`, so a test cannot
 * reach the post-sign-in branches by planting a token. The module is mocked to
 * stand in for a completed redirect.
 *
 * `signOut` stays a spy on purpose: App's job is to *call* it, and what logout
 * actually does to the Keycloak session is `auth.ts`'s own test.
 */
const signedInSession = { accessToken: "t", refreshToken: null,
                          expiresAt: Date.now() + 60_000, subject: "casey" };

vi.mock("./auth", () => ({
  accessToken: vi.fn(async () => "t"),
  completeLogin: vi.fn(async () => true),
  currentSession: vi.fn(() => signedInSession),
  signedInAs: vi.fn(() => "casey"),
  login: vi.fn(),
  // Returns true when it is navigating away to re-authenticate.
  loginSilently: vi.fn(async () => false),
  signOut: vi.fn(),
}));

const auth = await import("./auth");

const OIDC = { mode: "oidc", issuer: "https://kc.test/realms/home",
               client_id: "skylight-web", parent_role: "skylight-parent",
               member_role: "skylight-member" };

describe("App auth", () => {
  it("shows the token form under the static provider", async () => {
    vi.mocked(auth.currentSession).mockReturnValueOnce(null);
    mockApi({ "/auth/config": AUTH_STATIC });
    renderScreen(<App />);
    expect(await screen.findByLabelText(/access token/i)).toBeInTheDocument();
  });

  it("re-establishes the session silently before showing anything", async () => {
    /*
     * The access token dies with the page, so an ordinary reload has nothing
     * while Keycloak's own session is very much alive. Asking it quietly beats
     * a sign-in screen whose only button bounces straight through.
     */
    vi.mocked(auth.completeLogin).mockResolvedValueOnce(false);
    vi.mocked(auth.currentSession).mockReturnValue(null);
    vi.mocked(auth.loginSilently).mockResolvedValueOnce(true);  // navigating
    const api = mockApi({ "/auth/config": OIDC });
    renderScreen(<App />);

    await waitFor(() => expect(auth.loginSilently).toHaveBeenCalled());
    expect(auth.loginSilently).toHaveBeenCalledWith(
      { issuer: OIDC.issuer, clientId: OIDC.client_id });

    /*
     * Not asserting that nothing renders: `App` returns early, but jsdom has
     * no navigation to replace the page, so the fallback screen still paints.
     * In a browser nobody sees it. What is actually observable either way is
     * that the session is never treated as live — no request goes out with a
     * credential we do not have.
     */
    expect(api.calls.some((c) => c.path === "/household")).toBe(false);
  });

  it("falls back to a sign-in button when the silent attempt fails", async () => {
    vi.mocked(auth.completeLogin).mockResolvedValueOnce(false);
    vi.mocked(auth.currentSession).mockReturnValue(null);
    vi.mocked(auth.loginSilently).mockResolvedValueOnce(false);
    mockApi({ "/auth/config": OIDC });
    renderScreen(<App />);
    expect(await screen.findByRole("button", { name: /sign in/i }))
      .toBeInTheDocument();
    expect(screen.queryByLabelText(/access token/i)).not.toBeInTheDocument();
  });

  it("returns to sign-in when the credential is rejected", async () => {
    vi.mocked(auth.currentSession).mockReturnValue(null);
    setToken("stale");
    mockApi({
      "/auth/config": AUTH_STATIC,
      "/household": new ApiFailure(401, "unauthenticated", "Invalid credentials."),
    });
    renderScreen(<App />);
    // Back to the form, and the dead token is dropped rather than retried.
    expect(await screen.findByLabelText(/access token/i)).toBeInTheDocument();
    expect(localStorage.getItem("skylight.token")).toBeNull();
  });

  it("does not loop back to sign-in on a 403", async () => {
    mockApi({
      "/auth/config": OIDC,
      "/household": new ApiFailure(
        403, "no_role",
        "Signed in as casey@example.com, but without the skylight-parent or "
        + "skylight-member role."),
    });
    renderScreen(<App />);

    expect(await screen.findByRole("heading", { name: /not authorised/i }))
      .toBeInTheDocument();
    // Crucially NOT the sign-in form: sending them there would bounce off the
    // live identity-provider session and land right back here.
    expect(screen.queryByRole("button", { name: /^sign in$/i }))
      .not.toBeInTheDocument();
  });

  it("names the roles that are missing", async () => {
    mockApi({
      "/auth/config": OIDC,
      "/household": new ApiFailure(403, "no_role", "Signed in as casey, but "
                                   + "without the required role."),
    });
    renderScreen(<App />);
    await screen.findByRole("heading", { name: /not authorised/i });
    // Actionable: whoever reads this has to know what to ask for.
    expect(screen.getByText("skylight-parent")).toBeInTheDocument();
    expect(screen.getByText("skylight-member")).toBeInTheDocument();
  });

  it("offers a way out of the 403", async () => {
    mockApi({
      "/auth/config": OIDC,
      "/household": new ApiFailure(403, "no_role", "No role."),
    });
    renderScreen(<App />);

    const out = await screen.findByRole("button", { name: /sign out/i });
    await userEvent.click(out);
    // Ending the upstream session is the only thing that breaks the loop; a
    // local clear would leave the next attempt reusing the same identity.
    await waitFor(() => expect(auth.signOut).toHaveBeenCalled());
  });

  it("says so when the API cannot be reached at all", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
    renderScreen(<App />);
    // Not a blank page, and not a login form implying bad credentials.
    expect(await screen.findByText(/offline/i)).toBeInTheDocument();
  });
});
