/*
 * Adding a calendar — the drill-down.
 *
 * Shaped after the real Skylight web app: **Synced Calendars → Sync New
 * Calendar → pick a provider → one short form → approve.** Not one settings
 * page with everything on it, because the choices are sequential and each one
 * narrows the next: which service, then which account and direction, then which
 * calendars.
 *
 * Two things are taken verbatim from that flow because they are better than
 * what I would have guessed:
 *
 * **The direction is chosen before authorising, not per calendar afterwards.**
 * It is the question people actually have in mind ("does this send my stuff
 * back?"), and asking it at the end, once per calendar, buries it.
 *
 * **The email address is asked for up front.** Google does not need it — the
 * consent screen picks the account — but it becomes `login_hint`, which skips
 * the account chooser. It stays a hint: someone can still pick a different
 * account there, so nothing downstream assumes the address that comes back is
 * this one.
 */
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  ApiError, api, type CalendarProvider, type Profile, type SourceCalendar,
} from "../api";
import { ErrorNote, PageHead } from "../components/ui";
import { CalendarIcon, ListIcon } from "../components/icons";

/**
 * The picker's vocabulary, taken from Skylight's own Sync Calendar screen —
 * which #56 established is the authority, not our `PROVIDERS` tuple.
 *
 * Entries we have not built are listed and disabled rather than hidden: the
 * question "can this do Outlook?" deserves an answer on the screen where it is
 * asked, and a silently short list reads as "no" when the truth is "not yet".
 */
const CATALOGUE: {
  key: string; label: string; issue?: string; url?: boolean;
}[] = [
  { key: "google", label: "Google" },
  { key: "microsoft", label: "Outlook, Hotmail or Live", issue: "#58" },
  { key: "apple", label: "iCloud", issue: "#59" },
  { key: "cozi", label: "Cozi", issue: "#62" },
  { key: "teamsnap", label: "TeamSnap", issue: "#62" },
  { key: "url", label: "Calendar URL", url: true },
];

export function SyncPickProviderScreen() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const holidays = useMutation({
    mutationFn: () => api.post<SourceCalendar>("/source_calendars/built_in",
                                               { kind: "holidays" }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["source_calendars"] });
      navigate("/calendars");
    },
  });
  const providers = useQuery({
    queryKey: ["calendar_providers"],
    queryFn: () =>
      api.get<{ providers: CalendarProvider[]; credentials_encrypted: boolean }>(
        "/calendar_providers"),
  });

  const live = new Map(
    (providers.data?.providers ?? []).map((p) => [p.provider, p]));

  return (
    <>
      <PageHead title="Sync Calendar" />

      <div className="rowlist">
        {CATALOGUE.map((entry) => {
          if (entry.url) {
            return (
              <button key={entry.key} className="rowlink"
                      onClick={() => navigate("/calendars/new/url")}>
                <ListIcon width={18} height={18} />
                <span className="grow">{entry.label}</span>
              </button>
            );
          }
          const server = live.get(entry.key);
          const reason = server
            ? server.unavailable_reason
            : `Not built yet — tracked as ${entry.issue}.`;
          return (
            <button
              key={entry.key}
              className="rowlink"
              disabled={!server?.available}
              onClick={() => navigate(`/calendars/new/${entry.key}`)}
            >
              <span className="grow">
                {entry.label}
                {!server?.available && reason
                  ? <div className="why">{reason}</div>
                  : null}
              </span>
            </button>
          );
        })}
      </div>

      <h2 style={{ marginTop: 24 }}>Other</h2>
      <div className="rowlist">
        {/* No account, no credentials, nothing to paste — the calendar ships
            with us (#63), so this is one press rather than a flow. */}
        <button className="rowlink" disabled={holidays.isPending}
                onClick={() => holidays.mutate()}>
          <CalendarIcon width={18} height={18} />
          <span className="grow">
            US Holidays
            <div className="why">
              {holidays.isPending
                ? "Adding…"
                : "Federal holidays, including the observed dates. No account "
                  + "needed."}
            </div>
          </span>
        </button>
      </div>

      {holidays.error ? (
        <div className="banner" style={{ marginTop: 16 }}>
          {holidays.error instanceof ApiError
            ? holidays.error.message
            : "Could not add the holiday calendar."}
        </div>
      ) : null}
    </>
  );
}

const DIRECTIONS = [
  {
    value: "two_way",
    title: "Two-way sync",
    // Ours says more than Skylight's does, because ours means more: their
    // version only ever imported. Deleting is called out because it is the
    // irreversible half and it reaches somebody's real calendar.
    sub: (name: string) =>
      `Changes made here are sent back to ${name}. Deleting an event here ` +
      `deletes it there too.`,
  },
  {
    value: "one_way",
    title: "One-way sync",
    sub: (name: string) => `Changes made here are not sent back to ${name}.`,
  },
];

const PROVIDER_NAMES: Record<string, string> = {
  google: "Google Calendar",
  microsoft: "Outlook",
  apple: "iCloud",
};

export function SyncProviderScreen({ provider }: { provider: string }) {
  const [email, setEmail] = useState("");
  const [direction, setDirection] = useState("two_way");
  const name = PROVIDER_NAMES[provider] ?? provider;

  const connect = useMutation({
    mutationFn: async () => {
      const { authorize_url } = await api.post<{ authorize_url: string }>(
        "/calendar_accounts/connect",
        {
          provider,
          login_hint: email.trim() || null,
          // The chosen direction rides home on the return path rather than
          // being stored server-side: it is a preference for the picker that
          // follows, not a fact about the account.
          return_to: `/app/calendars?direction=${direction}`,
        });
      // A full navigation, not a popup — the consent screen is the provider's,
      // and a blocked popup would leave the button looking broken.
      window.location.href = authorize_url;
    },
  });

  return (
    <>
      <PageHead title={`Sync your ${name}`} />

      <div className="field">
        <label htmlFor="hint">{name} account</label>
        <input
          id="hint" type="email" value={email} autoFocus
          placeholder="you@gmail.com"
          onChange={(e) => setEmail(e.target.value)}
        />
        <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
          Optional. It only tells {name.split(" ")[0]} which account to offer
          first — you choose for real on their sign-in page.
        </div>
      </div>

      <div className="rowlist" style={{ marginTop: 18 }}>
        {DIRECTIONS.map((option) => (
          <button
            key={option.value}
            className={`optionrow${direction === option.value ? " on" : ""}`}
            role="radio"
            aria-checked={direction === option.value}
            onClick={() => setDirection(option.value)}
          >
            <span className="grow">
              <strong>{option.title}</strong>
              <div className="sub">{option.sub(name)}</div>
            </span>
            <span className={`radio${direction === option.value ? " on" : ""}`} />
          </button>
        ))}
      </div>

      {direction === "two_way" ? (
        <div className="faint" style={{ fontSize: 13, marginTop: 12 }}>
          Two-way is only possible on calendars you own. Shared calendars you
          can only read stay one-way, and the next screen says which are which.
        </div>
      ) : null}

      <ErrorNote error={connect.error} />

      <div className="bottom-action">
        <button
          className="btn primary"
          disabled={connect.isPending}
          onClick={() => connect.mutate()}
        >
          {connect.isPending ? "Opening…" : "Approve Access"}
        </button>
      </div>
    </>
  );
}

export function SyncUrlScreen() {
  const navigate = useNavigate();
  const [url, setUrl] = useState("");
  const [name, setName] = useState("");
  const [categoryId, setCategoryId] = useState("");

  const profiles = useQuery({
    queryKey: ["profiles"],
    queryFn: () => api.get<Profile[]>("/profiles"),
  });

  const save = useMutation({
    mutationFn: () => api.post<SourceCalendar>("/source_calendars", {
      url: url.trim(),
      name: name.trim() || null,
      category_id: categoryId ? Number(categoryId) : null,
    }),
    onSuccess: () => navigate("/calendars"),
  });

  return (
    <>
      <PageHead title="Calendar URL" />

      <p className="faint" style={{ fontSize: 13 }}>
        Google, Apple and Outlook each publish a secret address for a calendar —
        in Google it is under Settings → the calendar → “Secret address in iCal
        format”. Nothing signs in and no credentials are stored. It is
        read-only, and refreshes on their schedule rather than ours.
      </p>

      <div className="field">
        <label htmlFor="cal-url">Address</label>
        <input id="cal-url" value={url} autoFocus
               placeholder="https://calendar.google.com/calendar/ical/…/basic.ics"
               onChange={(e) => setUrl(e.target.value)} />
      </div>

      <div className="field">
        <label htmlFor="cal-name">Name</label>
        <input id="cal-name" value={name} placeholder="School term dates"
               onChange={(e) => setName(e.target.value)} />
      </div>

      <div className="field">
        <label htmlFor="cal-profile">Profile</label>
        <select id="cal-profile" value={categoryId}
                onChange={(e) => setCategoryId(e.target.value)}>
          <option value="">No profile</option>
          {(profiles.data ?? []).map((p) => (
            <option key={p.id} value={p.id}>{p.label}</option>
          ))}
        </select>
        <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
          Giving it a profile is what colours its events on the panel.
        </div>
      </div>

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not add it."}
        </div>
      ) : null}

      <div className="bottom-action">
        <button className="btn primary" disabled={!url.trim() || save.isPending}
                onClick={() => save.mutate()}>
          Add Calendar
        </button>
      </div>
    </>
  );
}
