/*
 * Settings — the household, its devices, and whether the thing is healthy.
 *
 * Four sections, and the ordering is deliberate: the timezone is first because
 * it is the setting most likely to be wrong and the one with the least visible
 * symptom. Chore rollover, countdowns and calendar expansion all derive "today"
 * from it, so a wrong zone does not look wrong — it just puts things on the
 * wrong day (#38, #68). Until now it could only be changed in the database.
 *
 * Device pairing and rename live in the device shade on the hub and are not
 * repeated here.
 */
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  ApiError, api,
  type Album, type Frame, type Household,
} from "../api";
import { Dialog, ErrorNote, PageHead } from "../components/ui";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import { ModelSettings } from "../components/ModelSettings";
import { InboundSenders } from "../components/InboundSenders";
import { MailboxSettings } from "../components/MailboxSettings";

/** Every zone the browser knows, for the picker. */
function zones(): string[] {
  const withValues = Intl as unknown as {
    supportedValuesOf?: (key: string) => string[];
  };
  try {
    return withValues.supportedValuesOf?.("timeZone") ?? [];
  } catch {
    return [];
  }
}

interface RefreshHealth {
  transport: string;
  mqtt_host: string | null;
  last_success: string | null;
  last_failure_at: string | null;
  last_failure: string | null;
  configured: boolean;
}

interface StatusReport {
  id: number;
  frame_id: number | null;
  created_at: string | null;
  payload: Record<string, unknown>;
}

/**
 * Old enough to be worth pointing at.
 *
 * A day is comfortably longer than any sleep schedule the panel runs, so
 * anything past it is either off or a binding nothing is using — which is the
 * distinction the list exists to make (#80).
 */
function stale(iso: string | null): boolean {
  if (!iso) return true;
  return Date.now() - new Date(iso).getTime() > 24 * 60 * 60 * 1000;
}

function ago(iso: string | null): string {
  if (!iso) return "never";
  const then = new Date(iso).getTime();
  const mins = Math.round((Date.now() - then) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins} min ago`;
  const hours = Math.round(mins / 60);
  if (hours < 48) return `${hours} h ago`;
  return `${Math.round(hours / 24)} days ago`;
}

export function SettingsScreen() {
  const queryClient = useQueryClient();

  const household = useQuery({
    queryKey: ["household"], queryFn: () => api.get<Household>("/household"),
  });
  const frames = useQuery({
    queryKey: ["frames"], queryFn: () => api.get<Frame[]>("/frames"),
  });
  const health = useQuery({
    queryKey: ["refreshHealth"],
    queryFn: () => api.get<RefreshHealth>("/admin/refresh"),
  });
  const albums = useQuery({
    queryKey: ["albums"], queryFn: () => api.get<Album[]>("/albums"),
  });
  const reports = useQuery({
    queryKey: ["statusReports"],
    queryFn: () => api.get<{ reports: StatusReport[] }>(
      "/status_reports?limit=20"),
  });

  const mayManage = (household.data?.capabilities ?? []).includes(
    "manage_household");

  return (
    <>
      <PageHead title="Settings" />
      <ErrorNote error={household.error ?? frames.error} />

      <div className="stack" style={{ gap: 22 }}>
        <HouseholdSection household={household.data} disabled={!mayManage}
                          onSaved={() => queryClient.invalidateQueries(
                            { queryKey: ["household"] })} />

        {/* Which model runs which feature (#14). Household-level, so it sits
            with the household card rather than per-device. */}
        {mayManage ? <ModelSettings /> : null}

        {/* Who may email documents in (#138). Sits beside the model card
            because the two together are what make Magic Import usable. */}
        {/* The mailbox itself (#148), above the allowlist that guards it —
            there is no point allowing senders for a mailbox that is not set up. */}
        {mayManage ? <MailboxSettings /> : null}

        {mayManage ? <InboundSenders /> : null}

        {(frames.data ?? []).map((frame) => (
          <DeviceSection
            key={frame.id}
            frame={frame}
            disabled={!mayManage}
            report={(reports.data?.reports ?? [])
              .find((r) => r.frame_id === frame.id)}
            albums={albums.data ?? []}
            onSaved={() => queryClient.invalidateQueries({ queryKey: ["frames"] })}
          />
        ))}

        <PanelRightsSection household={household.data} disabled={!mayManage}
                            onSaved={() => queryClient.invalidateQueries(
                              { queryKey: ["household"] })} />

        <HealthSection health={health.data} mayManage={mayManage}
                       onRan={() => queryClient.invalidateQueries(
                         { queryKey: ["refreshHealth"] })} />
      </div>
    </>
  );
}

// ---------------------------------------------------------------------------

function HouseholdSection({ household, disabled, onSaved }: {
  household?: Household; disabled: boolean; onSaved: () => void;
}) {
  const [name, setName] = useState("");
  const [timezone, setTimezone] = useState("");
  const [saved, setSaved] = useState(false);

  // Seeded from the server once it answers, not held in a controlled input from
  // the start: an empty box while the request is in flight looks like a
  // household with no name.
  useEffect(() => {
    if (household) {
      setName(household.name);
      setTimezone(household.timezone ?? "");
    }
  }, [household]);

  const save = useMutation({
    mutationFn: () => api.patch<Household>("/household", {
      name: name.trim(), timezone: timezone.trim(),
    }),
    onSuccess: () => { setSaved(true); onSaved(); },
  });

  const dirty = household
    && (name !== household.name || timezone !== (household.timezone ?? ""));

  return (
    <section className="card">
      <h3>Household</h3>

      <div className="field" style={{ marginTop: 12 }}>
        <label htmlFor="hh-name">Name</label>
        <input id="hh-name" value={name} disabled={disabled}
               onChange={(e) => { setName(e.target.value); setSaved(false); }} />
      </div>

      <div className="field">
        <label htmlFor="hh-tz">Timezone</label>
        <input id="hh-tz" list="zones" value={timezone} disabled={disabled}
               onChange={(e) => { setTimezone(e.target.value); setSaved(false); }} />
        <datalist id="zones">
          {zones().map((z) => <option key={z} value={z} />)}
        </datalist>
        <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
          Decides what "today" means for chores, countdowns and the calendar —
          not just how times are displayed.
        </div>
      </div>

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError
            ? save.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        {saved && !dirty ? <span className="faint">Saved</span> : null}
        <button className="btn primary"
                disabled={disabled || !dirty || save.isPending}
                onClick={() => save.mutate()}>
          {save.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------

/** The frame settings worth exposing here; the rest are the device's own. */
const CALENDAR_TOGGLES = [
  { key: "shade_weekends", label: "Shade weekends" },
  { key: "dim_past_events", label: "Dim past events" },
  { key: "color_code_multi_profile_events", label: "Colour-code shared events" },
] as const;

const PHOTO_TOGGLES = [
  { key: "show_caption", label: "Show captions" },
  { key: "show_heart", label: "Show the heart button" },
  { key: "blur_effect", label: "Blur the background" },
  { key: "side_by_side", label: "Two photos side by side" },
] as const;

// `show_countdowns` is deliberately absent: it is a string on the device
// ("always" is the default) and the rest of its values are the client's, not
// ours to invent a picker for.

function DeviceSection({ frame, report, albums, disabled, onSaved }: {
  frame: Frame; report?: StatusReport; albums: Album[];
  disabled: boolean; onSaved: () => void;
}) {
  const [draft, setDraft] = useState<Record<string, unknown>>({});
  const [removing, setRemoving] = useState(false);
  const patch = useMutation({
    mutationFn: (change: Record<string, unknown>) =>
      api.patch<Frame>(`/frames/${frame.id}`, change),
    onSuccess: () => { setDraft({}); onSaved(); },
  });

  const value = <K extends string>(key: K, fallback: unknown) =>
    key in draft ? draft[key] : fallback;

  const uptime = report?.payload?.uptime;
  const disk = report?.payload?.disk_free ?? report?.payload?.free_space;

  return (
    <section className="card">
      <div className="row" style={{ background: "transparent", padding: 0 }}>
        <div className="grow">
          <h3>{frame.name}</h3>
          <div className={`sub device-seen${stale(frame.last_seen_at) ? " stale" : ""}`}>
            Last seen {ago(frame.last_seen_at)}
            {uptime != null ? ` · up ${String(uptime)}` : ""}
            {disk != null ? ` · ${String(disk)} free` : ""}
          </div>
        </div>
        <OverflowMenu label={`Actions for ${frame.name}`}>
          {(close) => (
            <MenuItem icon={null} danger
                      onClick={() => { close(); setRemoving(true); }}>
              Remove device…
            </MenuItem>
          )}
        </OverflowMenu>
      </div>

      {removing ? (
        <RemoveDeviceDialog frame={frame} onClose={() => setRemoving(false)}
                            onRemoved={() => { setRemoving(false); onSaved(); }} />
      ) : null}

      <div className="field" style={{ marginTop: 14 }}>
        <label htmlFor={`b-${frame.id}`}>
          Brightness {String(value("brightness", frame.brightness) ?? "")}
        </label>
        <input
          id={`b-${frame.id}`}
          type="range" min={0} max={255} disabled={disabled}
          value={Number(value("brightness", frame.brightness) ?? 128)}
          onChange={(e) => setDraft({ ...draft, brightness: Number(e.target.value) })}
        />
      </div>

      <div className="stack" style={{ gap: 8 }}>
        {CALENDAR_TOGGLES.map((toggle) => (
          <label key={toggle.key}
                 style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <input
              type="checkbox" disabled={disabled}
              checked={Boolean(value(toggle.key, frame[toggle.key]))}
              onChange={(e) =>
                setDraft({ ...draft, [toggle.key]: e.target.checked })}
            />
            <span>{toggle.label}</span>
          </label>
        ))}
      </div>

      <div className="field" style={{ marginTop: 12 }}>
        <label htmlFor={`d-${frame.id}`}>Days shown on the schedule</label>
        <input id={`d-${frame.id}`} type="number" min={1} max={14}
               disabled={disabled}
               value={Number(value("schedule_view_days", frame.schedule_view_days))}
               onChange={(e) => setDraft({ ...draft,
                                           schedule_view_days: Number(e.target.value) })} />
      </div>

      <h4 className="detail-label" style={{ marginTop: 16 }}>Photos</h4>

      <div className="field">
        <label htmlFor={`alb-${frame.id}`}>Album shown</label>
        <select id={`alb-${frame.id}`} disabled={disabled}
                value={String(value("current_album_id", frame.current_album_id) ?? "")}
                onChange={(e) => setDraft({ ...draft,
                  current_album_id: e.target.value ? Number(e.target.value) : null })}>
          <option value="">All photos</option>
          {albums.map((a) => (
            <option key={a.id} value={a.id}>{a.title}</option>
          ))}
        </select>
      </div>

      <div className="field">
        <label htmlFor={`ss-${frame.id}`}>
          Seconds per photo {String(value("slideshow_speed", frame.slideshow_speed))}
        </label>
        <input id={`ss-${frame.id}`} type="range" min={3} max={120}
               disabled={disabled}
               value={Number(value("slideshow_speed", frame.slideshow_speed))}
               onChange={(e) => setDraft({ ...draft,
                                           slideshow_speed: Number(e.target.value) })} />
      </div>

      <div className="stack" style={{ gap: 8 }}>
        {PHOTO_TOGGLES.map((toggle) => (
          <label key={toggle.key}
                 style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <input type="checkbox" disabled={disabled}
                   checked={Boolean(value(toggle.key, frame[toggle.key]))}
                   onChange={(e) =>
                     setDraft({ ...draft, [toggle.key]: e.target.checked })} />
            <span>{toggle.label}</span>
          </label>
        ))}
      </div>

      <h4 className="detail-label" style={{ marginTop: 16 }}>Sleep and night</h4>

      <label style={{ display: "flex", alignItems: "center", gap: 10 }}>
        <input type="checkbox" disabled={disabled}
               checked={Boolean(value("sleep_mode_on", frame.sleep_mode_on))}
               onChange={(e) =>
                 setDraft({ ...draft, sleep_mode_on: e.target.checked })} />
        <span>Sleep on a schedule</span>
      </label>

      <div className="row" style={{ background: "transparent", padding: 0,
                                    gap: 12, marginTop: 12 }}>
        <div className="field grow">
          <label htmlFor={`s-${frame.id}`}>Sleeps at</label>
          <input id={`s-${frame.id}`} type="time" disabled={disabled}
                 value={String(value("sleeps_at", frame.sleeps_at) ?? "")}
                 onChange={(e) =>
                   setDraft({ ...draft, sleeps_at: e.target.value })} />
        </div>
        <div className="field grow">
          <label htmlFor={`w-${frame.id}`}>Wakes at</label>
          <input id={`w-${frame.id}`} type="time" disabled={disabled}
                 value={String(value("wakes_at", frame.wakes_at) ?? "")}
                 onChange={(e) =>
                   setDraft({ ...draft, wakes_at: e.target.value })} />
        </div>
      </div>

      <label style={{ display: "flex", alignItems: "center", gap: 10 }}>
        <input type="checkbox" disabled={disabled}
               checked={Boolean(value("start_sound", frame.start_sound))}
               onChange={(e) =>
                 setDraft({ ...draft, start_sound: e.target.checked })} />
        <span>Play a sound when it wakes</span>
      </label>

      <div className="field" style={{ marginTop: 10 }}>
        <label htmlFor={`sv-${frame.id}`}>
          Sleep sound volume{" "}
          {String(value("sleep_sound_volume", frame.sleep_sound_volume))}
        </label>
        <input id={`sv-${frame.id}`} type="range" min={0} max={100}
               disabled={disabled}
               value={Number(value("sleep_sound_volume", frame.sleep_sound_volume))}
               onChange={(e) => setDraft({ ...draft,
                                           sleep_sound_volume: Number(e.target.value) })} />
      </div>

      <label style={{ display: "flex", alignItems: "center", gap: 10 }}>
        <input type="checkbox" disabled={disabled}
               checked={Boolean(value("nightlight", frame.nightlight))}
               onChange={(e) =>
                 setDraft({ ...draft, nightlight: e.target.checked })} />
        <span>Nightlight</span>
      </label>

      <div className="field" style={{ marginTop: 10 }}>
        <label htmlFor={`nb-${frame.id}`}>
          Nightlight brightness{" "}
          {String(value("nightlight_brightness", frame.nightlight_brightness))}
        </label>
        <input id={`nb-${frame.id}`} type="range" min={0} max={100}
               disabled={disabled}
               value={Number(value("nightlight_brightness",
                                   frame.nightlight_brightness))}
               onChange={(e) => setDraft({ ...draft,
                 nightlight_brightness: Number(e.target.value) })} />
      </div>

      <div className="field">
        <label htmlFor={`ws-${frame.id}`}>Week starts on</label>
        <select id={`ws-${frame.id}`} disabled={disabled}
                value={String(value("start_week_on", frame.start_week_on))}
                onChange={(e) =>
                  setDraft({ ...draft, start_week_on: e.target.value })}>
          <option value="sunday">Sunday</option>
          <option value="monday">Monday</option>
        </select>
      </div>

      {patch.error ? (
        <div className="banner">
          {patch.error instanceof ApiError
            ? patch.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn primary"
                disabled={disabled || !Object.keys(draft).length || patch.isPending}
                onClick={() => patch.mutate(draft)}>
          {patch.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------

/**
 * What the wall panel may do with rewards (#114).
 *
 * Granting is confirmed, revoking is not. Turning `adjust_points` on lets
 * anyone standing at the panel mint or destroy stars outright — which is the
 * reason the setting exists and defaults off — so the dialog says what it
 * allows rather than asking "are you sure?". Turning it back off needs no
 * ceremony; the safe direction should not be made tedious.
 */
function PanelRightsSection({ household, disabled, onSaved }: {
  household?: Household; disabled: boolean; onSaved: () => void;
}) {
  const [confirming, setConfirming] = useState<null | {
    key: "device_can_edit_rewards" | "device_can_adjust_points";
    warning: string;
  }>(null);

  const save = useMutation({
    mutationFn: (change: Record<string, boolean>) =>
      api.patch<Household>("/household", change),
    onSuccess: () => { setConfirming(null); onSaved(); },
  });

  const RIGHTS = [
    {
      key: "device_can_edit_rewards" as const,
      label: "Create and edit rewards",
      warning: "Anyone at the panel will be able to add rewards and set what "
             + "they cost.",
    },
    {
      key: "device_can_adjust_points" as const,
      label: "Adjust star balances",
      warning: "Anyone at the panel will be able to add or remove stars from "
             + "any profile, without earning them.",
    },
  ];

  return (
    <section className="card">
      <h3>What the panel may do</h3>
      <div className="sub" style={{ marginTop: 6 }}>
        Rewards are normally authored here rather than at the wall, so a child
        standing at the panel cannot invent "one hour of TV, 1 star".
      </div>

      <div className="stack" style={{ gap: 10, marginTop: 12 }}>
        {RIGHTS.map((right) => {
          const on = Boolean(household?.[right.key]);
          return (
            <label key={right.key}
                   style={{ display: "flex", alignItems: "center", gap: 10 }}>
              <input
                type="checkbox" disabled={disabled || save.isPending} checked={on}
                onChange={() => on
                  ? save.mutate({ [right.key]: false })
                  : setConfirming({ key: right.key, warning: right.warning })}
              />
              <span>{right.label}</span>
            </label>
          );
        })}
      </div>

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not save."}
        </div>
      ) : null}

      {confirming ? (
        <Dialog title="Allow this at the panel?"
                onClose={() => setConfirming(null)}>
          <p className="muted" style={{ marginTop: 0 }}>{confirming.warning}</p>
          <div className="actions">
            <button className="btn" onClick={() => setConfirming(null)}>
              Cancel
            </button>
            <button className="btn primary" disabled={save.isPending}
                    onClick={() => save.mutate({ [confirming.key]: true })}>
              {save.isPending ? "Allowing…" : "Allow"}
            </button>
          </div>
        </Dialog>
      ) : null}
    </section>
  );
}

// ---------------------------------------------------------------------------

function HealthSection({ health, mayManage, onRan }: {
  health?: RefreshHealth; mayManage: boolean; onRan: () => void;
}) {
  const run = useMutation({
    mutationFn: () => api.post<{ delivered: boolean }>("/admin/refresh"),
    onSuccess: onRan,
  });

  // The number this panel exists for. A transport that has died shows up
  // nowhere else — the only symptom is a panel quietly showing stale data,
  // which is how it went unnoticed twice (#65).
  const stale = health?.last_success
    ? Date.now() - new Date(health.last_success).getTime() > 6 * 3600 * 1000
    : true;

  return (
    <section className="card">
      <h3>Device updates</h3>
      <div className="stack" style={{ gap: 6, marginTop: 10 }}>
        <div className="sub">
          Transport: {health?.configured ? health.transport : "not configured"}
          {health?.mqtt_host ? ` · ${health.mqtt_host}` : ""}
        </div>
        <div className="sub" style={stale ? { color: "var(--now)" } : undefined}>
          Last delivered {ago(health?.last_success ?? null)}
          {stale ? " — nothing recent, so the panel may be showing stale data"
                 : ""}
        </div>
        {health?.last_failure ? (
          <div className="sub">
            Last failure {ago(health.last_failure_at)}: {health.last_failure}
          </div>
        ) : null}
      </div>

      {run.data ? (
        <div className="banner">
          {run.data.delivered
            ? "Sent."
            : "Nothing was sent — no transport is configured."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" disabled={!mayManage || run.isPending}
                onClick={() => run.mutate()}>
          {run.isPending ? "Sending…" : "Send an update now"}
        </button>
      </div>
    </section>
  );
}


/**
 * Removing a device, including the refusal.
 *
 * The server declines to delete a frame that still holds a live sign-in, and
 * names the device in the message. That refusal is the useful part — it is the
 * difference between clearing a dead binding and unbinding the panel on the
 * wall — so it is shown as written rather than flattened into "could not
 * delete", and forcing is a second, deliberate click (#80).
 */
function RemoveDeviceDialog({ frame, onClose, onRemoved }: {
  frame: Frame; onClose: () => void; onRemoved: () => void;
}) {
  const [refusal, setRefusal] = useState<string | null>(null);

  const remove = useMutation({
    mutationFn: (force: boolean) =>
      api.del(`/frames/${frame.id}${force ? "?force=true" : ""}`),
    onSuccess: onRemoved,
    onError: (error) => {
      if (error instanceof ApiError && error.status === 409) {
        setRefusal(error.message);
      }
    },
  });

  return (
    <Dialog title={`Remove ${frame.name}?`} onClose={onClose}>
      {refusal ? (
        <div className="banner">{refusal}</div>
      ) : (
        <p className="faint">
          This deletes the device and its history. It does not affect anything
          on the calendar, the lists or the photos.
        </p>
      )}

      {remove.error && !refusal ? (
        <div className="banner">
          {remove.error instanceof ApiError
            ? remove.error.message : "Could not remove the device."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        {refusal ? (
          <button className="btn danger" disabled={remove.isPending}
                  onClick={() => remove.mutate(true)}>
            Remove anyway
          </button>
        ) : (
          <button className="btn danger" disabled={remove.isPending}
                  onClick={() => remove.mutate(false)}>
            {remove.isPending ? "Removing…" : "Remove"}
          </button>
        )}
      </div>
    </Dialog>
  );
}
