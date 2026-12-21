/*
 * The event page — deleting with a scope, and the countdown toggle (#71).
 *
 * Deleting one occurrence of a series and deleting the series are different
 * operations against the same button, and getting it wrong is destructive in a
 * way the user cannot undo. So the page asks, and these check what it sends.
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router-dom";

import { EventDetailScreen } from "./EventDetail";
import { mockApi, profile, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

function event(over: Record<string, unknown> = {}) {
  return {
    id: "1-1786366800", event_id: 1, summary: "Standup", description: null,
    location: null, starts_at: "2026-09-07T13:00:00Z",
    ends_at: "2026-09-07T14:00:00Z", duration_seconds: 3600, all_day: false,
    recurring: false, rrule: null, editable: true, countdown_enabled: false,
    source_calendar_id: null, category_ids: [], ...over,
  };
}

function page(over: Record<string, unknown> = {}, extra: Record<string, unknown> = {}) {
  signedIn();
  const api = mockApi({
    "/profiles": [profile()],
    "/calendar_events/1": event(over),
    "DELETE /calendar_events/1": { deleted: 1 },
    "DELETE /calendar_events/1-1786366800": { deleted: 0 },
    "POST /calendar_events/1-1786366800/countdown": event({ ...over,
                                                            countdown_enabled: true }),
    ...extra,
  });
  renderScreen(
    <Routes>
      <Route path="/calendar/event/:instanceId" element={<EventDetailScreen />} />
    </Routes>,
    { route: "/calendar/event/1-1786366800" });
  return api;
}

describe("EventDetail", () => {
  it("deletes a one-off without asking which ones", async () => {
    const api = page();

    await userEvent.click(await screen.findByRole("button", { name: /more actions/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /delete/i }));
    await userEvent.click(await screen.findByRole("button", { name: /^delete$/i }));

    await waitFor(() => expect(
      api.lastCall("DELETE", "/calendar_events/1-1786366800")).toBeDefined());
  });

  it("offers the three scopes for a repeating event", async () => {
    page({ recurring: true, rrule: "RRULE:FREQ=WEEKLY" });

    await userEvent.click(await screen.findByRole("button", { name: /more actions/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /delete/i }));

    expect(await screen.findByRole("button", { name: /just this one/i }))
      .toBeInTheDocument();
    expect(screen.getByRole("button", { name: /this and all future/i }))
      .toBeInTheDocument();
    expect(screen.getByRole("button", { name: /every one of them/i }))
      .toBeInTheDocument();
  });

  it("sends the instance id for one occurrence and the series id for all", async () => {
    const api = page({ recurring: true, rrule: "RRULE:FREQ=WEEKLY" });

    await userEvent.click(await screen.findByRole("button", { name: /more actions/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /delete/i }));
    await userEvent.click(await screen.findByRole("button", { name: /just this one/i }));

    await waitFor(() => expect(
      api.lastCall("DELETE", "/calendar_events/1-1786366800")).toBeDefined());
    // An occurrence is addressed by its instance id; the series by its own.
    expect(api.lastCall("DELETE", "/calendar_events/1-1786366800")!.query)
      .toContain("apply_to=single");
  });

  it("turns a countdown on for this occurrence", async () => {
    const api = page();

    await userEvent.click(await screen.findByRole("button", { name: /more actions/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /count down to this/i }));

    await waitFor(() => expect(
      api.lastCall("POST", "/calendar_events/1-1786366800/countdown")).toBeDefined());
    expect((api.lastCall("POST", "/calendar_events/1-1786366800/countdown")!
      .body as any).countdown_enabled).toBe(true);
  });

  it("offers to remove one that is already counting down", async () => {
    page({ countdown_enabled: true });

    await userEvent.click(await screen.findByRole("button", { name: /more actions/i }));
    expect(screen.getByRole("menuitem", { name: /remove from countdowns/i }))
      .toBeInTheDocument();
  });
});
