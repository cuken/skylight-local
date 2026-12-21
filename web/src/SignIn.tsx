/*
 * Sign-in, for whichever provider the server is running.
 *
 * The mode comes from `GET /api/v1/auth/config` rather than a build-time
 * constant, so one bundle works against Keycloak in production and the static
 * provider in development.
 */
import { useState } from "react";

import { ApiError, api, setToken, type AuthConfig, type Household } from "./api";
import { login } from "./auth";

export function SignIn({ config, onDone }: {
  config: AuthConfig;
  onDone: () => void;
}) {
  return (
    <div className="app" style={{ maxWidth: 420, paddingTop: "16vh" }}>
      <h1 style={{ marginBottom: 6 }}>Skylight</h1>
      {config.mode === "oidc"
        ? <OidcSignIn config={config} />
        : <StaticSignIn onDone={onDone} />}
    </div>
  );
}

function OidcSignIn({ config }: { config: AuthConfig }) {
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function start() {
    setBusy(true);
    setError(null);
    try {
      await login({ issuer: config.issuer!, clientId: config.client_id! });
    } catch (caught) {
      // Almost always Keycloak being unreachable. Say that, rather than
      // letting it read as a rejected password.
      setError(caught instanceof Error ? caught.message : "Could not sign in.");
      setBusy(false);
    }
  }

  return (
    <>
      <p className="muted" style={{ marginTop: 0 }}>
        Sign in with your household account.
      </p>
      {error ? <div className="banner">{error}</div> : null}
      <button className="btn primary" style={{ width: "100%", padding: 14 }}
              disabled={busy} onClick={start}>
        {busy ? "Redirecting…" : "Sign in"}
      </button>
    </>
  );
}

/** The interim shared-secret form. Retained as the break-glass path. */
function StaticSignIn({ onDone }: { onDone: () => void }) {
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    setToken(value.trim());
    try {
      await api.get<Household>("/household");
      onDone();
    } catch (caught) {
      localStorage.removeItem("skylight.token");
      setError(caught instanceof ApiError ? caught.message : "Could not sign in.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit}>
      <p className="muted" style={{ marginTop: 0 }}>
        Enter the household access token (<code>SKYLIGHT_WEB_TOKEN</code>).
      </p>
      <div className="field">
        <label htmlFor="token">Access token</label>
        <input id="token" type="password" value={value} autoFocus
               onChange={(e) => setValue(e.target.value)} />
      </div>
      {error ? <div className="banner">{error}</div> : null}
      <div className="actions">
        <button className="btn primary" disabled={busy || !value.trim()}>
          {busy ? "Checking…" : "Sign in"}
        </button>
      </div>
    </form>
  );
}
