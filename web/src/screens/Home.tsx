/*
 * The hub.
 *
 * Not the device's three-pane Home: the web app's home screen is the household
 * name with a switcher, the circular icon tab row, and a card for today.
 */
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import { api, type CalendarEvent, type Household } from "../api";
import { IconButton, eventTimeLabel } from "../components/ui";
import { DeviceShade } from "../components/DeviceShade";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import { signOut, signedInAs } from "../auth";
import {
  CalendarIcon, CheckIcon, ListIcon, MealsIcon, PhotosIcon,
  ProfilesIcon, RecipesIcon, SettingsIcon, SignOutIcon, StarIcon,
  SparkIcon,
} from "../components/icons";

const TABS = [
  { to: "/calendar", label: "Calendar", icon: <CalendarIcon />, bg: "var(--tab-calendar)" },
  { to: "/tasks", label: "Tasks", icon: <CheckIcon />, bg: "var(--tab-tasks)" },
  { to: "/rewards", label: "Rewards", icon: <StarIcon />, bg: "var(--tab-rewards)" },
  { to: "/lists", label: "Lists", icon: <ListIcon />, bg: "var(--tab-lists)" },
  { to: "/meals", label: "Meals", icon: <MealsIcon />, bg: "var(--tab-meals)" },
  { to: "/recipes", label: "Recipes", icon: <RecipesIcon />, bg: "var(--tab-recipes)" },
  { to: "/photos", label: "Photos", icon: <PhotosIcon />, bg: "var(--tab-photos)" },
  { to: "/profiles", label: "Profiles", icon: <ProfilesIcon />, bg: "var(--tab-profiles)" },
  { to: "/import", label: "Import", icon: <SparkIcon />, bg: "var(--tab-import)" },
];

function startOfToday(): string {
  const now = new Date();
  return new Date(now.getFullYear(), now.getMonth(), now.getDate()).toISOString();
}
function endOfToday(): string {
  const now = new Date();
  return new Date(now.getFullYear(), now.getMonth(), now.getDate(), 23, 59, 59)
    .toISOString();
}

export function Home({ household }: { household?: Household }) {
  const navigate = useNavigate();

  const today = useQuery({
    queryKey: ["events", "today"],
    queryFn: () => api.get<CalendarEvent[]>(
      `/calendar_events?after=${encodeURIComponent(startOfToday())}` +
      `&before=${encodeURIComponent(endOfToday())}`),
  });

  const date = new Date().toLocaleDateString(undefined, {
    weekday: "long", month: "long", day: "numeric",
  });
  const events = today.data ?? [];

  return (
    <>
      <div className="hub-head">
        <DeviceShade householdName={household?.name ?? "Skylight"} />
        <div className="corner">
          <OverflowMenu label="Account">
            {(close) => (
              <>
                {signedInAs() ? (
                  <div className="faint"
                       style={{ padding: "6px 14px 10px", fontSize: 13 }}>
                    Signed in as {signedInAs()}
                  </div>
                ) : null}
                <MenuItem icon={<ProfilesIcon width={18} height={18} />}
                          onClick={() => { close(); navigate("/profiles"); }}>
                  Profiles
                </MenuItem>
                <MenuItem icon={<CalendarIcon width={18} height={18} />}
                          onClick={() => { close(); navigate("/calendars"); }}>
                  Calendar accounts
                </MenuItem>
                <MenuItem icon={<SettingsIcon width={18} height={18} />}
                          onClick={() => { close(); navigate("/settings"); }}>
                  Settings
                </MenuItem>
                <MenuItem icon={<SignOutIcon width={18} height={18} />}
                          onClick={() => { close(); signOut(); }}>
                  Sign out
                </MenuItem>
              </>
            )}
          </OverflowMenu>
        </div>
      </div>

      <nav className="tabs">
        {TABS.map((tab) => (
          <IconButton
            key={tab.to}
            icon={tab.icon}
            label={tab.label}
            background={tab.bg}
            onClick={() => navigate(tab.to)}
          />
        ))}
      </nav>

      <div className="today-card">
        <h2 style={{ marginBottom: 4 }}>{date}</h2>
        {events.length === 0 ? (
          <div className="muted">No upcoming events today 😌</div>
        ) : (
          <div className="stack" style={{ marginTop: 10 }}>
            {events.map((event) => (
              <div key={event.id}>
                <div className="title">{event.summary}</div>
                <div className="sub">{eventTimeLabel(event, new Date())}</div>
              </div>
            ))}
          </div>
        )}
      </div>
    </>
  );
}
