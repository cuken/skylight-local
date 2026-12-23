/*
 * The calendar's week agenda.
 *
 * The regression worth pinning is the day key. It was
 * `toISOString().slice(0,10)` — the **UTC** day — so a 9pm event in a
 * negative-offset zone grouped onto tomorrow, and in a positive-offset zone
 * every single day was off by one. The grid is drawn in local time, so the key
 * has to be local too.
 *
 * These run with TZ=America/New_York (set in vitest.config.ts), which is the
 * household's zone and the one the bug showed up in.
 *
 * **The clock is frozen, and that is not incidental** (#226). The screen draws
 * the week around *today*, and these fixtures are dated. Written against a
 * real clock they passed for six days and then failed forever, because the
 * week moved on and the events fell outside it — which is what they did, and
 * they sat red on `main` for days afterwards saying nothing about the code.
 * A dated fixture needs a fixed today.
 */
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { CalendarScreen, EventDialog } from "./Calendar";
import { mockApi, profile, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

function event(over: Record<string, unknown> = {}) {
  return {
    id: "1-1", event_id: 1, summary: "Dinner", description: null,
    location: null, starts_at: "2026-08-12T18:00:00Z", ends_at: null,
    all_day: false, recurring: false, rrule: null, category_ids: [],
    countdown_enabled: false, duration_seconds: 0, editable: true,
    source_calendar_id: null, ...over,
  };
}

function server(events: unknown[]) {
  signedIn();
  return mockApi({ "/profiles": [profile()], "/calendar_events": events });
}

/** The agenda row for a given day number. */
function dayRow(number: string) {
  const cell = screen.getAllByText(number)
    .find((el) => el.classList.contains("num"));
  return cell?.closest(".agenda-day") as HTMLElement;
}

describe("Calendar week agenda", () => {
  // Inside the week these fixtures live in: Wed 2026-08-12, midday local.
  beforeAll(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.setSystemTime(new Date("2026-08-12T16:00:00Z"));
  });
  afterAll(() => vi.useRealTimers());

  it("groups a late-evening event on the local day, not the UTC one", async () => {
    // 2026-08-12T01:30:00Z is 2026-08-11 21:30 in New York. Grouping by the
    // UTC date would put it on the 12th.
    server([event({ starts_at: "2026-08-12T01:30:00Z", summary: "Late film" })]);
    renderScreen(<CalendarScreen />);
    await screen.findByText("Late film");

    expect(within(dayRow("11")).getByText("Late film")).toBeInTheDocument();
    expect(within(dayRow("12")).queryByText("Late film")).not.toBeInTheDocument();
  });

  it("keeps an all-day birthday on its UTC calendar date", async () => {
    const api = server([event({ starts_at: "2026-08-09T00:00:00Z", all_day: true,
                    summary: "Birthday" })]);
    renderScreen(<CalendarScreen />);
    await screen.findByText("Birthday");
    expect(within(dayRow("9")).getByText("Birthday")).toBeInTheDocument();
    const query = new URLSearchParams(api.lastCall("GET", "/calendar_events")!.query);
    expect(Date.parse(query.get("after")!)).toBeLessThanOrEqual(Date.parse("2026-08-09"));
  });

  it("opens and saves an imported all-day date without shifting it", async () => {
    const birthday = { ...event(), starts_at: "2026-12-24T00:00:00Z", all_day: true };
    signedIn();
    const api = mockApi({ "PATCH /calendar_events/1": birthday });
    renderScreen(<EventDialog profiles={[]} defaultDate={new Date()} event={birthday}
                              onClose={() => {}} onSaved={() => {}} />);
    expect(screen.getByLabelText("Date")).toHaveValue("2026-12-24");
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));
    await waitFor(() => expect(api.lastCall("PATCH", "/calendar_events/1")?.body)
      .toMatchObject({ starts_at: "2026-12-24T00:00:00.000Z", all_day: true }));
  });

  it("groups a midday event on its own day", async () => {
    server([event({ starts_at: "2026-08-12T16:00:00Z", summary: "Lunch" })]);
    renderScreen(<CalendarScreen />);
    await screen.findByText("Lunch");
    expect(within(dayRow("12")).getByText("Lunch")).toBeInTheDocument();
  });

  it("shows an explicit empty bar rather than blank space", async () => {
    // Deliberate: a blank row reads as "still loading".
    server([]);
    renderScreen(<CalendarScreen />);
    expect((await screen.findAllByText(/no events/i)).length).toBe(7);
  });

  it("renders the whole week", async () => {
    server([]);
    renderScreen(<CalendarScreen />);
    await screen.findAllByText(/no events/i);
    expect(document.querySelectorAll(".agenda-day").length).toBe(7);
  });

  it("marks today, and only today", async () => {
    server([]);
    renderScreen(<CalendarScreen />);
    await screen.findAllByText(/no events/i);
    // Orange is reserved for "now"; exactly one day may claim it.
    expect(document.querySelectorAll(".agenda-day.today").length).toBe(1);
  });

  it("disables Today when the week already contains it", async () => {
    server([]);
    renderScreen(<CalendarScreen />);
    expect(await screen.findByRole("button", { name: /today/i })).toBeDisabled();
  });
});

describe("Calendar — month view, countdowns and recurrence (#71)", () => {
  function full(events: unknown[], countdowns: unknown[] = []) {
    signedIn();
    return mockApi({
      "/profiles": [profile()],
      "/calendar_events": events,
      "/countdowns": countdowns,
      "POST /calendar_events": event(),
    });
  }

  it("switches to a month grid and back", async () => {
    full([]);
    renderScreen(<CalendarScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /month/i }));
    expect(await screen.findByRole("grid", { name: /month/i })).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: /week/i }));
    expect(screen.queryByRole("grid", { name: /month/i })).not.toBeInTheDocument();
  });

  it("draws six whole weeks so the grid does not change height", async () => {
    full([]);
    renderScreen(<CalendarScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /month/i }));
    const grid = await screen.findByRole("grid", { name: /month/i });
    expect(within(grid).getAllByRole("gridcell")).toHaveLength(42);
  });

  it("shows countdowns, soonest first, with the unit agreeing with the number",
     async () => {
    full([], [
      { ...event({ id: "2-1", summary: "Holiday" }), days_remaining: 10 },
      { ...event({ id: "3-1", summary: "Birthday" }), days_remaining: 1 },
    ]);
    renderScreen(<CalendarScreen />);

    const strip = await screen.findByLabelText(/countdowns/i);
    expect(within(strip).getByText("Holiday")).toBeInTheDocument();
    // Singular for one, plural for the rest — the strip reads as a sentence.
    expect(within(strip).getByText("day")).toBeInTheDocument();
    expect(within(strip).getByText("days")).toBeInTheDocument();
  });

  it("hides the countdown strip when there are none", async () => {
    full([]);
    renderScreen(<CalendarScreen />);
    await screen.findByRole("button", { name: /add event/i });
    expect(screen.queryByLabelText(/countdowns/i)).not.toBeInTheDocument();
  });

  it("creates a repeating event from the day picker", async () => {
    const api = full([]);
    renderScreen(<CalendarScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /add event/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Standup");
    await userEvent.selectOptions(screen.getByLabelText(/repeats/i), "weekly");
    await userEvent.click(screen.getByRole("button", { name: "Tuesday" }));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() =>
      expect(api.lastCall("POST", "/calendar_events")).toBeDefined());
    expect((api.lastCall("POST", "/calendar_events")!.body as any).rrule)
      .toBe("RRULE:FREQ=WEEKLY;BYDAY=TU");
  });

  it("assigns an event to several profiles at once", async () => {
    signedIn();
    const bo = profile({ id: 2, label: "Bo", color: "#C05B4D" });
    const api = mockApi({
      "/profiles": [profile(), bo],
      "/calendar_events": [],
      "/countdowns": [],
      "POST /calendar_events": event(),
    });
    renderScreen(<CalendarScreen />);

    await userEvent.click(await screen.findByRole("button", { name: /add event/i }));
    await userEvent.type(await screen.findByLabelText(/what/i), "Swimming");
    await userEvent.click(screen.getByRole("button", { name: "Casey" }));
    await userEvent.click(screen.getByRole("button", { name: "Bo" }));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() =>
      expect(api.lastCall("POST", "/calendar_events")).toBeDefined());
    expect((api.lastCall("POST", "/calendar_events")!.body as any).category_ids)
      .toEqual([1, 2]);
  });
});
