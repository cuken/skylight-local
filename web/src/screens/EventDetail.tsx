/*
 * One event, as a page — matching the real app, which navigates rather than
 * opening a modal.
 *
 * The route id is the occurrence id (`<masterId>-<epochSeconds>`), so the page
 * can show *this Monday's* time while still loading the series it belongs to.
 * That also means a deep link survives a reload with nothing in memory.
 */
import { useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, api, type CalendarEvent, type Profile } from "../api";
import { describeRecurrence } from "../recurrence";
import { Avatar, Dialog, ErrorNote } from "../components/ui";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import {
  CalendarIcon, ChevronLeft, PencilIcon, ProfilesIcon, RepeatIcon, TrashIcon,
} from "../components/icons";

/** `12-1785729600` -> [12, Date]. */
function parseInstanceId(raw: string | undefined): [number, Date | null] {
  if (!raw) return [NaN, null];
  const split = raw.lastIndexOf("-");
  if (split <= 0) return [Number(raw), null];
  const master = Number(raw.slice(0, split));
  const epoch = Number(raw.slice(split + 1));
  return [master, Number.isFinite(epoch) ? new Date(epoch * 1000) : null];
}

export function EventDetailScreen() {
  const { instanceId } = useParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState(false);

  const [eventId, occurrence] = parseInstanceId(instanceId);

  const event = useQuery({
    queryKey: ["event", eventId],
    queryFn: () => api.get<CalendarEvent>(`/calendar_events/${eventId}`),
    enabled: Number.isFinite(eventId),
  });
  const profiles = useQuery({
    queryKey: ["profiles"], queryFn: () => api.get<Profile[]>("/profiles"),
  });

  const countdown = useMutation({
    mutationFn: (on: boolean) =>
      api.post(`/calendar_events/${instanceId}/countdown`,
               { countdown_enabled: on }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["event", eventId] });
      queryClient.invalidateQueries({ queryKey: ["countdowns"] });
    },
  });

  const remove = useMutation({
    /*
     * Scope matters here the way it does for an edit. `single` on a recurring
     * event is an EXDATE — the series keeps its other dates — and `following`
     * truncates it rather than deleting what already happened.
     */
    mutationFn: (scope: "single" | "all" | "following") =>
      api.del(`/calendar_events/${scope === "all" ? eventId : instanceId}`
              + `?apply_to=${scope}`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["events"] });
      navigate("/calendar");
    },
  });

  if (event.error) {
    return (
      <>
        <div className="page-head">
          <button className="back" aria-label="Back"
                  onClick={() => navigate("/calendar")}>
            <ChevronLeft width={20} height={20} />
          </button>
          <h1>Event</h1>
        </div>
        <ErrorNote error={event.error} />
      </>
    );
  }

  const data = event.data;
  // Fall back to the series start when the id carried no occurrence.
  const start = occurrence ?? (data ? new Date(data.starts_at) : null);
  const end = data && start && data.duration_seconds
    ? new Date(start.getTime() + data.duration_seconds * 1000)
    : null;

  const clock = (value: Date) =>
    value.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });

  const when = !start ? "" : data?.all_day
    ? start.toLocaleDateString(undefined,
        { weekday: "long", month: "short", day: "numeric", timeZone: "UTC" })
    : `${start.toLocaleDateString(undefined,
        { weekday: "long", month: "short", day: "numeric" })}, ${clock(start)}`
      + (end ? ` — ${clock(end)}` : "");

  const repeats = describeRecurrence(data?.rrule);
  const attendees = (profiles.data ?? [])
    .filter((p) => data?.category_ids.includes(p.id));

  return (
    <>
      <div className="page-head">
        <button className="back" aria-label="Back"
                onClick={() => navigate("/calendar")}>
          <ChevronLeft width={20} height={20} />
        </button>
        <h1 className="grow" style={{ flex: 1 }}>{data?.summary ?? "…"}</h1>
        <OverflowMenu>
          {(close) => (
            <>
              <MenuItem
                icon={<PencilIcon width={18} height={18} />}
                onClick={() => {
                  close();
                  navigate(`/calendar/event/${instanceId}/edit`);
                }}
              >
                Edit
              </MenuItem>
              <MenuItem
                icon={null}
                onClick={() => {
                  close();
                  countdown.mutate(!data?.countdown_enabled);
                }}
              >
                {data?.countdown_enabled
                  ? "Remove from countdowns" : "Count down to this"}
              </MenuItem>
              <MenuItem
                danger
                icon={<TrashIcon width={18} height={18} />}
                onClick={() => { close(); setConfirming(true); }}
              >
                Delete
              </MenuItem>
            </>
          )}
        </OverflowMenu>
      </div>

      <div className="detail-rows">
        <div className="detail-row">
          <span className="ico"><CalendarIcon width={20} height={20} /></span>
          <span>{when}</span>
        </div>

        {repeats ? (
          <div className="detail-row">
            <span className="ico"><RepeatIcon width={20} height={20} /></span>
            <span>{repeats}</span>
          </div>
        ) : null}

        {data?.location ? (
          <div className="detail-row">
            <span className="ico">📍</span>
            <span>{data.location}</span>
          </div>
        ) : null}

        <div className="detail-row">
          <span className="ico"><ProfilesIcon width={20} height={20} /></span>
          <div>
            <div className="detail-label">Profiles</div>
            <div className="stack" style={{ marginTop: 10 }}>
              {attendees.length === 0 ? (
                <span className="faint">Nobody in particular</span>
              ) : attendees.map((person) => (
                <div key={person.id}
                     style={{ display: "flex", alignItems: "center", gap: 10 }}>
                  <Avatar profile={person} size={28} />
                  <span>{person.label}</span>
                </div>
              ))}
            </div>
          </div>
        </div>

        {data?.description ? (
          <div className="detail-row">
            <span className="ico">📝</span>
            <span>{data.description}</span>
          </div>
        ) : null}
      </div>

      {confirming ? (
        <Dialog title="Delete event?" onClose={() => setConfirming(false)}>
          {remove.error ? (
            <div className="banner">
              {remove.error instanceof ApiError
                ? remove.error.message : "Could not delete."}
            </div>
          ) : null}

          {data?.recurring ? (
            <>
              <p className="muted" style={{ marginTop: 0 }}>
                This one repeats. Which of them should go?
              </p>
              <div className="stack">
                <button className="btn" disabled={remove.isPending}
                        onClick={() => remove.mutate("single")}>
                  Just this one
                </button>
                <button className="btn" disabled={remove.isPending}
                        onClick={() => remove.mutate("following")}>
                  This and all future ones
                </button>
                <button className="btn danger" disabled={remove.isPending}
                        onClick={() => remove.mutate("all")}>
                  Every one of them
                </button>
              </div>
              <div className="actions">
                <button className="btn" onClick={() => setConfirming(false)}>
                  Cancel
                </button>
              </div>
            </>
          ) : (
            <>
              <p className="muted" style={{ marginTop: 0 }}>
                This cannot be undone.
              </p>
              <div className="actions">
                <button className="btn" onClick={() => setConfirming(false)}>
                  Cancel
                </button>
                <button className="btn danger" disabled={remove.isPending}
                        onClick={() => remove.mutate("single")}>
                  {remove.isPending ? "Deleting…" : "Delete"}
                </button>
              </div>
            </>
          )}
        </Dialog>
      ) : null}
    </>
  );
}
