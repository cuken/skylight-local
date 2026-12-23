/*
 * Calendar — a week **agenda**, not a grid.
 *
 * Left gutter: weekday abbreviation over a large date number. Beside it,
 * full-width rounded rows. Empty days render an explicit "No events" bar rather
 * than blank space, which is what keeps the week readable at a glance.
 */
import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, api, type CalendarEvent, type Profile } from "../api";
import { Avatar, Dialog, ErrorNote, Fab, IconButton, PageHead, eventTimeLabel, tint } from "../components/ui";
import { ChevronLeft, ChevronRight, TodayIcon } from "../components/icons";
import {
  RecurrenceField, buildRule, daysOf, repeatOf, type Repeat,
} from "../components/RecurrenceField";

/** Column headers for the month grid, in the viewer's locale, Sunday first. */
const DOW = Array.from({ length: 7 }, (_, i) =>
  new Date(Date.UTC(2024, 0, 7 + i)).toLocaleDateString(undefined, {
    weekday: "short", timeZone: "UTC" }));

/** An upcoming occurrence plus how far away it is. */
type Countdown = CalendarEvent & { days_remaining: number };

function startOfWeek(date: Date): Date {
  const out = new Date(date);
  out.setHours(0, 0, 0, 0);
  out.setDate(out.getDate() - out.getDay());        // weeks start Sunday
  return out;
}
function addDays(date: Date, days: number): Date {
  const out = new Date(date);
  out.setDate(out.getDate() + days);
  return out;
}
/**
 * Local-calendar day key.
 *
 * NOT `toISOString().slice(0,10)`: that is the **UTC** day, so a 9pm event in a
 * negative-offset zone lands on tomorrow, and in a positive-offset zone every
 * day is off by one. The grid is drawn in local time, so the key must be too.
 */
const isoDay = (d: Date) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`
  + `-${String(d.getDate()).padStart(2, "0")}`;
// All-day events encode a calendar date at UTC midnight, not a local instant.
const eventDay = (event: Pick<CalendarEvent, "all_day" | "starts_at">) =>
  event.all_day ? new Date(event.starts_at).toISOString().slice(0, 10)
    : isoDay(new Date(event.starts_at));
const sameDay = (a: Date, b: Date) =>
  a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth()
  && a.getDate() === b.getDate();

/** Delegates to the shared, day-aware formatter — see `ui.eventTimeLabel`. */
function timeLabel(event: CalendarEvent, day?: Date): string {
  return eventTimeLabel(event, day);
}

export function CalendarScreen() {
  const queryClient = useQueryClient();
  const [anchor, setAnchor] = useState(() => startOfWeek(new Date()));
  const [adding, setAdding] = useState(false);
  const [view, setView] = useState<"week" | "month">("week");
  const navigate = useNavigate();

  /*
   * A month grid always draws whole weeks, so it starts on the Sunday on or
   * before the 1st and runs 42 days — the same six rows every month, which
   * keeps the grid from changing height as you page through the year.
   */
  const monthStart = useMemo(() => {
    const first = new Date(anchor.getFullYear(), anchor.getMonth(), 1);
    return startOfWeek(first);
  }, [anchor]);

  const days = useMemo(
    () => (view === "week"
      ? Array.from({ length: 7 }, (_, i) => addDays(anchor, i))
      : Array.from({ length: 42 }, (_, i) => addDays(monthStart, i))),
    [anchor, monthStart, view]);
  const windowStart = view === "week" ? anchor : monthStart;
  const windowEnd = addDays(windowStart, view === "week" ? 7 : 42);
  // Fetch the union of local-day and UTC-date windows; the grid only renders
  // the requested days. Either midnight may be earlier depending on timezone.
  const after = new Date(Math.min(+windowStart, Date.parse(isoDay(windowStart))));
  const before = new Date(Math.max(+windowEnd, Date.parse(isoDay(windowEnd))));
  const today = new Date();
  const onThisWeek = sameDay(anchor, startOfWeek(today));

  const events = useQuery({
    queryKey: ["events", isoDay(windowStart), view],
    queryFn: () => api.get<CalendarEvent[]>(
      `/calendar_events?after=${after.toISOString()}`
      + `&before=${before.toISOString()}`),
  });
  const countdowns = useQuery({
    queryKey: ["countdowns"],
    queryFn: () => api.get<Countdown[]>("/countdowns"),
  });
  const profiles = useQuery({
    queryKey: ["profiles"],
    queryFn: () => api.get<Profile[]>("/profiles"),
  });

  const byProfile = new Map((profiles.data ?? []).map((p) => [p.id, p]));

  const byDay = useMemo(() => {
    const grouped = new Map<string, CalendarEvent[]>();
    for (const event of events.data ?? []) {
      const key = eventDay(event);
      grouped.set(key, [...(grouped.get(key) ?? []), event]);
    }
    return grouped;
  }, [events.data]);

  const title = view === "month"
    ? anchor.toLocaleDateString(undefined, { month: "long", year: "numeric" })
    : `${anchor.toLocaleDateString(undefined, { month: "short", day: "numeric" })}`
      + ` – ${addDays(anchor, 6).toLocaleDateString(undefined,
                                                    { month: "short", day: "numeric" })}`;

  const step = (direction: number) => setAnchor(
    view === "week"
      ? addDays(anchor, 7 * direction)
      : new Date(anchor.getFullYear(), anchor.getMonth() + direction, 1));

  return (
    <>
      <PageHead title={title}>
        <IconButton icon={<ChevronLeft />} label="Previous"
                    onClick={() => step(-1)} />
        <IconButton icon={<TodayIcon />} label="Today" disabled={onThisWeek}
                    onClick={() => setAnchor(startOfWeek(new Date()))} />
        <IconButton icon={<ChevronRight />} label="Next"
                    onClick={() => step(1)} />
        <button className="btn" aria-pressed={view === "month"}
                onClick={() => setView(view === "week" ? "month" : "week")}>
          {view === "week" ? "Month" : "Week"}
        </button>
      </PageHead>

      <ErrorNote error={events.error} />

      {(countdowns.data ?? []).length ? (
        <div className="countdowns" aria-label="Countdowns">
          {(countdowns.data ?? []).slice(0, 6).map((c) => (
            <button key={c.id} className="countdown"
                    onClick={() => navigate(`/calendar/event/${c.id}`)}>
              <span className="days">{c.days_remaining}</span>
              <span className="unit">
                {c.days_remaining === 1 ? "day" : "days"}
              </span>
              <span className="what">{c.summary}</span>
            </button>
          ))}
        </div>
      ) : null}

      {view === "month" ? (
        <div className="month" role="grid" aria-label="Month">
          {DOW.map((label) => (
            <div key={label} className="month-dow" role="columnheader">{label}</div>
          ))}
          {days.map((day) => {
            const items = byDay.get(isoDay(day)) ?? [];
            const outside = day.getMonth() !== anchor.getMonth();
            return (
              <div key={isoDay(day)} role="gridcell"
                   className={`month-cell${sameDay(day, today) ? " today" : ""}`
                              + `${outside ? " outside" : ""}`}>
                <div className="month-num">{day.getDate()}</div>
                {items.slice(0, 3).map((event) => {
                  const owner = byProfile.get(event.category_ids[0]);
                  const colour = owner?.color ?? "#6E9BE0";
                  return (
                    <button
                      key={event.id}
                      className="month-event"
                      style={{ background: tint(colour, 0.3) }}
                      onClick={() => navigate(`/calendar/event/${event.id}`)}
                    >
                      {event.summary}
                    </button>
                  );
                })}
                {items.length > 3 ? (
                  <div className="faint month-more">+{items.length - 3} more</div>
                ) : null}
              </div>
            );
          })}
        </div>
      ) : (
      <div className="agenda">
        {days.map((day) => {
          const items = byDay.get(isoDay(day)) ?? [];
          return (
            <div
              key={isoDay(day)}
              className={`agenda-day${sameDay(day, today) ? " today" : ""}`}
            >
              <div className="agenda-gutter">
                <div className="dow">
                  {day.toLocaleDateString(undefined, { weekday: "short" })}
                </div>
                <div className="num">{day.getDate()}</div>
              </div>
              <div className="agenda-events">
                {items.length === 0 ? (
                  <div className="agenda-empty">No events</div>
                ) : items.map((event) => {
                  const owner = byProfile.get(event.category_ids[0]);
                  const colour = owner?.color ?? "#6E9BE0";
                  return (
                    <button
                      key={event.id}
                      className="row"
                      style={{ background: tint(colour, 0.22), width: "100%",
                               textAlign: "left" }}
                      onClick={() => navigate(`/calendar/event/${event.id}`)}
                    >
                      <div className="grow">
                        <div className="title">{event.summary}</div>
                        <div className="sub">{timeLabel(event, day)}</div>
                      </div>
                      {owner ? <Avatar profile={owner} size={26} /> : null}
                    </button>
                  );
                })}
              </div>
            </div>
          );
        })}
      </div>
      )}

      <Fab onClick={() => setAdding(true)} label="Add event" />

      {adding ? (
        <EventDialog
          profiles={profiles.data ?? []}
          defaultDate={onThisWeek ? today : anchor}
          onClose={() => setAdding(false)}
          onSaved={() => {
            queryClient.invalidateQueries({ queryKey: ["events"] });
            setAdding(false);
          }}
        />
      ) : null}

    </>
  );
}

/** Local `HH:MM` for a `<input type="time">`. */
const clockTime = (d: Date) =>
  `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;

export function EventDialog({ profiles, defaultDate, event, instanceId,
                              onClose, onSaved }: {
  profiles: Profile[]; defaultDate: Date; event?: CalendarEvent;
  /** `<id>-<epoch>` when editing one occurrence of a series. */
  instanceId?: string;
  onClose: () => void; onSaved: () => void;
}) {
  const start = event ? new Date(event.starts_at) : null;
  const [summary, setSummary] = useState(event?.summary ?? "");
  const [date, setDate] = useState(event ? eventDay(event) : isoDay(defaultDate));
  const [time, setTime] = useState(start ? clockTime(start) : "09:00");
  const [endTime, setEndTime] = useState(
    event?.ends_at ? clockTime(new Date(event.ends_at)) : "10:00");
  const [allDay, setAllDay] = useState(event?.all_day ?? false);
  const [location, setLocation] = useState(event?.location ?? "");
  /** Several profiles, replacing rather than accumulating — as the API does. */
  const [who, setWho] = useState<number[]>(event?.category_ids ?? []);

  const [repeat, setRepeat] = useState<Repeat>(() => repeatOf(event?.rrule));
  const [days, setDays] = useState<string[]>(() => daysOf(event?.rrule));
  const [custom, setCustom] = useState(
    repeatOf(event?.rrule) === "custom" ? (event?.rrule ?? "") : "");

  /*
   * Which occurrences an edit lands on.
   *
   * Only meaningful when editing a *recurring* event through an instance id.
   * `following` splits the series — everything before the chosen occurrence
   * keeps the old version — which is why it is offered rather than only
   * "this one" and "all".
   */
  const editingSeries = Boolean(event?.recurring && instanceId);
  const [scope, setScope] = useState<"single" | "all" | "following">("single");

  const create = useMutation({
    mutationFn: () => {
      // Build from local wall-clock so "9am" means 9am here, then send UTC.
      const starts = allDay
        ? new Date(`${date}T00:00:00Z`)
        : new Date(`${date}T${time}:00`);
      const ends = allDay ? null : new Date(`${date}T${endTime}:00`).toISOString();
      const body: Record<string, unknown> = {
        summary: summary.trim(),
        starts_at: starts.toISOString(),
        ends_at: ends,
        all_day: allDay,
        location: location.trim() || null,
        category_ids: who,
      };
      // The rule belongs to the series, so it is only sent where it can apply:
      // an override row has no rrule of its own, and sending one to a single
      // occurrence would be silently dropped.
      if (!editingSeries || scope !== "single") {
        body.rrule = buildRule(repeat, days, custom);
      }
      if (!event) return api.post("/calendar_events", body);
      return editingSeries
        ? api.patch(`/calendar_events/${instanceId}?apply_to=${scope}`, body)
        : api.patch(`/calendar_events/${event.event_id}`, body);
    },
    onSuccess: onSaved,
  });

  const toggleWho = (id: number) => setWho(
    who.includes(id) ? who.filter((w) => w !== id) : [...who, id]);

  return (
    <Dialog title={event ? "Edit event" : "New event"} onClose={onClose}>
      <div className="field">
        <label htmlFor="summary">What</label>
        <input id="summary" value={summary} autoFocus
               onChange={(e) => setSummary(e.target.value)} />
      </div>
      <div style={{ display: "flex", gap: 10 }}>
        <div className="field" style={{ flex: 1 }}>
          <label htmlFor="date">Date</label>
          <input id="date" type="date" value={date}
                 onChange={(e) => setDate(e.target.value)} />
        </div>
        {!allDay ? (
          <>
            <div className="field" style={{ flex: 1 }}>
              <label htmlFor="time">From</label>
              <input id="time" type="time" value={time}
                     onChange={(e) => setTime(e.target.value)} />
            </div>
            <div className="field" style={{ flex: 1 }}>
              <label htmlFor="end">To</label>
              <input id="end" type="time" value={endTime}
                     onChange={(e) => setEndTime(e.target.value)} />
            </div>
          </>
        ) : null}
      </div>
      <div className="field">
        <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
          <input type="checkbox" checked={allDay} style={{ width: "auto" }}
                 onChange={(e) => setAllDay(e.target.checked)} />
          All day
        </label>
      </div>
      <div className="field">
        <label htmlFor="where">Where</label>
        <input id="where" value={location}
               onChange={(e) => setLocation(e.target.value)} />
      </div>
      <div className="field">
        <label id="who-label">Profiles</label>
        <div className="whopicker" role="group" aria-labelledby="who-label">
          {profiles.map((p) => (
            <button
              key={p.id}
              type="button"
              className={`chip${who.includes(p.id) ? " on" : ""}`}
              aria-pressed={who.includes(p.id)}
              style={who.includes(p.id)
                ? { background: tint(p.color, 0.35), borderColor: p.color }
                : undefined}
              onClick={() => toggleWho(p.id)}
            >
              {p.label}
            </button>
          ))}
        </div>
      </div>

      {editingSeries ? (
        <div className="field">
          <label htmlFor="scope">This change applies to</label>
          <select id="scope" value={scope}
                  onChange={(e) => setScope(e.target.value as typeof scope)}>
            <option value="single">Just this one</option>
            <option value="following">This and all future ones</option>
            <option value="all">Every one of them</option>
          </select>
        </div>
      ) : null}

      {!editingSeries || scope !== "single" ? (
        <RecurrenceField repeat={repeat} onRepeat={setRepeat} days={days}
                         onDays={setDays} custom={custom} onCustom={setCustom}
                         idPrefix="event" />
      ) : null}

      {create.error ? (
        <div className="banner">
          {create.error instanceof ApiError ? create.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={!summary.trim() || create.isPending}
                onClick={() => create.mutate()}>
          {create.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </Dialog>
  );
}
