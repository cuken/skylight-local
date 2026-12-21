import { useEffect, useState } from "react";
import { Route, Routes, useLocation, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import {
  ApiError, api, clearToken, staticToken, useOidcTokens,
  type AuthConfig, type Household,
} from "./api";
import {
  accessToken, completeLogin, currentSession, loginSilently, signOut,
} from "./auth";
import { SignIn } from "./SignIn";
import { Home } from "./screens/Home";
import { CalendarScreen } from "./screens/Calendar";
import { CalendarsScreen } from "./screens/Calendars";
import {
  SyncPickProviderScreen, SyncProviderScreen, SyncUrlScreen,
} from "./screens/CalendarSync";
import { EventDetailScreen } from "./screens/EventDetail";
import { EventEditScreen } from "./screens/EventEdit";
import { TasksScreen } from "./screens/Tasks";
import { ListsScreen } from "./screens/Lists";
import { RewardsScreen } from "./screens/Rewards";
import { ProfilesScreen } from "./screens/Profiles";
import { MealsScreen } from "./screens/Meals";
import { RecipesScreen } from "./screens/Recipes";
import { RecipeDetailScreen } from "./screens/RecipeDetail";
import { PhotosScreen } from "./screens/Photos";
import { MagicImportScreen } from "./screens/MagicImport";
import { ModelUsageScreen } from "./screens/ModelUsage";
import { SettingsScreen } from "./screens/Settings";

// Under OIDC the access token lives in memory in auth.ts, never in storage.
useOidcTokens(accessToken);

/** The provider screen needs its name from the path. */
function SyncProviderRoute() {
  const { provider } = useParams();
  return <SyncProviderScreen provider={provider ?? "google"} />;
}

export function App() {
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [authed, setAuthed] = useState(false);
  const [startupError, setStartupError] = useState<string | null>(null);

  // One unauthenticated call decides everything: which sign-in to show, and
  // whether this page load is a redirect coming back from Keycloak.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const loaded = await api.get<AuthConfig>("/auth/config");
        if (cancelled) return;
        setConfig(loaded);

        if (loaded.mode === "oidc") {
          const options = { issuer: loaded.issuer!, clientId: loaded.client_id! };
          const returned = await completeLogin(options);
          const live = returned || Boolean(currentSession());
          if (!live) {
            // The access token dies with the page, so an ordinary reload has
            // nothing — while Keycloak's own session is very much alive. Ask it
            // silently before falling back to a sign-in screen whose only
            // button would bounce straight through anyway.
            if (await loginSilently(options)) return;   // navigating away
          }
          if (!cancelled) setAuthed(live);
        } else if (!cancelled) {
          setAuthed(Boolean(staticToken()));
        }
      } catch (caught) {
        if (!cancelled) {
          setStartupError(
            caught instanceof Error ? caught.message : "Could not start.");
        }
      }
    })();
    return () => { cancelled = true; };
  }, []);

  const household = useQuery({
    queryKey: ["household"],
    queryFn: () => api.get<Household>("/household"),
    enabled: authed,
  });

  if (startupError) {
    return (
      <div className="app" style={{ maxWidth: 460, paddingTop: "16vh" }}>
        <h1>Skylight</h1>
        <div className="banner">{startupError}</div>
        {/* Also an escape hatch: a failed startup with a live upstream session
            is otherwise unrecoverable without clearing cookies by hand. */}
        <div className="actions">
          <button className="btn" onClick={() => signOut()}>Sign out</button>
        </div>
      </div>
    );
  }
  if (!config) return <div className="app muted">Loading…</div>;
  if (!authed) return <SignIn config={config} onDone={() => setAuthed(true)} />;

  const failure = household.error;
  if (failure instanceof ApiError) {
    // Expired or revoked: back to sign-in rather than leaving every screen
    // showing an unexplained error.
    if (failure.status === 401) {
      clearToken();
      return <SignIn config={config} onDone={() => setAuthed(true)} />;
    }
    // 403 is different — signed in, but the realm granted no usable role.
    // Sending them back to sign in would loop straight back here, because the
    // identity provider session is still live and will re-authenticate the
    // same person. So this needs its own way out: a real sign-out that ends
    // the upstream session, not a link back to the login page.
    if (failure.status === 403) {
      return (
        <div className="app" style={{ maxWidth: 520, paddingTop: "14vh" }}>
          <h1>Not authorised</h1>
          <div className="banner">{failure.message}</div>
          <p className="muted">
            Ask whoever administers the realm to grant{" "}
            <code>{config.parent_role ?? "the parent role"}</code> or{" "}
            <code>{config.member_role ?? "the member role"}</code>.
          </p>
          <div className="actions">
            <button className="btn primary" onClick={() => signOut()}>
              Sign out
            </button>
          </div>
        </div>
      );
    }
  }

  // Tasks lays out one column per profile side by side, so it earns more room
  // than the reading-width shell the other screens want.
  const wide = useLocation().pathname.startsWith("/tasks");

  return (
    <div className={`app${wide ? " wide" : ""}`}>
      <Routes>
        <Route path="/" element={<Home household={household.data} />} />
        <Route path="/calendar" element={<CalendarScreen />} />
        <Route path="/calendars" element={<CalendarsScreen />} />
        <Route path="/calendars/new" element={<SyncPickProviderScreen />} />
        <Route path="/calendars/new/url" element={<SyncUrlScreen />} />
        <Route path="/calendars/new/:provider"
               element={<SyncProviderRoute />} />
        <Route path="/calendar/event/:instanceId"
               element={<EventDetailScreen />} />
        <Route path="/calendar/event/:instanceId/edit"
               element={<EventEditScreen />} />
        <Route path="/tasks" element={<TasksScreen />} />
        <Route path="/lists" element={<ListsScreen />} />
        <Route path="/rewards" element={<RewardsScreen />} />
        <Route path="/profiles" element={<ProfilesScreen />} />
        <Route path="/meals" element={<MealsScreen />} />
        <Route path="/recipes" element={<RecipesScreen />} />
        <Route path="/recipes/:recipeId" element={<RecipeDetailScreen />} />
        <Route path="/photos" element={<PhotosScreen />} />
        <Route path="/import" element={<MagicImportScreen />} />
        <Route path="/settings" element={<SettingsScreen />} />
        <Route path="/model-usage" element={<ModelUsageScreen />} />
      </Routes>
    </div>
  );
}
