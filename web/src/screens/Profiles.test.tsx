/*
 * Profiles, and the ownership boundary.
 *
 * A profile linked to an account belongs to that account, and being a parent
 * does not change that — see `services/profiles.py::may_manage`. The server is
 * the authority and enforces it regardless; this mirror exists so the UI does
 * not offer a button that is going to 403.
 *
 * It matters more than a tidy UI: a linked profile is about to carry that
 * person's connected Google and iCloud credentials.
 */
import { describe, expect, it } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ProfilesScreen } from "./Profiles";
import { ApiFailure, mockApi, profile, signedIn } from "../test/server";
import { renderScreen } from "../test/render";

const JORDAN = profile({ id: 1, label: "Jordan", web_username: "jordan" });
const CASEY = profile({ id: 2, label: "Casey", web_username: "casey" });
const KID = profile({ id: 3, label: "Riley", web_username: null });

/** Signed in as Jordan, a parent — the case that must still be refused. */
function asTom(capabilities = ["read", "write", "redeem", "manage_rewards",
                              "adjust_points", "manage_household"]) {
  signedIn();
  return mockApi({
    "/profiles": [JORDAN, CASEY, KID],
    "/me": { subject: "jordan", roles: ["skylight-parent"], capabilities,
             household_id: 1, profile: JORDAN },
    "PATCH /profiles/1": JORDAN,
    "PATCH /profiles/3": KID,
  });
}

/**
 * The card for one profile.
 *
 * Matched on a prefix, not an exact name: the owned profile's heading also
 * contains the "you" badge, so its accessible name is "Jordan you".
 */
function card(label: string) {
  const heading = screen.getByRole("heading", { name: new RegExp(`^${label}\\b`) });
  return heading.closest(".card") as HTMLElement;
}

describe("Profiles ownership", () => {
  it("lets you manage your own profile", async () => {
    asTom();
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Jordan\b/ });

    expect(within(card("Jordan")).getByRole("button", { name: /edit/i }))
      .toBeInTheDocument();
    expect(within(card("Jordan")).getByRole("button", { name: /delete jordan/i }))
      .toBeInTheDocument();
  });

  it("marks which profile you are", async () => {
    asTom();
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Jordan\b/ });
    expect(within(card("Jordan")).getByText("you")).toBeInTheDocument();
    expect(within(card("Casey")).queryByText("you")).not.toBeInTheDocument();
  });

  it("refuses another adult's profile, parent role notwithstanding", async () => {
    asTom();
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Casey\b/ });

    const casey = card("Casey");
    expect(within(casey).queryByRole("button", { name: /edit/i }))
      .not.toBeInTheDocument();
    expect(within(casey).queryByRole("button", { name: /delete casey/i }))
      .not.toBeInTheDocument();
    // …and says why, rather than silently omitting the controls.
    expect(within(casey).getByText(/only casey can change this/i))
      .toBeInTheDocument();
  });

  it("lets a parent manage a profile nobody has claimed", async () => {
    // This is how the children's profiles get maintained.
    asTom();
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Riley\b/ });
    expect(within(card("Riley")).getByRole("button", { name: /edit/i }))
      .toBeInTheDocument();
  });

  it("refuses an unclaimed profile to a member", async () => {
    asTom(["read", "write", "redeem"]);          // no manage_household
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Riley\b/ });
    expect(within(card("Riley")).queryByRole("button", { name: /edit/i }))
      .not.toBeInTheDocument();
  });

  it("still lets a member edit their own profile", async () => {
    asTom(["read", "write", "redeem"]);
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Jordan\b/ });
    expect(within(card("Jordan")).getByRole("button", { name: /edit/i }))
      .toBeInTheDocument();
  });

  it("shows everyone, because ownership restricts managing and not seeing", async () => {
    asTom(["read"]);
    renderScreen(<ProfilesScreen />);
    // A family calendar in which people cannot see each other would not be one.
    for (const name of ["Jordan", "Casey", "Riley"]) {
      expect(await screen.findByRole("heading", { name: new RegExp(`^${name}\\b`) })).toBeInTheDocument();
    }
  });

  it("hides the account field on a profile you may not relink", async () => {
    // Relinking is how ownership would be *taken* rather than exercised.
    asTom();
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Riley\b/ });

    await userEvent.click(within(card("Riley")).getByRole("button", { name: /edit/i }));
    expect(await screen.findByLabelText(/sign-in account/i)).toBeInTheDocument();
  });
});

describe("Profiles deletion", () => {
  it("explains what is in the way and offers somewhere to move it", async () => {
    signedIn();
    mockApi({
      "/profiles": [JORDAN, KID],
      "/me": { subject: "jordan", roles: [], capabilities: ["manage_household"],
               household_id: 1, profile: JORDAN },
      "DELETE /profiles/3": new ApiFailure(
        409, "profile_in_use",
        "Profile still has 3 chores, 12 ledger entries. "
        + "Pass ?reassign_to=<other profile id>.", "reassign_to"),
    });
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Riley\b/ });

    await userEvent.click(within(card("Riley"))
      .getByRole("button", { name: /delete riley/i }));
    await userEvent.click(await screen.findByRole("button", { name: /^delete$/i }));

    // The counts are the actionable part; "in use" alone would not be.
    expect(await screen.findByText(/12 ledger entries/i)).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByLabelText(/move everything to/i)).toBeInTheDocument());
  });

  it("offers leaving their things unassigned, and sends unassign=true", async () => {
    // #191. Reassignment is wrong for a profile that was never a person: a
    // "Family" bucket's events are the household's, and moving them onto a
    // real person to be rid of the bucket makes the calendar wrong.
    signedIn();
    const api = mockApi({
      "/profiles": [JORDAN, KID],
      "/me": { subject: "jordan", roles: [], capabilities: ["manage_household"],
               household_id: 1, profile: JORDAN },
      "DELETE /profiles/3": new ApiFailure(
        409, "profile_in_use",
        "Profile still has 337 events. Pass ?reassign_to=<other profile id> "
        + "or ?unassign=true to leave them unassigned.", "reassign_to"),
    });
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Riley\b/ });

    await userEvent.click(within(card("Riley"))
      .getByRole("button", { name: /delete riley/i }));
    await userEvent.click(await screen.findByRole("button", { name: /^delete$/i }));

    const choice = await screen.findByLabelText(/what happens to their things/i);
    await userEvent.selectOptions(choice, "unassign");

    // No target needed once nothing is being handed to anybody.
    const confirm = screen.getByRole("button", { name: /^delete$/i });
    expect(confirm).not.toBeDisabled();
    await userEvent.click(confirm);

    await waitFor(() => expect(
      api.calls.some((c: any) =>
        c.method === "DELETE" && (c.query ?? "").includes("unassign=true"))).toBe(true));
  });

  it("will not offer unassigning when star history is in the way", async () => {
    // The ledger is the one thing that cannot belong to nobody, so the only
    // way out is naming a target — offering the other option would be a lie.
    signedIn();
    mockApi({
      "/profiles": [JORDAN, KID],
      "/me": { subject: "jordan", roles: [], capabilities: ["manage_household"],
               household_id: 1, profile: JORDAN },
      "DELETE /profiles/3": new ApiFailure(
        409, "ledger_needs_an_owner",
        "12 ledger entries cannot be unassigned — star history has to belong "
        + "to somebody. Reassign instead.", "reassign_to"),
    });
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Riley\b/ });

    await userEvent.click(within(card("Riley"))
      .getByRole("button", { name: /delete riley/i }));
    await userEvent.click(await screen.findByRole("button", { name: /^delete$/i }));

    expect(await screen.findByText(/star history has to belong/i)).toBeInTheDocument();
    expect(await screen.findByLabelText(/what happens to their things/i)).toBeDisabled();
    expect(screen.getByLabelText(/move everything to/i)).toBeInTheDocument();
  });
});

describe("Profiles — the avatar picker", () => {
  const RACCOON = {
    name: "raccoon", label: "Raccoon", kind: "default",
    urls: { original: "/avatars/avatar_raccoon.png", xl: "/avatars/avatar_raccoon_336.png",
            large: "/avatars/avatar_raccoon_112.png", medium: "/avatars/avatar_raccoon_80.png",
            small: "/avatars/avatar_raccoon_48.png" },
  };
  const COMET = {
    name: "comet", label: "Comet", kind: "disney",
    urls: { original: "/avatars/disney_comet.png", xl: "/avatars/disney_comet_336.png",
            large: "/avatars/disney_comet_112.png", medium: "/avatars/disney_comet_80.png",
            small: "/avatars/disney_comet_48.png" },
  };

  function withAvatars(avatars: unknown[]) {
    signedIn();
    return mockApi({
      "/profiles": [JORDAN, KID],
      "/me": { subject: "jordan", roles: ["skylight-parent"],
               capabilities: ["manage_household"], household_id: 1, profile: JORDAN },
      "/avatars": avatars,
      "PATCH /profiles/3": KID,
      "PUT /profiles/3/avatar": { ...KID, avatar_url: "/avatars/disney_comet.png" },
    });
  }

  it("saves the character that was picked", async () => {
    const api = withAvatars([RACCOON, COMET]);
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Riley\b/ });

    await userEvent.click(within(card("Riley")).getByRole("button", { name: /edit/i }));
    await userEvent.click(await screen.findByRole("button", { name: "Comet" }));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => {
      expect(api.calls.some((c) => c.method === "PUT"
                                && c.path === "/profiles/3/avatar")).toBe(true);
    });
    const sent = api.calls.find((c) => c.method === "PUT")!;
    // A name, never a URL — the server refuses URLs, and accepting one would
    // let a profile point at any host on the internet.
    expect(sent.body).toEqual({ name: "comet" });
  });

  it("offers no premium characters when the household has the add-on off", async () => {
    /*
     * The server simply omits them, and the picker renders what it is given —
     * so this asserts absence rather than a disabled control. There is nothing
     * to explain in the UI: the switch lives on the frame.
     */
    withAvatars([RACCOON]);
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Riley\b/ });

    await userEvent.click(within(card("Riley")).getByRole("button", { name: /edit/i }));
    expect(await screen.findByRole("button", { name: "Raccoon" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Comet" })).not.toBeInTheDocument();
    expect(screen.queryByText("Premium")).not.toBeInTheDocument();
  });

  it("lets an upload win over a picked character", async () => {
    /*
     * A family that did both meant the photo — it is the more specific intent,
     * and guessing the other way round would be the annoying answer.
     */
    const api = withAvatars([RACCOON, COMET]);
    renderScreen(<ProfilesScreen />);
    await screen.findByRole("heading", { name: /^Riley\b/ });

    await userEvent.click(within(card("Riley")).getByRole("button", { name: /edit/i }));
    await userEvent.click(await screen.findByRole("button", { name: "Comet" }));
    await userEvent.upload(screen.getByLabelText(/picture/i),
                           new File(["x"], "riley.png", { type: "image/png" }));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));

    await waitFor(() => {
      expect(api.calls.some((c) => c.path === "/profiles/3/avatar")).toBe(true);
    });
    expect(api.calls.some((c) => c.method === "PUT")).toBe(false);
  });
});
