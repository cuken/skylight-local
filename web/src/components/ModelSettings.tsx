/*
 * Which model runs which feature (#14).
 *
 * One card per task rather than one global "pick a model", because the three
 * consumers want different things: Magic Import needs vision and does not care
 * about latency (it is a draft queue; nobody waits), shopping match wants small
 * and fast, recipe import is a fallback that mostly never runs.
 *
 * The dropdown only offers models that can do the job. `needs_vision` comes
 * from the server so the rule lives in one place — binding a text-only model to
 * Magic Import is then not a runtime error somebody discovers from an empty
 * draft queue three weeks later; it is a choice this never offered.
 *
 * Providers that are not built yet are listed and disabled with their reason
 * ("Not built yet — see #129"), which is a better answer than Claude silently
 * not existing. Same idea as the calendar provider picker.
 */
import { Link } from "react-router-dom";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError } from "../api";

type Model = {
  id: string; label: string; vision: boolean; tools: boolean;
  context: number | null; size: number | null;
};

type Provider = {
  provider: string; label: string; available: boolean;
  unavailable_reason: string | null; planned: boolean;
  requires_credential: boolean; linked: boolean;
  status?: string | null; account_id: number | null;
  last_error?: string | null; error: string | null; models: Model[];
};

type Task = {
  task: string; label: string; description: string; needs_vision: boolean;
  provider: string | null; model: string | null; enabled: boolean;
};

type Settings = {
  providers: Provider[]; tasks: Task[]; credentials_encrypted: boolean;
};

function size(bytes: number | null): string {
  if (!bytes) return "";
  return ` · ${(bytes / 1e9).toFixed(1)} GB`;
}

/*
 * One hosted provider's key (#127).
 *
 * The field is `type="password"` and starts empty on every render, including
 * after a successful link: the value is never read back from the server — the
 * API does not return it in any form, redacted or otherwise — so there is
 * nothing to populate it with and nothing on screen to photograph.
 *
 * The server validates the key by listing models before storing it, so the
 * error here is a real answer from the provider ("rejected that key") rather
 * than a guess, and it is worth showing verbatim.
 */
function ProviderKey({ provider, onChanged }: {
  provider: Provider; onChanged: () => void;
}) {
  const [key, setKey] = useState("");

  const link = useMutation({
    mutationFn: () => api.post("/llm_accounts",
                               { provider: provider.provider, api_key: key }),
    onSuccess: () => { setKey(""); onChanged(); },
  });
  const unlink = useMutation({
    mutationFn: () => api.del(`/llm_accounts/${provider.account_id}`),
    onSuccess: onChanged,
  });

  const failure = link.error ?? unlink.error;
  const needsLink = provider.status === "needs_link";

  return (
    <div className="field" style={{ marginTop: 14 }}>
      <label htmlFor={`llm-key-${provider.provider}`}>{provider.label}</label>

      {provider.linked ? (
        <div style={{ display: "flex", gap: 10, alignItems: "center" }}>
          <span className="faint" style={{ fontSize: 13 }}>
            {needsLink ? "Key rejected — link it again" : "Linked"}
          </span>
          <button type="button" className="secondary" disabled={unlink.isPending}
                  onClick={() => unlink.mutate()}>
            Unlink
          </button>
        </div>
      ) : (
        <div style={{ display: "flex", gap: 10 }}>
          <input
            id={`llm-key-${provider.provider}`}
            type="password"
            autoComplete="off"
            placeholder="API key"
            value={key}
            disabled={link.isPending}
            onChange={(e) => setKey(e.target.value)}
          />
          <button type="button" disabled={!key.trim() || link.isPending}
                  onClick={() => link.mutate()}>
            Link
          </button>
        </div>
      )}

      {/* The stored reason the provider last refused us, which outlives the
          request that discovered it — a key revoked upstream is only visible
          here. */}
      {needsLink && provider.last_error ? (
        <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
          {provider.last_error}
        </div>
      ) : null}
      {failure ? (
        <div className="banner">
          {failure instanceof ApiError ? failure.message : "Could not save."}
        </div>
      ) : null}
    </div>
  );
}

function TaskRow({ task, providers, onChanged }: {
  task: Task; providers: Provider[]; onChanged: () => void;
}) {
  const [choice, setChoice] = useState(
    task.provider && task.model ? `${task.provider}/${task.model}` : "");

  const save = useMutation({
    mutationFn: async (value: string) => {
      if (!value) return api.del(`/llm_settings/${task.task}`);
      const [provider, ...rest] = value.split("/");
      // Model ids contain a colon and can contain a slash, so only the first
      // separator is ours.
      return api.put(`/llm_settings/${task.task}`,
                     { provider, model: rest.join("/") });
    },
    onSuccess: onChanged,
  });

  return (
    <div className="field" style={{ marginTop: 16 }}>
      <label htmlFor={`llm-${task.task}`}>{task.label}</label>
      <select
        id={`llm-${task.task}`}
        value={choice}
        disabled={save.isPending}
        onChange={(e) => { setChoice(e.target.value); save.mutate(e.target.value); }}
      >
        <option value="">Off — this feature will not use a model</option>
        {providers.map((p) => {
          // A provider that cannot be used is still shown, disabled, with why.
          const usable = p.models.filter((m) => !task.needs_vision || m.vision);
          if (!p.available) {
            return (
              <option key={p.provider} value="" disabled>
                {p.label} — {p.unavailable_reason ?? p.error ?? "unavailable"}
              </option>
            );
          }
          if (!usable.length) {
            return (
              <option key={p.provider} value="" disabled>
                {p.label} — no {task.needs_vision ? "vision " : ""}models served
              </option>
            );
          }
          return (
            <optgroup key={p.provider} label={p.label}>
              {usable.map((m) => (
                <option key={m.id} value={`${p.provider}/${m.id}`}>
                  {m.label}{m.vision ? " · vision" : ""}{size(m.size)}
                </option>
              ))}
            </optgroup>
          );
        })}
      </select>
      <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
        {task.description}
        {task.needs_vision && " Only models that can read images are listed."}
      </div>
      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not save."}
        </div>
      ) : null}
      {save.isSuccess && !save.isPending ? (
        <span className="faint" style={{ fontSize: 13 }}>Saved</span>
      ) : null}
    </div>
  );
}

export function ModelSettings() {
  const queryClient = useQueryClient();
  const settings = useQuery({
    queryKey: ["llm_settings"],
    queryFn: () => api.get<Settings>("/llm_settings"),
  });

  if (settings.isLoading) {
    return <section className="card"><h3>Models</h3><p className="faint">Loading…</p></section>;
  }
  if (settings.error) {
    return (
      <section className="card">
        <h3>Models</h3>
        <div className="banner">
          {settings.error instanceof ApiError
            ? settings.error.message : "Could not load model settings."}
        </div>
      </section>
    );
  }

  const data = settings.data!;
  const reachable = data.providers.filter((p) => p.available);
  const keyed = data.providers.filter(
    (p) => p.requires_credential && (p.available || p.linked));

  return (
    <section className="card">
      <h3>Models</h3>
      <p className="faint" style={{ fontSize: 13 }}>
        Which model runs which feature. A feature with no model set simply does
        not use one — the rest of the app is unaffected.{" "}
        {/* The way in to the usage page, put here because this is the screen
            where somebody decides what to bind, and the cost is what that
            decision turns on (#167). */}
        <Link to="/model-usage">See what they have cost</Link>.
      </p>

      {reachable.length === 0 ? (
        <div className="banner">
          No model provider is reachable. For a local Ollama host, set{" "}
          <code>SKYLIGHT_OLLAMA_URL</code> on the server and reload.
        </div>
      ) : null}

      {data.tasks.map((task) => (
        <TaskRow
          key={task.task}
          task={task}
          providers={data.providers}
          onChanged={() => queryClient.invalidateQueries({ queryKey: ["llm_settings"] })}
        />
      ))}

      {/* Only providers that need a key and could actually take one. A linked
          provider stays listed even when it is currently unavailable, because
          unlinking is the fix for some of the ways it gets that way. */}
      {keyed.length > 0 ? (
        <>
          <h4 style={{ marginTop: 24 }}>Provider keys</h4>
          <p className="faint" style={{ fontSize: 13 }}>
            A key here is a standing permission to spend money on this
            household's behalf. It is encrypted before it is stored and is never
            shown again.
          </p>
          {keyed.map((p) => (
            <ProviderKey
              key={p.provider}
              provider={p}
              onChanged={() => queryClient.invalidateQueries({ queryKey: ["llm_settings"] })}
            />
          ))}
        </>
      ) : null}

      <div className="faint" style={{ fontSize: 13, marginTop: 18 }}>
        {data.providers.filter((p) => p.planned).length > 0 && (
          <>Hosted providers are listed but not built yet — the reason beside
          each one says which issue tracks it.</>
        )}
        {!data.credentials_encrypted && (
          <div className="banner" style={{ marginTop: 10 }}>
            <code>SKYLIGHT_SECRET_KEY</code> is not set, so no hosted provider
            credential can be stored. The local provider needs no credential and
            is unaffected.
          </div>
        )}
      </div>
    </section>
  );
}
