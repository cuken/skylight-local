/*
 * Settings.
 *
 * The timezone case earns its test: it is the setting with the least visible
 * symptom when wrong — chore rollover and countdowns derive "today" from it —
 * and the server validates it, so the message has to reach the screen rather
 * than becoming "could not save".
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { SettingsScreen } from "./Settings";
import { ApiFailure, mockApi, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

const HOUSEHOLD = {
  id: 1, name: "Smith Home", timezone: "America/New_York",
  created_at: "2026-01-01T00:00:00Z",
  disney_profile_pictures: false, disney_screensaver: false,
  device_can_edit_rewards: false, device_can_adjust_points: false,
  counts: {}, frames: [], capabilities: ["read", "write", "manage_household"],
};

const FRAME = {
  id: 7, name: "skylight-pi5", released: false, timezone: "America/New_York",
  brightness: 200, category_id: null, created_at: "2026-01-01T00:00:00Z",
  last_seen_at: new Date().toISOString(), apps: ["calendar"],
  slideshow_speed: 10, slideshow_style: 0,
  sleeps_at: "22:30", wakes_at: "07:00", sleep_mode_on: true,
  start_week_on: "sunday", shade_weekends: false, dim_past_events: false,
  color_code_multi_profile_events: false, show_countdowns: "always",
  schedule_view_days: 3,
};

const HEALTH = {
  transport: "mqtt", mqtt_host: "mosquitto",
  last_success: new Date().toISOString(),
  last_failure_at: null, last_failure: null, configured: true,
  command: null, debounce_seconds: 2,
};

function server(over: Record<string, unknown> = {}) {
  signedIn();
  return mockApi({
    "/household": HOUSEHOLD,
    "/frames": [FRAME],
    "/admin/refresh": HEALTH,
    "/status_reports": { reports: [], next_cursor: null },
    "/albums": [{ id: 3, title: "Family", kind: "custom", position: 0,
                  photos_count: 12, exclude_from_slideshow: false }],
    ...over,
  });
}

describe("Settings", () => {
  it("saves a corrected timezone", async () => {
    const api = server({ "PATCH /household": { ...HOUSEHOLD, timezone: "Europe/London" } });
    renderScreen(<SettingsScreen />);

    const tz = await screen.findByLabelText(/timezone/i);
    // Everything renders disabled until the capabilities arrive, so the form
    // cannot be typed into before we know whether this account may use it.
    await waitFor(() => expect(tz).not.toBeDisabled());
    await userEvent.clear(tz);
    await userEvent.type(tz, "Europe/London");
    await userEvent.click(screen.getAllByRole("button", { name: "Save" })[0]);

    // `waitFor`, not a bare assertion: the click starts the mutation and the
    // request is dispatched asynchronously, so asserting immediately is a race
    // that only loses on a busy machine. Seen twice on 2026-08-12.
    await waitFor(() =>
      expect(api.lastCall("PATCH", "/household")?.body).toMatchObject({
        timezone: "Europe/London",
      }));
  });

  it("shows the server's reason for rejecting a timezone", async () => {
    // Typed by hand, so a typo is the expected failure rather than an edge case.
    server({
      "PATCH /household": new ApiFailure(
        422, "unprocessable", "Unknown timezone: 'America/New_Yrok'.", "timezone"),
    });
    renderScreen(<SettingsScreen />);

    const tz = await screen.findByLabelText(/timezone/i);
    // Everything renders disabled until the capabilities arrive, so the form
    // cannot be typed into before we know whether this account may use it.
    await waitFor(() => expect(tz).not.toBeDisabled());
    await userEvent.clear(tz);
    await userEvent.type(tz, "America/New_Yrok");
    await userEvent.click(screen.getAllByRole("button", { name: "Save" })[0]);

    expect(await screen.findByText(/unknown timezone/i)).toBeInTheDocument();
  });

  it("only sends the device settings that were touched", async () => {
    const api = server({ "PATCH /frames/7": FRAME });
    renderScreen(<SettingsScreen />);

    const card = (await screen.findByRole("heading", { name: "skylight-pi5" }))
      .closest("section") as HTMLElement;
    await userEvent.click(within(card).getByLabelText(/shade weekends/i));
    await userEvent.click(within(card).getByRole("button", { name: "Save" }));

    // A whole-frame PUT would stamp every other setting with whatever the
    // browser last read, which is how two clients overwrite each other.
    await waitFor(() => expect(api.lastCall("PATCH", "/frames/7")?.body)
      .toEqual({ shade_weekends: true }));
  });

  it("warns when nothing has been delivered recently", async () => {
    server({
      "/admin/refresh": {
        ...HEALTH,
        last_success: new Date(Date.now() - 40 * 3600 * 1000).toISOString(),
      },
    });
    renderScreen(<SettingsScreen />);

    // The whole point of the panel: a dead transport's only symptom is a panel
    // showing stale data, so the screen has to say so out loud (#65).
    expect(await screen.findByText(/may be showing stale data/i))
      .toBeInTheDocument();
  });

  it("offers the album the slideshow draws from", async () => {
    // Arguably the most-wanted setting on a photo frame, and it was reachable
    // from nowhere before #68.
    const api = server({ "PATCH /frames/7": FRAME });
    renderScreen(<SettingsScreen />);

    const card = (await screen.findByRole("heading", { name: "skylight-pi5" }))
      .closest("section") as HTMLElement;
    const picker = await within(card).findByLabelText(/album shown/i);
    await waitFor(() => expect(picker).not.toBeDisabled());
    await userEvent.selectOptions(picker, "3");
    await userEvent.click(within(card).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(api.lastCall("PATCH", "/frames/7")?.body)
      .toEqual({ current_album_id: 3 }));
  });

  it("confirms before letting the panel mint stars, but not before revoking",
     async () => {
    // Granting is the consequential direction — anyone at the wall could then
    // add stars without earning them. Revoking is safe and should not be made
    // tedious (#114).
    const api = server({
      "PATCH /household": { ...HOUSEHOLD, device_can_adjust_points: true },
    });
    renderScreen(<SettingsScreen />);

    const grant = await screen.findByLabelText(/adjust star balances/i);
    await waitFor(() => expect(grant).not.toBeDisabled());
    await userEvent.click(grant);

    // Nothing sent yet — the dialog is in the way.
    expect(api.lastCall("PATCH", "/household")).toBeUndefined();
    expect(await screen.findByText(/without earning them/i)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Allow" }));
    await waitFor(() => expect(api.lastCall("PATCH", "/household")?.body)
      .toEqual({ device_can_adjust_points: true }));
  });

  it("revokes without a confirmation", async () => {
    const api = server({
      "/household": { ...HOUSEHOLD, device_can_edit_rewards: true },
      "PATCH /household": { ...HOUSEHOLD, device_can_edit_rewards: false },
    });
    renderScreen(<SettingsScreen />);

    const box = await screen.findByLabelText(/create and edit rewards/i);
    await waitFor(() => expect(box).not.toBeDisabled());
    await userEvent.click(box);

    await waitFor(() => expect(api.lastCall("PATCH", "/household")?.body)
      .toEqual({ device_can_edit_rewards: false }));
  });

  it("hides the controls a member is not allowed to use", async () => {
    server({ "/household": { ...HOUSEHOLD, capabilities: ["read", "write"] } });
    renderScreen(<SettingsScreen />);

    const name = await screen.findByLabelText(/^name$/i);
    expect(name).toBeDisabled();
    // Offering a control that will 403 and apologising afterwards is worse
    // than not offering it.
    expect(screen.getByRole("button", { name: /send an update now/i }))
      .toBeDisabled();
  });
});

describe("Settings — removing a device (#80)", () => {
  const FRAME = {
    id: 7, name: "skylight-pi5", released: false, timezone: "America/New_York",
    category_id: null, created_at: "2026-08-01T00:00:00Z",
    last_seen_at: null, brightness: 200, slideshow_speed: 10,
    slideshow_style: 0, sleeps_at: null, wakes_at: null, sleep_mode_on: false,
    start_week_on: "sunday", shade_weekends: true, dim_past_events: true,
    color_code_multi_profile_events: true, show_countdowns: "always",
    schedule_view_days: 3, show_caption: true, show_heart: true,
    blur_effect: false, side_by_side: false, current_album_id: null,
    nightlight: false, nightlight_brightness: 40, nightlight_color: "warm",
    sleep_mode: "screen_off", sleep_sound: null, sleep_sound_volume: 70,
    start_sound: true, apps: ["calendar"],
  };

  function server(extra: Record<string, unknown> = {}) {
    signedIn();
    return mockApi({
      "/household": { id: 1, name: "Home", timezone: "America/New_York",
                      disney_profile_pictures: false, disney_screensaver: false,
                      device_can_edit_rewards: false,
                      device_can_adjust_points: false, frames: [], profiles: 0,
                      photos: 0, albums: 0, lists: 0, recipes: 0 },
      "/frames": [FRAME],
      "/albums": [],
      "/status_reports": [],
      "/admin/refresh": { configured: false, devices: 0, last_error: null,
                          last_sent_at: null },
      "/me": { username: "jordan", capabilities: ["manage_household"] },
      ...extra,
    });
  }

  it("says a device has never been seen rather than implying it is alive", async () => {
    server();
    renderScreen(<SettingsScreen />);
    expect(await screen.findByText(/last seen never/i)).toBeInTheDocument();
  });

  it("removes a device", async () => {
    const api = server({ "DELETE /frames/7": { deleted: 7 } });
    renderScreen(<SettingsScreen />);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for skylight-pi5/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /remove device/i }));
    await userEvent.click(await screen.findByRole("button", { name: /^remove$/i }));

    await waitFor(() => expect(api.lastCall("DELETE", "/frames/7")).toBeDefined());
    expect(api.lastCall("DELETE", "/frames/7")!.query).toBe("");
  });

  it("shows the server's refusal and only then offers to force it", async () => {
    /*
     * The refusal is the useful part: it is the difference between clearing a
     * dead binding and signing the wall panel out. Flattening it into "could
     * not delete" would throw away the only thing that tells them apart.
     */
    const api = server({
      "DELETE /frames/7": new ApiFailure(
        409, "conflict",
        "skylight-pi5 is still signed in on a device (Raspberry Pi 5)."),
    });
    renderScreen(<SettingsScreen />);

    await userEvent.click(
      await screen.findByRole("button", { name: /actions for skylight-pi5/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /remove device/i }));
    await userEvent.click(await screen.findByRole("button", { name: /^remove$/i }));

    expect(await screen.findByText(/still signed in on a device/i))
      .toBeInTheDocument();
    // Forcing is a second, deliberate click — never the first one.
    await userEvent.click(screen.getByRole("button", { name: /remove anyway/i }));
    await waitFor(() =>
      expect(api.lastCall("DELETE", "/frames/7")!.query).toContain("force=true"));
  });
});
