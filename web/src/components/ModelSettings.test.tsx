/*
 * Linking a hosted model provider (#127).
 *
 * The cases worth holding: a key must never come back out onto the screen, a
 * rejected key must say what the provider said rather than "could not save",
 * and a provider that cannot store a key at all must not offer a box to type
 * one into.
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ModelSettings } from "./ModelSettings";
import { ApiFailure, mockApi, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

const LOCAL = {
  provider: "local", label: "Local (Ollama)", available: true,
  unavailable_reason: null, planned: false, requires_credential: false,
  linked: false, account_id: null, last_error: null, error: null,
  models: [{ id: "gemma4:12b", label: "gemma4:12b", vision: true, tools: true,
             context: null, size: null }],
};

const ZEN = {
  provider: "opencode", label: "OpenCode Zen", available: true,
  unavailable_reason: null, planned: false, requires_credential: true,
  linked: false, account_id: null, last_error: null, error: null,
  models: [],
};

const TASKS = [
  { task: "magic_import", label: "Magic Import", description: "Reads a photo.",
    needs_vision: true, provider: null, model: null, enabled: false },
];

function server(providers: unknown[], over: Record<string, unknown> = {}) {
  signedIn();
  return mockApi({
    "/llm_settings": { providers, tasks: TASKS, credentials_encrypted: true },
    ...over,
  });
}

describe("ModelSettings — provider keys", () => {
  it("sends a typed key and never renders it back", async () => {
    const api = server([LOCAL, ZEN], {
      "POST /llm_accounts": { id: 4, provider: "opencode", status: "ok",
                              last_error: null, base_url: null,
                              linked_at: "2026-08-12T00:00:00Z" },
    });
    renderScreen(<ModelSettings />);

    const field = await screen.findByLabelText("OpenCode Zen");
    await userEvent.type(field, "sk-zen-secret");
    await userEvent.click(screen.getByRole("button", { name: "Link" }));

    await waitFor(() => {
      expect(api.calls.some((c) => c.path === "/llm_accounts")).toBe(true);
    });
    const sent = api.calls.find((c) => c.method === "POST")!;
    expect(sent.body).toEqual({ provider: "opencode", api_key: "sk-zen-secret" });

    // The field is cleared, and nothing on the page carries the key.
    await waitFor(() => expect(field).toHaveValue(""));
    expect(document.body.textContent).not.toContain("sk-zen-secret");
  });

  it("is a password field, so a shoulder or a screenshot does not get the key", async () => {
    server([LOCAL, ZEN]);
    renderScreen(<ModelSettings />);
    const field = await screen.findByLabelText("OpenCode Zen");
    expect(field).toHaveAttribute("type", "password");
  });

  it("shows what the provider said when it refuses a key", async () => {
    server([LOCAL, ZEN], {
      "POST /llm_accounts": new ApiFailure(
        422, "cannot_link", "OpenCode Zen rejected that key: invalid api key"),
    });
    renderScreen(<ModelSettings />);

    await userEvent.type(await screen.findByLabelText("OpenCode Zen"), "sk-typo");
    await userEvent.click(screen.getByRole("button", { name: "Link" }));

    expect(await screen.findByText(/rejected that key: invalid api key/))
      .toBeInTheDocument();
  });

  it("offers no key field for a provider that needs none", async () => {
    server([LOCAL]);
    renderScreen(<ModelSettings />);
    await screen.findByText("Models");
    expect(screen.queryByText("Provider keys")).not.toBeInTheDocument();
  });

  it("offers no key field for a provider that is not built yet", async () => {
    /*
     * A box that accepts a key and then always fails is worse than no box: it
     * reads as a broken integration rather than an unbuilt one, and the reason
     * is already shown against the model dropdown.
     */
    server([LOCAL, { ...ZEN, available: false, planned: true,
                     unavailable_reason: "Not built yet — see #128." }]);
    renderScreen(<ModelSettings />);
    await screen.findByText("Models");
    expect(screen.queryByLabelText("OpenCode Zen")).not.toBeInTheDocument();
  });

  it("unlinks a linked provider and says a key was rejected when one was", async () => {
    const api = server(
      [LOCAL, { ...ZEN, linked: true, account_id: 4, status: "needs_link",
                last_error: "401 invalid api key" }],
      { "DELETE /llm_accounts/4": { deleted: true,
                                    unbound_tasks: ["magic_import"] } });
    renderScreen(<ModelSettings />);

    expect(await screen.findByText("Key rejected — link it again")).toBeInTheDocument();
    expect(screen.getByText("401 invalid api key")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Unlink" }));
    await waitFor(() => {
      expect(api.calls.some(
        (c) => c.method === "DELETE" && c.path === "/llm_accounts/4")).toBe(true);
    });
  });
});
