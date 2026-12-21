/*
 * OIDC Authorization Code + PKCE against Keycloak.
 *
 * Hand-rolled rather than pulled from a library: the flow is ~100 lines with
 * `crypto.subtle`, and the alternatives all bring a token store, silent-renew
 * iframes and a session-management layer this app does not want.
 *
 * Two deliberate choices:
 *
 *  - **Both tokens live in memory only.** Not localStorage, not a cookie, so
 *    they die with the tab. An XSS that can read storage steals a credential
 *    at rest; one that has to exfiltrate live from a closure is a meaningfully
 *    smaller prize.
 *  - **The refresh token is held, but only there.** An earlier version kept no
 *    refresh token at all, on the reasoning that a long-lived credential does
 *    not belong in a browser — which conflated the credential with *where it
 *    is stored*. Without one, Keycloak's default five-minute access token
 *    means a full redirect every five minutes, and iframe silent-renew is
 *    unreliable now that third-party cookies are restricted across subdomains.
 *    In memory, it renews cleanly and still dies with the tab.
 *
 * `sessionStorage` holds only the PKCE verifier and state, both single-use and
 * both useless after the redirect completes.
 */

const VERIFIER_KEY = "skylight.pkce.verifier";
const STATE_KEY = "skylight.pkce.state";
const RETURN_KEY = "skylight.pkce.return";

export interface OidcConfig {
  issuer: string;
  clientId: string;
}

interface Session {
  accessToken: string;
  refreshToken: string | null;
  expiresAt: number;      // epoch ms
  subject: string;
}

let session: Session | null = null;
let config: OidcConfig | null = null;
//: One renewal at a time. Several queries firing at once on a stale token
//: would otherwise each start their own refresh, and Keycloak rotates refresh
//: tokens — the losers would present one that had already been spent.
let renewal: Promise<string | null> | null = null;
let discovery: { authorization_endpoint: string; end_session_endpoint?: string;
                 token_endpoint: string } | null = null;

function randomString(bytes = 32): string {
  const buffer = new Uint8Array(bytes);
  crypto.getRandomValues(buffer);
  return base64url(buffer);
}

function base64url(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

async function challengeFor(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest(
    "SHA-256", new TextEncoder().encode(verifier));
  return base64url(new Uint8Array(digest));
}

async function discover(config: OidcConfig) {
  if (discovery) return discovery;
  const response = await fetch(
    `${config.issuer.replace(/\/$/, "")}/.well-known/openid-configuration`);
  if (!response.ok) throw new Error("Could not reach the identity provider.");
  discovery = await response.json();
  return discovery!;
}

function redirectUri(): string {
  // Must match the client's registered redirect exactly, so it is derived from
  // where the app is actually served rather than configured twice.
  return `${window.location.origin}${import.meta.env.BASE_URL}`;
}

/** Send the browser to Keycloak. Never returns. */
/**
 * Marks that a silent attempt is in flight, so a failed one cannot loop.
 *
 * Per tab, and cleared the moment a session is established — so closing and
 * reopening the app tries silently again, which is the common case.
 */
const SILENT_KEY = "skylight.oidc.silent";

/** Errors that mean "nobody is signed in upstream", not "something broke". */
const NO_SESSION = new Set([
  "login_required", "interaction_required", "consent_required",
  "account_selection_required",
]);

/**
 * Re-establish a session without showing anything, if Keycloak still has one.
 *
 * The access token lives in memory and dies with the page, so every reload
 * would otherwise land on the sign-in screen — with a button that bounces
 * straight through, because the identity provider's own session is still alive.
 * That is a click that communicates nothing and exists only because we had
 * nowhere to keep a token.
 *
 * `prompt=none` asks Keycloak to answer from its session or refuse outright. It
 * stores nothing in the browser, which is the point: the alternative is keeping
 * a refresh token where an XSS could read it.
 *
 * Returns false when there is nothing to try — already attempted this tab, so
 * the caller should show the sign-in screen rather than redirect again.
 */
export async function loginSilently(options: OidcConfig): Promise<boolean> {
  if (sessionStorage.getItem(SILENT_KEY)) return false;
  sessionStorage.setItem(SILENT_KEY, "1");
  await login(options, { silent: true });
  return true;                              // navigation is in flight
}

export async function login(options: OidcConfig,
                            opts: { silent?: boolean } = {}): Promise<never> {
  config = options;
  const { authorization_endpoint } = await discover(options);

  const verifier = randomString();
  const state = randomString(16);
  sessionStorage.setItem(VERIFIER_KEY, verifier);
  sessionStorage.setItem(STATE_KEY, state);
  // Come back to whatever page they were on, not always the hub.
  sessionStorage.setItem(RETURN_KEY,
    window.location.pathname + window.location.search);

  const params = new URLSearchParams({
    response_type: "code",
    client_id: options.clientId,
    redirect_uri: redirectUri(),
    scope: "openid profile",
    state,
    code_challenge: await challengeFor(verifier),
    code_challenge_method: "S256",
  });
  // Answer from the existing session or refuse; never render a login form.
  if (opts.silent) params.set("prompt", "none");
  window.location.assign(`${authorization_endpoint}?${params}`);
  return new Promise<never>(() => {});      // navigation is in flight
}

/**
 * Complete the redirect if there is one.
 *
 * Returns true when a session was established, false when this was an ordinary
 * page load with no code to exchange.
 */
export async function completeLogin(options: OidcConfig): Promise<boolean> {
  config = options;
  const params = new URLSearchParams(window.location.search);
  const code = params.get("code");
  const error = params.get("error");

  if (error) {
    cleanUrl();
    // `prompt=none` refusing is the expected answer when nobody is signed in
    // upstream. Throwing here would turn "please sign in" into a red banner.
    if (NO_SESSION.has(error)) return false;
    throw new Error(params.get("error_description") || error);
  }
  if (!code) return false;

  const expected = sessionStorage.getItem(STATE_KEY);
  const verifier = sessionStorage.getItem(VERIFIER_KEY);
  sessionStorage.removeItem(STATE_KEY);
  sessionStorage.removeItem(VERIFIER_KEY);

  // A mismatched state means this redirect was not one we started.
  if (!expected || params.get("state") !== expected || !verifier) {
    cleanUrl();
    throw new Error("Sign-in could not be verified. Please try again.");
  }

  const { token_endpoint } = await discover(options);
  const response = await fetch(token_endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "authorization_code",
      code,
      redirect_uri: redirectUri(),
      client_id: options.clientId,
      code_verifier: verifier,
    }),
  });
  if (!response.ok) {
    cleanUrl();
    throw new Error("Sign-in failed at the identity provider.");
  }

  adopt(await response.json());
  // Signed in: let the next reload try silently again.
  sessionStorage.removeItem(SILENT_KEY);

  const back = sessionStorage.getItem(RETURN_KEY);
  sessionStorage.removeItem(RETURN_KEY);
  cleanUrl(back || undefined);
  return true;
}

/** Strip `code`/`state` so a reload does not re-submit a used code. */
function cleanUrl(to?: string) {
  window.history.replaceState({}, "", to || window.location.pathname);
}

function claimOf(token: string, name: string): string | null {
  try {
    const [, payload] = token.split(".");
    return JSON.parse(atob(payload.replace(/-/g, "+").replace(/_/g, "/")))[name]
      ?? null;
  } catch {
    return null;
  }
}

/** Record a token response as the live session. */
function adopt(token: any) {
  session = {
    accessToken: token.access_token,
    refreshToken: token.refresh_token ?? session?.refreshToken ?? null,
    // Renew a little early rather than discovering expiry mid-request.
    expiresAt: Date.now() + Math.max(0, (token.expires_in ?? 300) - 30) * 1000,
    subject: claimOf(token.access_token, "preferred_username") ?? "",
  };
}

export function currentSession(): Session | null {
  return session;
}

/**
 * A usable access token, renewing first if the current one is spent.
 *
 * Returns null when there is no way to get one — the caller then treats the
 * request as unauthenticated and the app returns to sign-in.
 */
export async function accessToken(): Promise<string | null> {
  if (session && session.expiresAt > Date.now()) return session.accessToken;
  if (!session?.refreshToken || !config) {
    session = null;
    return null;
  }
  if (renewal) return renewal;              // single-flight

  renewal = (async () => {
    try {
      const { token_endpoint } = await discover(config!);
      const response = await fetch(token_endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "refresh_token",
          refresh_token: session!.refreshToken!,
          client_id: config!.clientId,
        }),
      });
      if (!response.ok) {
        // The refresh token is spent or revoked. Drop the session rather than
        // retrying: only a fresh login can fix it.
        session = null;
        return null;
      }
      adopt(await response.json());
      return session!.accessToken;
    } catch {
      return session?.accessToken ?? null;   // transient: keep what we have
    } finally {
      renewal = null;
    }
  })();
  return renewal;
}

/**
 * Sign out of the app **and** of Keycloak.
 *
 * The local session is dropped first, so the tab is unauthenticated even if the
 * redirect never happens. Then RP-initiated logout ends the Keycloak session
 * itself — without that step, "sign out" only clears our own memory and the
 * next sign-in silently reuses the still-live Keycloak cookie, which looks like
 * the button did nothing.
 */
export function signOut(): void {
  const options = config;
  session = null;
  renewal = null;

  if (!options) {
    // Static provider: nothing federated to end.
    window.location.reload();
    return;
  }

  discover(options).then(({ end_session_endpoint }) => {
    if (!end_session_endpoint) {
      window.location.reload();
      return;
    }
    const params = new URLSearchParams({
      client_id: options.clientId,
      post_logout_redirect_uri: redirectUri(),
    });
    window.location.assign(`${end_session_endpoint}?${params}`);
  }).catch(() => window.location.reload());
}

/** Who is signed in, for the account menu. */
export function signedInAs(): string | null {
  return session?.subject ?? null;
}
