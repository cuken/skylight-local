/*
 * Connecting and managing external calendars.
 *
 * Three ideas shape this screen, and none of them are cosmetic.
 *
 * **Two sync buttons, not one.** An incremental sync honours only *stated*
 * deletions, because a page saying "these three changed" is not a claim about
 * what the calendar contains. So it structurally cannot repair drift — and if
 * "Sync now" is the only button, someone whose calendar has gone wrong will
 * press it five times and conclude the app is broken. "Resync from scratch"
 * drops the cursor and re-enumerates, and it is the only thing that fixes
 * anything.
 *
 * **A sync token expiring is not an error.** Google expires them routinely and
 * the server self-heals. Showing that as a failure — or worse as "reconnect" —
 * gets people to disconnect working accounts and lose their calendar-to-profile
 * mapping. Only a dead *refresh* token is a reconnect, and it arrives as its own
 * flag.
 *
 * **An account belongs to a person, not the household.** Everyone sees it
 * exists, because otherwise its events appear to come from nowhere; only its
 * owner gets the buttons. `canManage` mirrors the server, which enforces it
 * regardless — the mirror exists so the UI does not offer something that is
 * going to 403.
 */
import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  ApiError, api,
  type CalendarAccount, type CalendarProvider, type Me, type Profile,
  type RemoteCalendar, type ScheduledSource, type SourceCalendar,
  type SyncResult, type SyncStatus,
} from "../api";
import {
  Avatar, Dialog, EmptyState, ErrorNote, PageHead, tint,
} from "../components/ui";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import {
  CalendarIcon, PencilIcon, RepeatIcon, SettingsIcon, TrashIcon,
} from "../components/icons";

/** Outcomes the callback redirects back with. Written for a person to read. */
const CONNECT_MESSAGES: Record<string, string> = {
  ok: "Calendar account connected. Choose which calendars to import.",
  denied: "You cancelled before granting access, so nothing was connected.",
  failed: "That sign-in link had already been used or had expired. Try again.",
  refused:
    "Google would not complete the connection. If it has been connected " +
    "before, remove it at myaccount.google.com/permissions and retry.",
  invalid: "That link was incomplete. Start the connection again.",
};

const PROVIDER_LABELS: Record<string, string> = {
  google: "Google",
  microsoft: "Outlook",
  apple: "iCloud",
};

function when(value: string | null | undefined): string {
  if (!value) return "never";
  const then = new Date(value).getTime();
  const seconds = Math.round((Date.now() - then) / 1000);
  const ago = seconds >= 0;
  const n = Math.abs(seconds);
  const say = (v: number, unit: string) =>
    `${ago ? "" : "in "}${v} ${unit}${v === 1 ? "" : "s"}${ago ? " ago" : ""}`;
  if (n < 60) return ago ? "just now" : "any moment";
  if (n < 3600) return say(Math.round(n / 60), "minute");
  if (n < 86400) return say(Math.round(n / 3600), "hour");
  return say(Math.round(n / 86400), "day");
}

/** "2 added, 1 removed" — exact, because `SyncResult` carries real counts. */
function describe(result: SyncResult): string {
  const parts: string[] = [];
  if (result.created) parts.push(`${result.created} added`);
  if (result.updated) parts.push(`${result.updated} updated`);
  // Worth naming explicitly: it is the number to sanity-check after a full
  // resync, which is the mode allowed to delete things.
  if (result.deleted) parts.push(`${result.deleted} removed`);
  if (result.pushed) parts.push(`${result.pushed} sent back`);
  if (result.conflicts) parts.push(`${result.conflicts} kept upstream's version`);
  return parts.length ? parts.join(", ") : "nothing changed";
}

export function CalendarsScreen() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const [picking, setPicking] = useState<CalendarAccount | null>(null);
  const [resyncing, setResyncing] = useState<SourceCalendar | null>(null);
  const [note, setNote] = useState<string | null>(null);
  // Captured from the return path before the effect clears the query string.
  const [preferred, setPreferred] = useState("one_way");
  const [failure, setFailure] = useState<unknown>(null);

  const me = useQuery({ queryKey: ["me"], queryFn: () => api.get<Me>("/me") });
  const profiles = useQuery({
    queryKey: ["profiles"],
    queryFn: () => api.get<Profile[]>("/profiles"),
  });
  const providers = useQuery({
    queryKey: ["calendar_providers"],
    queryFn: () =>
      api.get<{ providers: CalendarProvider[]; credentials_encrypted: boolean }>(
        "/calendar_providers"),
  });
  const accounts = useQuery({
    queryKey: ["calendar_accounts"],
    queryFn: () =>
      api.get<{ accounts: CalendarAccount[] }>("/calendar_accounts"),
  });
  const status = useQuery({
    queryKey: ["sync_status"],
    queryFn: () => api.get<SyncStatus>("/sync_status"),
    // The scheduler works in the background, so this screen goes stale on its
    // own. Cheap query, and "last synced 4 minutes ago" is the whole point.
    refetchInterval: 30_000,
  });

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["calendar_accounts"] });
    queryClient.invalidateQueries({ queryKey: ["sync_status"] });
    queryClient.invalidateQueries({ queryKey: ["events"] });
  };

  // The callback redirects back here with the outcome on the query string.
  useEffect(() => {
    const outcome = params.get("calendar_connect");
    if (!outcome) return;
    setNote(CONNECT_MESSAGES[outcome] ?? "Something went wrong connecting.");
    const accountId = Number(params.get("account"));
    setPreferred(params.get("direction") ?? "one_way");
    setParams({}, { replace: true });          // don't re-fire on reload
    invalidate();
    if (outcome === "ok" && accountId) {
      // Straight into the picker: connecting without choosing calendars leaves
      // an account that syncs nothing, which reads as "it didn't work".
      api.get<{ accounts: CalendarAccount[] }>("/calendar_accounts")
        .then(({ accounts: rows }) => {
          const found = rows.find((a) => a.id === accountId);
          if (found) setPicking(found);
        })
        .catch(() => {});
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params]);


  const sync = useMutation({
    mutationFn: async ({ source, full }: { source: SourceCalendar; full: boolean }) => {
      const { result } = await api.post<{ result: SyncResult }>(
        `/source_calendars/${source.id}/sync${full ? "?full=true" : ""}`);
      return { source, result, full };
    },
    onSuccess: ({ source, result, full }) => {
      setNote(`${source.name ?? "Calendar"}: ${describe(result)}` +
              (full ? " (full resync)" : ""));
      setFailure(null);
      invalidate();
    },
    onError: setFailure,
  });

  const sources = status.data?.sources ?? [];
  const rows = accounts.data?.accounts ?? [];
  const byId = new Map((profiles.data ?? []).map((p) => [p.id, p]));

  /**
   * Mirrors `services.calendar_accounts.may_manage`.
   *
   * Stricter than the profile rule: no break-glass override, because the
   * operations behind these buttons spend somebody's credential rather than
   * editing household data.
   */
  const canManage = (account: CalendarAccount | null | undefined) => {
    if (!account) return (me.data?.capabilities ?? []).includes("manage_household");
    return account.manageable;
  };

  const ownerName = (account: CalendarAccount) =>
    byId.get(account.owner_profile_id ?? -1)?.label ?? "someone else";

  return (
    <>
      <PageHead title="Calendars" />

      {note ? <div className="banner">{note}</div> : null}
      <ErrorNote error={failure} />

      {providers.data && !providers.data.credentials_encrypted ? (
        <div className="banner">
          Connecting an account needs <code>SKYLIGHT_SECRET_KEY</code> set, so
          the stored credential can be encrypted. Until then the URL option
          below still works — it stores no credentials.
        </div>
      ) : null}

      {status.data && !status.data.scheduler_enabled ? (
        <div className="banner">
          Background syncing is switched off, so these calendars only update
          when you press Sync.
        </div>
      ) : null}

      {/* ---- connected accounts ---- */}
      {rows.length > 0 ? (
        <>
          <h2 style={{ marginTop: 18 }}>Accounts</h2>
          <div className="stack">
            {rows.map((account) => (
              <div className="card" key={account.id}>
                <div className="row">
                  <div style={{ flex: 1 }}>
                    <h3>
                      {PROVIDER_LABELS[account.provider] ?? account.provider}
                      {account.email ? ` · ${account.email}` : ""}
                    </h3>
                    <div className="sub">
                      {account.calendars === 0
                        ? "No calendars imported yet"
                        : `${account.calendars} calendar${account.calendars === 1 ? "" : "s"} imported`}
                      {" · connected "}{when(account.connected_at)}
                    </div>
                  </div>
                  {canManage(account) ? (
                    <OverflowMenu label={`Manage ${account.email ?? account.provider}`}>
                      {(close) => (
                        <>
                          <MenuItem
                            icon={<CalendarIcon width={18} height={18} />}
                            onClick={() => { close(); setPicking(account); }}
                          >
                            Choose calendars
                          </MenuItem>
                          <MenuItem
                            icon={<TrashIcon width={18} height={18} />}
                            danger
                            onClick={() => {
                              close();
                              if (!window.confirm(
                                `Disconnect ${account.email ?? account.provider}? ` +
                                `The calendars it imports, and their events, ` +
                                `are removed from Skylight. Nothing is deleted ` +
                                `from ${PROVIDER_LABELS[account.provider] ?? "the provider"}.`
                              )) return;
                              api.del(`/calendar_accounts/${account.id}`)
                                .then(() => { setNote("Account disconnected."); invalidate(); })
                                .catch(setFailure);
                            }}
                          >
                            Disconnect
                          </MenuItem>
                        </>
                      )}
                    </OverflowMenu>
                  ) : null}
                </div>

                {account.needs_reauth ? (
                  <div className="banner" style={{ marginTop: 12 }}>
                    {account.last_error ??
                      "This account needs to be connected again."}
                    {canManage(account) ? (
                      <div className="actions" style={{ marginTop: 10 }}>
                        <button
                          className="btn primary"
                          onClick={() => navigate(`/calendars/new/${account.provider}`)}
                        >
                          Reconnect
                        </button>
                      </div>
                    ) : (
                      <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
                        Only {ownerName(account)} can reconnect it.
                      </div>
                    )}
                  </div>
                ) : null}

                {!canManage(account) ? (
                  <div className="faint" style={{ fontSize: 13, marginTop: 10 }}>
                    Connected by {ownerName(account)}. Its events show on the
                    family calendar, but only they can change it.
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        </>
      ) : null}

      {/* ---- the calendars themselves ---- */}
      <h2 style={{ marginTop: 22 }}>Calendars</h2>
      {sources.length === 0 ? (
        <EmptyState
          emoji="🗓️"
          action={
            <button className="btn primary"
                    onClick={() => navigate("/calendars/new")}>
              Sync New Calendar
            </button>
          }
        >
          Nothing synced yet. Connect Google, or paste a calendar's published
          address.
        </EmptyState>
      ) : (
        <div className="stack">
          {sources.map((source) => (
            <SourceCard
              key={source.id}
              source={source}
              profile={byId.get(source.category_id ?? -1)}
              profiles={profiles.data ?? []}
              manageable={
                source.account
                  ? (rows.find((a) => a.id === source.account?.id)?.manageable ?? false)
                  : (me.data?.capabilities ?? []).includes("manage_household")
              }
              busy={sync.isPending}
              onSync={(full) => sync.mutate({ source, full })}
              onAskResync={() => setResyncing(source)}
              onChanged={invalidate}
              onError={setFailure}
            />
          ))}
        </div>
      )}

      <div className="bottom-action">
        <button className="btn primary" onClick={() => navigate("/calendars/new")}>
          Sync New Calendar
        </button>
      </div>

      {picking ? (
        <CalendarPicker
          account={picking}
          profiles={profiles.data ?? []}
          defaultDirection={preferred}
          onClose={() => setPicking(null)}
          onDone={(count) => {
            setPicking(null);
            setNote(`Importing ${count} calendar${count === 1 ? "" : "s"}. ` +
                    `The first sync runs in the background.`);
            invalidate();
          }}
        />
      ) : null}

      {resyncing ? (
        <Dialog title="Resync from scratch?" onClose={() => setResyncing(null)}>
          <p>
            <strong>{resyncing.name}</strong> will be re-read in full rather
            than asking for what changed. Every event is rewritten, and anything
            deleted upstream while we were not looking is removed here.
          </p>
          <p className="faint" style={{ fontSize: 13 }}>
            Worth doing when a calendar looks wrong. The everyday Sync only
            applies changes the provider reports, so it cannot repair a calendar
            that has drifted.
          </p>
          <div className="actions">
            <button className="btn" onClick={() => setResyncing(null)}>Cancel</button>
            <button
              className="btn primary"
              onClick={() => {
                sync.mutate({ source: resyncing, full: true });
                setResyncing(null);
              }}
            >
              Resync
            </button>
          </div>
        </Dialog>
      ) : null}
    </>
  );
}

function SourceCard({
  source, profile, profiles, manageable, busy,
  onSync, onAskResync, onChanged, onError,
}: {
  source: ScheduledSource;
  profile?: Profile;
  profiles: Profile[];
  manageable: boolean;
  busy: boolean;
  onSync: (full: boolean) => void;
  onAskResync: () => void;
  onChanged: () => void;
  onError: (error: unknown) => void;
}) {
  const colour = source.color ?? profile?.color ?? "#6E9BE0";
  const failing = source.consecutive_failures > 0;

  const patch = (body: Record<string, unknown>) =>
    api.patch<SourceCalendar>(`/source_calendars/${source.id}`, body)
      .then(onChanged)
      .catch(onError);

  return (
    <div className="card" style={{ borderLeft: `4px solid ${colour}` }}>
      <div className="row">
        <div style={{ flex: 1 }}>
          <h3>{source.name ?? source.url ?? "Calendar"}</h3>
          <div className="sub">
            {source.events} event{source.events === 1 ? "" : "s"}
            {source.account_email ? ` · ${source.account_email}` : ""}
            {source.direction === "two_way" ? " · two-way" : ""}
            {source.pending_writes
              ? ` · ${source.pending_writes} change${source.pending_writes === 1 ? "" : "s"} waiting to send`
              : ""}
          </div>
          <div className="sub">
            Last synced {when(source.last_synced_at)}
            {source.next_run_at ? ` · next ${when(source.next_run_at)}` : ""}
          </div>
        </div>
        {profile ? (
          <span className="chip" style={{ background: tint(profile.color, 0.25) }}>
            <Avatar profile={profile} size={20} /> {profile.label}
          </span>
        ) : null}
      </div>

      {/* A failure is shown with what it was, and how long it has been going —
          "a calendar that has been failing for two days should say so, not
          just look empty." */}
      {failing ? (
        <div className="banner" style={{ marginTop: 10 }}>
          Failing since {when(source.last_attempt_at)} —{" "}
          {source.consecutive_failures} attempt
          {source.consecutive_failures === 1 ? "" : "s"}.
          {source.last_error ? <div>{source.last_error}</div> : null}
        </div>
      ) : null}

      <div className="actions" style={{ marginTop: 12 }}>
        <button className="btn" disabled={busy} onClick={() => onSync(false)}>
          Sync now
        </button>
        {manageable ? (
          <OverflowMenu label={`Options for ${source.name ?? "calendar"}`}>
            {(close) => (
              <>
                {/* Only offered where it differs from Sync now: with no cursor
                    yet, every sync is already a full one. */}
                {source.incremental ? (
                  <MenuItem icon={<RepeatIcon width={18} height={18} />}
                            onClick={() => { close(); onAskResync(); }}>
                    Resync from scratch
                  </MenuItem>
                ) : null}
                <MenuItem
                  icon={<SettingsIcon width={18} height={18} />}
                  onClick={() => { close(); patch({ enabled: !source.enabled }); }}
                >
                  {source.enabled ? "Pause syncing" : "Resume syncing"}
                </MenuItem>
                {source.direction === "two_way" ? (
                  <MenuItem
                    icon={<PencilIcon width={18} height={18} />}
                    onClick={() => {
                      close();
                      patch({ default_for_new_events: !source.default_for_new_events });
                    }}
                  >
                    {source.default_for_new_events
                      ? "Stop putting new events here"
                      : "Put new events here"}
                  </MenuItem>
                ) : null}
                <MenuItem
                  icon={<TrashIcon width={18} height={18} />}
                  danger
                  onClick={() => {
                    close();
                    if (!window.confirm(
                      `Stop importing ${source.name}? Its ${source.events} ` +
                      `event${source.events === 1 ? "" : "s"} are removed from ` +
                      `Skylight. Nothing is deleted from the original calendar.`
                    )) return;
                    api.del(`/source_calendars/${source.id}`)
                      .then(onChanged).catch(onError);
                  }}
                >
                  Stop importing
                </MenuItem>
              </>
            )}
          </OverflowMenu>
        ) : null}

        {manageable ? (
          <select
            aria-label={`Profile for ${source.name}`}
            value={source.category_id ?? ""}
            onChange={(e) =>
              patch({ category_id: e.target.value ? Number(e.target.value) : null })}
          >
            <option value="">No profile</option>
            {profiles.map((p) => (
              <option key={p.id} value={p.id}>{p.label}</option>
            ))}
          </select>
        ) : null}

        {/* Per-source interval. The column and the fallback have existed since
            #56 — `source.sync_interval_minutes or settings.sync_interval_minutes`
            in the scheduler — with nothing to set it from, which is why #114
            turned out to need UI rather than a household column. */}
        {manageable ? (
          <select
            aria-label={`Sync interval for ${source.name}`}
            value={source.sync_interval_minutes ?? ""}
            onChange={(e) =>
              patch({ sync_interval_minutes:
                        e.target.value ? Number(e.target.value) : null })}
          >
            <option value="">Default interval</option>
            <option value="5">Every 5 min</option>
            <option value="15">Every 15 min</option>
            <option value="60">Hourly</option>
            <option value="360">Every 6 hours</option>
            <option value="1440">Daily</option>
          </select>
        ) : null}
      </div>
    </div>
  );
}

function CalendarPicker({ account, profiles, defaultDirection, onClose, onDone }: {
  account: CalendarAccount;
  profiles: Profile[];
  defaultDirection: string;
  onClose: () => void;
  onDone: (count: number) => void;
}) {
  const [chosen, setChosen] = useState<Record<string, {
    category_id: number | null; direction: string;
  }>>({});

  const calendars = useQuery({
    queryKey: ["remote_calendars", account.id],
    queryFn: () => api.get<{ calendars: RemoteCalendar[] }>(
      `/calendar_accounts/${account.id}/calendars`),
  });

  const save = useMutation({
    mutationFn: async () => {
      const picks = Object.entries(chosen).map(([remote_id, settings]) => ({
        remote_id, ...settings,
      }));
      await api.post(`/calendar_accounts/${account.id}/calendars`,
                     { calendars: picks });
      return picks.length;
    },
    onSuccess: onDone,
  });

  const rows = calendars.data?.calendars ?? [];

  return (
    <Dialog title={`Calendars in ${account.email ?? account.provider}`}
            onClose={onClose}>
      {calendars.isLoading ? <div className="muted">Loading…</div> : null}
      <ErrorNote error={calendars.error} />

      {rows.length > 0 ? (
        <p className="faint" style={{ fontSize: 13 }}>
          Pick the ones that belong on the family calendar. Giving each a
          profile is what colours its events on the panel.
        </p>
      ) : null}

      <div className="rowlist">
        {rows.map((calendar) => {
          const picked = chosen[calendar.remote_id];
          const toggle = () =>
            setChosen((current) => {
              const next = { ...current };
              if (next[calendar.remote_id]) {
                delete next[calendar.remote_id];
              } else {
                next[calendar.remote_id] = {
                  category_id: null,
                  // Whatever they chose before authorising — downgraded where
                  // the calendar cannot actually be written to, because the
                  // server refuses that and a checkbox that 422s is worse than
                  // one that was never offered.
                  direction: calendar.can_write ? defaultDirection : "one_way",
                };
              }
              return next;
            });

          return (
            <div key={calendar.remote_id}
                 className={`optionrow${picked ? " on" : ""}`}
                 style={{ flexDirection: "column", alignItems: "stretch" }}>
              <label style={{ display: "flex", alignItems: "center", gap: 10,
                              cursor: calendar.imported ? "default" : "pointer" }}>
                <input
                  type="checkbox"
                  checked={Boolean(picked)}
                  disabled={calendar.imported}
                  onChange={toggle}
                />
                <span
                  aria-hidden="true"
                  style={{
                    width: 10, height: 10, borderRadius: "50%", flex: "none",
                    background: calendar.color ?? "#6E9BE0",
                  }}
                />
                <span className="grow">
                  {calendar.name}{calendar.primary ? " (main)" : ""}
                  {calendar.imported ? (
                    <div className="sub">Already imported</div>
                  ) : !calendar.can_write ? (
                    <div className="sub">Read-only ({calendar.access_role})</div>
                  ) : null}
                </span>
              </label>

              {picked ? (
                <div className="actions"
                     style={{ marginTop: 10, justifyContent: "flex-start",
                              flexWrap: "wrap", alignItems: "center" }}>
                  <select
                    aria-label={`Profile for ${calendar.name}`}
                    style={{ width: "auto" }}
                    value={picked.category_id ?? ""}
                    onChange={(e) =>
                      setChosen((current) => ({
                        ...current,
                        [calendar.remote_id]: {
                          ...picked,
                          category_id: e.target.value ? Number(e.target.value) : null,
                        },
                      }))}
                  >
                    <option value="">No profile</option>
                    {profiles.map((profile) => (
                      <option key={profile.id} value={profile.id}>
                        {profile.label}
                      </option>
                    ))}
                  </select>

                  {/* Only where the account can actually write to this calendar.
                      Offering it on a read-only one would promise an edit that
                      silently never arrives. */}
                  {calendar.can_write ? (
                    <label style={{ display: "flex", alignItems: "center",
                                    gap: 6, fontSize: 13 }}>
                      <input
                        type="checkbox"
                        checked={picked.direction === "two_way"}
                        onChange={(e) =>
                          setChosen((current) => ({
                            ...current,
                            [calendar.remote_id]: {
                              ...picked,
                              direction: e.target.checked ? "two_way" : "one_way",
                            },
                          }))}
                      />
                      Send changes back
                    </label>
                  ) : null}
                </div>
              ) : null}
            </div>
          );
        })}
      </div>

      {Object.values(chosen).some((c) => c.direction === "two_way") ? (
        <div className="faint" style={{ fontSize: 13, marginTop: 10 }}>
          Sending changes back means editing an event here edits it in{" "}
          {PROVIDER_LABELS[account.provider] ?? account.provider} — and deleting
          one deletes it there too.
        </div>
      ) : null}

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button
          className="btn primary"
          disabled={Object.keys(chosen).length === 0 || save.isPending}
          onClick={() => save.mutate()}
        >
          Import {Object.keys(chosen).length || ""}
        </button>
      </div>
    </Dialog>
  );
}
