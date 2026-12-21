/*
 * The OIDC redirect flow.
 *
 * Worth testing carefully because it is hand-rolled, because its failures are
 * silent (a wrong `state` check is invisible until someone exploits it), and
 * because the calendar-connect screen is about to add a second redirect flow
 * on top of it.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  accessToken, completeLogin, currentSession, login, signOut,
} from "./auth";

const CONFIG = { issuer: "https://kc.test/realms/home",
                 clientId: "skylight-web" };

const DISCOVERY = {
  authorization_endpoint: "https://kc.test/realms/home/auth",
  token_endpoint: "https://kc.test/realms/home/token",
  end_session_endpoint: "https://kc.test/realms/home/logout",
};

/** A JWT whose payload is readable but whose signature is irrelevant here. */
function fakeJwt(claims: Record<string, unknown>) {
  const encode = (value: unknown) =>
    btoa(JSON.stringify(value)).replace(/=+$/, "");
  return `${encode({ alg: "RS256" })}.${encode(claims)}.sig`;
}

function stubEndpoints(token: Record<string, unknown> = {}, ok = true) {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = input.toString();
    if (url.includes("openid-configuration")) {
      return new Response(JSON.stringify(DISCOVERY), { status: 200 });
    }
    if (url.includes("/token")) {
      if (!ok) return new Response("nope", { status: 400 });
      return new Response(JSON.stringify({
        access_token: fakeJwt({ preferred_username: "jordan" }),
        refresh_token: "refresh-1", expires_in: 300, ...token,
      }), { status: 200 });
    }
    return new Response("{}", { status: 200 });
  });
}

function locationStub() {
  const assign = vi.fn();
  const replaceState = vi.fn();
  Object.defineProperty(window, "location", {
    value: { href: "http://localhost/app/", origin: "http://localhost",
             pathname: "/app/", search: "", assign, reload: vi.fn() },
    writable: true, configurable: true,
  });
  Object.defineProperty(window, "history", {
    value: { replaceState }, writable: true, configurable: true,
  });
  return { assign, replaceState };
}

describe("login", () => {
  beforeEach(() => sessionStorage.clear());

  it("sends a PKCE challenge, never the verifier", async () => {
    const { assign } = locationStub();
    vi.stubGlobal("fetch", stubEndpoints());

    void login(CONFIG);
    await vi.waitFor(() => expect(assign).toHaveBeenCalled());

    const url = new URL(assign.mock.calls[0][0]);
    expect(url.searchParams.get("code_challenge_method")).toBe("S256");
    const challenge = url.searchParams.get("code_challenge")!;
    const verifier = sessionStorage.getItem("skylight.pkce.verifier")!;

    expect(challenge).toBeTruthy();
    expect(verifier).toBeTruthy();
    // The whole point of S256: the verifier must not be derivable from, or
    // equal to, what goes over the wire.
    expect(challenge).not.toBe(verifier);
    expect(url.searchParams.get("response_type")).toBe("code");
    expect(url.searchParams.get("client_id")).toBe(CONFIG.clientId);
  });

  it("remembers where to return to", async () => {
    const { assign } = locationStub();
    window.location.pathname = "/app/rewards";
    vi.stubGlobal("fetch", stubEndpoints());

    void login(CONFIG);
    await vi.waitFor(() => expect(assign).toHaveBeenCalled());
    expect(sessionStorage.getItem("skylight.pkce.return")).toContain("/rewards");
  });
});

describe("completeLogin", () => {
  beforeEach(() => sessionStorage.clear());

  it("does nothing on an ordinary page load", async () => {
    locationStub();
    vi.stubGlobal("fetch", stubEndpoints());
    expect(await completeLogin(CONFIG)).toBe(false);
  });

  it("rejects a redirect it did not start", async () => {
    /*
     * The CSRF check. Without it, an attacker can hand someone a crafted
     * redirect and have the app exchange a code of the attacker's choosing.
     */
    const { replaceState } = locationStub();
    window.location.search = "?code=abc&state=not-ours";
    sessionStorage.setItem("skylight.pkce.state", "the-real-one");
    sessionStorage.setItem("skylight.pkce.verifier", "v");
    vi.stubGlobal("fetch", stubEndpoints());

    await expect(completeLogin(CONFIG)).rejects.toThrow(/could not be verified/i);
    expect(currentSession()).toBeNull();
    expect(replaceState).toHaveBeenCalled();   // and the URL is cleaned
  });

  it("rejects a redirect with no verifier to prove it started here", async () => {
    locationStub();
    window.location.search = "?code=abc&state=s";
    sessionStorage.setItem("skylight.pkce.state", "s");
    vi.stubGlobal("fetch", stubEndpoints());
    await expect(completeLogin(CONFIG)).rejects.toThrow(/could not be verified/i);
  });

  it("surfaces an error handed back by the provider", async () => {
    locationStub();
    window.location.search = "?error=access_denied&error_description=Nope";
    vi.stubGlobal("fetch", stubEndpoints());
    await expect(completeLogin(CONFIG)).rejects.toThrow(/nope/i);
  });

  it("exchanges the code and keeps the tokens out of storage", async () => {
    locationStub();
    window.location.search = "?code=abc&state=s";
    sessionStorage.setItem("skylight.pkce.state", "s");
    sessionStorage.setItem("skylight.pkce.verifier", "v");
    vi.stubGlobal("fetch", stubEndpoints());

    expect(await completeLogin(CONFIG)).toBe(true);
    expect(currentSession()?.subject).toBe("jordan");

    // The property that matters: nothing durable is written anywhere. An XSS
    // that can read storage should find no credential sitting there.
    const durable = JSON.stringify({
      local: { ...localStorage }, session: { ...sessionStorage } });
    expect(durable).not.toContain("refresh-1");
    expect(durable).not.toContain("access_token");
    // …and the single-use PKCE values are consumed.
    expect(sessionStorage.getItem("skylight.pkce.verifier")).toBeNull();
    expect(sessionStorage.getItem("skylight.pkce.state")).toBeNull();
  });

  it("strips the code from the URL so a reload cannot replay it", async () => {
    const { replaceState } = locationStub();
    window.location.search = "?code=abc&state=s";
    sessionStorage.setItem("skylight.pkce.state", "s");
    sessionStorage.setItem("skylight.pkce.verifier", "v");
    vi.stubGlobal("fetch", stubEndpoints());

    await completeLogin(CONFIG);
    expect(replaceState).toHaveBeenCalled();
    expect(String(replaceState.mock.calls[0][2])).not.toContain("code=");
  });
});

describe("accessToken", () => {
  beforeEach(() => sessionStorage.clear());

  async function signIn(expiresIn: number) {
    locationStub();
    window.location.search = "?code=abc&state=s";
    sessionStorage.setItem("skylight.pkce.state", "s");
    sessionStorage.setItem("skylight.pkce.verifier", "v");
    const fetchMock = stubEndpoints({ expires_in: expiresIn });
    vi.stubGlobal("fetch", fetchMock);
    await completeLogin(CONFIG);
    return fetchMock;
  }

  it("returns the live token without a round trip", async () => {
    const fetchMock = await signIn(300);
    const before = fetchMock.mock.calls.length;
    expect(await accessToken()).toBeTruthy();
    expect(fetchMock.mock.calls.length).toBe(before);
  });

  it("renews once for concurrent callers", async () => {
    /*
     * Single-flight. Keycloak rotates refresh tokens, so two simultaneous
     * renewals would leave the loser presenting one already spent — an
     * intermittent logout that is miserable to diagnose.
     */
    const fetchMock = await signIn(0);         // already expired
    const before = fetchMock.mock.calls.filter(
      (c) => String(c[0]).includes("/token")).length;

    await Promise.all([accessToken(), accessToken(), accessToken()]);

    const after = fetchMock.mock.calls.filter(
      (c) => String(c[0]).includes("/token")).length;
    expect(after - before).toBe(1);
  });

  it("drops the session when the refresh token is rejected", async () => {
    await signIn(0);
    // Only a fresh login can fix a spent refresh token, so retrying is wrong.
    vi.stubGlobal("fetch", stubEndpoints({}, false));
    expect(await accessToken()).toBeNull();
    expect(currentSession()).toBeNull();
  });
});

describe("signOut", () => {
  it("ends the provider session, not just ours", async () => {
    locationStub();
    window.location.search = "?code=abc&state=s";
    sessionStorage.setItem("skylight.pkce.state", "s");
    sessionStorage.setItem("skylight.pkce.verifier", "v");
    vi.stubGlobal("fetch", stubEndpoints());
    await completeLogin(CONFIG);

    signOut();
    // Local state goes immediately, so the tab is unauthenticated even if the
    // navigation never happens.
    expect(currentSession()).toBeNull();

    await vi.waitFor(() =>
      expect((window.location.assign as any).mock.calls.length).toBeGreaterThan(0));
    const target = (window.location.assign as any).mock.calls.at(-1)[0];
    // Without this the Keycloak cookie survives and the next sign-in silently
    // reuses the same identity — the button appears to do nothing.
    expect(target).toContain("/logout");
    expect(target).toContain("post_logout_redirect_uri");
  });
});
