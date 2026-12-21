/*
 * A tiny stand-in for the API.
 *
 * Deliberately not MSW: this needs to answer a dozen routes and assert what was
 * sent, and a hand-rolled stub does that in forty lines with no service worker,
 * no extra dependency and no startup cost. Reach for MSW when tests start
 * needing streaming, redirects or realistic network failure — none of which
 * these do.
 *
 * Responses are shaped like the real server, including its error envelope, so a
 * test that passes here is testing the contract rather than a convenient
 * fiction.
 */
import { vi } from "vitest";

type Handler = (request: {
  method: string;
  path: string;
  body: unknown;
  url: URL;
}) => unknown;

export interface Call {
  method: string;
  path: string;
  body: unknown;
  headers: Headers;
  /** The raw query string, e.g. `?apply_to=single`. Scope and filter live
      there rather than in the body, so assertions need to see it. */
  query: string;
}

/** Reply with the server's error envelope, not a bare status. */
export class ApiFailure {
  constructor(
    public status: number,
    public code: string,
    public message: string,
    public field?: string,
  ) {}
}

export function mockApi(routes: Record<string, Handler | unknown>) {
  const calls: Call[] = [];

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = typeof input === "string" ? input : input.toString();
    const url = new URL(raw, "http://localhost");
    const method = (init?.method ?? "GET").toUpperCase();
    const path = url.pathname.replace(/^\/api\/v1/, "");

    let body: unknown = undefined;
    if (typeof init?.body === "string") {
      try { body = JSON.parse(init.body); } catch { body = init.body; }
    } else if (init?.body instanceof FormData) {
      body = init.body;
    }

    calls.push({ method, path, body, query: url.search,
                 headers: new Headers(init?.headers) });

    // Most specific first: "POST /profiles" beats "/profiles".
    const key = [`${method} ${path}`, path].find((k) => k in routes);
    if (key === undefined) {
      return new Response(
        JSON.stringify({ error: { code: "not_found",
                                  message: `No such endpoint: ${path}` } }),
        { status: 404, headers: { "Content-Type": "application/json" } });
    }

    const route = routes[key];
    const value = typeof route === "function"
      ? (route as Handler)({ method, path, body, url })
      : route;
    const resolved = value instanceof Promise ? await value : value;

    if (resolved instanceof ApiFailure) {
      return new Response(
        JSON.stringify({ error: { code: resolved.code,
                                  message: resolved.message,
                                  ...(resolved.field
                                      ? { field: resolved.field } : {}) } }),
        { status: resolved.status,
          headers: { "Content-Type": "application/json" } });
    }
    return new Response(JSON.stringify(resolved ?? null),
                        { status: 200,
                          headers: { "Content-Type": "application/json" } });
  });

  vi.stubGlobal("fetch", fetchMock);
  return {
    calls,
    /** The most recent call to a path, for asserting what was sent. */
    lastCall(method: string, path: string) {
      return [...calls].reverse()
        .find((c) => c.method === method.toUpperCase() && c.path === path);
    },
  };
}

/** Defaults every screen needs: an authenticated static session. */
export function signedIn() {
  localStorage.setItem("skylight.token", "test-token");
}

export const AUTH_STATIC = { mode: "static", hint: "Enter the token." };

export function profile(over: Partial<Record<string, unknown>> = {}) {
  return {
    id: 1, label: "Casey", color: "#C05B4D", position: 0,
    avatar_url: null, selected_for_chore_chart: true,
    linked_to_profile: true, web_username: null, ...over,
  };
}
