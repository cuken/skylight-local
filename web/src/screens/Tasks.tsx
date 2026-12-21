/*
 * Tasks — horizontally scrolling per-profile columns.
 *
 * Each column is a card with an avatar, a serif name, and a progress bar with
 * the fraction rendered *inside* it. An "All profiles" column leads.
 *
 * The completion fraction comes from the server, not from counting the rows on
 * screen: the denominator is "what is on this profile's plate today", which
 * includes anytime chores and rolled-forward late ones. Recomputing it in the
 * browser would quietly disagree with the frame.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  ApiError, api, type Balance, type Chore, type ChoresResponse, type Profile,
} from "../api";
import {
  Avatar, Dialog, EmptyState, ErrorNote, Fab, IconButton, PageHead, Progress, tint,
} from "../components/ui";
import {
  CalendarIcon, CheckIcon, ChevronLeft, ChevronRight, ProfilesIcon, TodayIcon,
} from "../components/icons";
import { CheckedSection } from "../components/CheckedSection";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import {
  RecurrenceField, buildRule, daysOf, repeatOf, type Repeat,
} from "../components/RecurrenceField";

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
function addDays(date: Date, days: number): Date {
  const out = new Date(date);
  out.setDate(out.getDate() + days);
  return out;
}

export function TasksScreen() {
  const queryClient = useQueryClient();
  const [day, setDay] = useState(() => new Date());
  // Which column opened the dialog, so the profile is pre-filled. `null`
  // means "no particular one" (the FAB, or the All profiles column).
  const [adding, setAdding] = useState<{ categoryId: number | null } | null>(null);
  const [editing, setEditing] = useState<Chore | null>(null);
  const [deleting, setDeleting] = useState<Chore | null>(null);
  const key = isoDay(day);
  const isToday = key === isoDay(new Date());

  const chores = useQuery({
    queryKey: ["chores", key],
    queryFn: () => api.get<ChoresResponse>(`/chores?after=${key}&before=${key}`),
  });
  const profiles = useQuery({
    queryKey: ["profiles"],
    queryFn: () => api.get<Profile[]>("/profiles"),
  });
  /*
   * The star pill beside each name (#222) — the frame shows a profile's
   * *current balance* there, not what today's chores are worth. Confirmed
   * against the panel: Jordan 5 and Riley 2 on screen, 5 and 2 in
   * `/reward_points`. Shared query key with Rewards, so ticking a chore
   * already invalidates it.
   */
  const balances = useQuery({
    queryKey: ["balances"],
    queryFn: () => api.get<Balance[]>("/reward_points"),
  });
  const balanceOf = (id: number | null) =>
    id === null ? null
      : balances.data?.find((b) => b.category_id === id)?.current_point_balance
        ?? null;

  const toggle = useMutation({
    mutationFn: (chore: Chore) => api.post(`/chores/${chore.id}/status`, {
      status: chore.status === "completed" ? "pending" : "completed",
    }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["chores"] });
      // Completing a chore writes a star ledger row, so balances move too.
      queryClient.invalidateQueries({ queryKey: ["balances"] });
    },
  });

  const rows = chores.data?.chores ?? [];
  const completion = chores.data?.completion ?? {};
  const people = profiles.data ?? [];

  // First column is Up for Grabs, mirroring the frame (#189). It used to be
  // "All profiles" holding `rows` unfiltered, which showed every chore twice —
  // once here and once under its owner — and left the unowned ones with no
  // column of their own, so nothing on this screen answered "what has nobody
  // picked up?". `category_id === null` is the canonical test: #158 made null
  // the unowned state and #180 keeps the `up_for_grabs` flag agreeing with it.
  const columns = [
    { id: null as number | null, label: "Up for Grabs", colour: "#4a8f7b",
      items: rows.filter((c) => c.category_id === null) },
    ...people.map((person) => ({
      id: person.id,
      label: person.label,
      colour: person.color,
      items: rows.filter((c) => c.category_id === person.id),
    })),
  ];

  const title = day.toLocaleDateString(undefined, {
    weekday: "short", month: "short", day: "numeric",
  });

  return (
    <>
      <PageHead title={title}>
        <IconButton icon={<ChevronLeft />} label="Previous"
                    onClick={() => setDay(addDays(day, -1))} />
        <IconButton icon={<TodayIcon />} label="Today" disabled={isToday}
                    onClick={() => setDay(new Date())} />
        <IconButton icon={<ChevronRight />} label="Next"
                    onClick={() => setDay(addDays(day, 1))} />
        <IconButton icon={<CalendarIcon />} label="Day" disabled />
      </PageHead>

      <ErrorNote error={chores.error ?? toggle.error} />

      {people.length === 0 ? (
        <EmptyState emoji="🙂">
          Add a profile first — chores belong to someone.
        </EmptyState>
      ) : (
        <div className="columns">
          {columns.map((column) => {
            // Counted here for Up for Grabs, read from the server for everyone
            // else (#189). Not an oversight on the server's part:
            // `completion_by_category` skips up-for-grabs chores on purpose —
            // "they aren't committed to anybody yet" — so there is no key to
            // look up. The frame shows a fraction for the column regardless,
            // counting what it rendered, and this matches it.
            const stats = column.id === null
              ? { completed: column.items.filter((c) => c.status === "completed").length,
                  total: column.items.length }
              : completion[String(column.id)];
            return (
              <section
                key={column.id ?? "all"}
                className={`column${column.id === null ? " selected" : ""}`}
              >
                <div className="column-head">
                  {column.id === null ? (
                    // Not an Avatar: with no profile it renders a grey "?",
                    // which says nothing. The frame marks this column with an
                    // icon rather than a face, because it belongs to no one.
                    <span
                      className="avatar"
                      style={{
                        width: 40, height: 40,
                        background: tint(column.colour, 0.35),
                        boxShadow: `inset 0 0 0 2px ${column.colour}`,
                        display: "flex", alignItems: "center",
                        justifyContent: "center",
                      }}
                      aria-hidden="true"
                    >
                      <ProfilesIcon />
                    </span>
                  ) : (
                    <Avatar
                      profile={people.find((p) => p.id === column.id)}
                      size={40}
                    />
                  )}
                  <div className="grow">
                    <h3>{column.label}</h3>
                  </div>
                  {/* Hidden at zero, as on the frame — an empty purse is not
                      news, and every column carrying a "0 ★" is just noise. */}
                  {balanceOf(column.id) ? (
                    <span className="stars-pill"
                          title={`${balanceOf(column.id)} stars saved up`}>
                      ★ {balanceOf(column.id)}
                    </span>
                  ) : null}
                </div>

                {stats ? (
                  <Progress completed={stats.completed} total={stats.total}
                            color={column.colour} />
                ) : null}

                {(() => {
                  const open = column.items.filter((c) => c.status !== "completed");
                  const done = column.items.filter((c) => c.status === "completed");
                  const Row = ({ chore }: { chore: Chore }) => (
                    <div
                      className="row"
                      style={{ background: tint(column.colour, 0.2) }}
                    >
                      <div className="grow">
                        <div
                          className="title"
                          style={chore.status === "completed"
                            ? { textDecoration: "line-through",
                                color: "var(--text-faint)" }
                            : undefined}
                        >
                          {chore.emoji ? `${chore.emoji} ` : ""}{chore.summary}
                        </div>
                        <div className="sub">
                          {[chore.start_time,
                            chore.routine_block
                              ? chore.routine_block.charAt(0).toUpperCase()
                                + chore.routine_block.slice(1)
                              : null,
                            chore.recurring ? "Repeats" : null,
                            chore.up_for_grabs ? "Up for grabs" : null,
                            chore.kind === "late" ? "Late" : null,
                            chore.star_value ? `${chore.star_value} ★` : null]
                            .filter(Boolean).join(" · ") || "Anytime"}
                        </div>
                      </div>
                      <button
                        className={`check${chore.status === "completed" ? " done" : ""}`}
                        aria-label={chore.status === "completed"
                          ? `Mark ${chore.summary} not done`
                          : `Mark ${chore.summary} done`}
                        aria-pressed={chore.status === "completed"}
                        onClick={() => toggle.mutate(chore)}
                      >
                        {chore.status === "completed"
                          ? <CheckIcon width={15} height={15} /> : null}
                      </button>
                      <OverflowMenu label={`Actions for ${chore.summary}`}>
                        {(close) => (
                          <>
                            <MenuItem icon={null}
                                      onClick={() => { close(); setEditing(chore); }}>
                              Edit
                            </MenuItem>
                            <MenuItem icon={null} danger
                                      onClick={() => { close(); setDeleting(chore); }}>
                              Delete
                            </MenuItem>
                          </>
                        )}
                      </OverflowMenu>
                    </div>
                  );

                  return (
                    <>
                      <div className="stack" style={{ marginTop: 12 }}>
                        {open.length === 0 && done.length === 0 ? (
                          <EmptyState
                            emoji="🙂"
                            action={
                              <button className="btn"
                                      onClick={() => setAdding({ categoryId: column.id })}>
                                Add Chore
                              </button>
                            }
                          >
                            Nothing here yet.
                          </EmptyState>
                        ) : (
                          <>
                            {/*
                              Grouped the way the frame groups them (#222):
                              the parts of the day in order, then "Chores" for
                              everything with no part of day. The heading is
                              what tells a routine apart from a chore on this
                              screen — the two are one field on one row, and
                              without it they were an undifferentiated list.

                              Headings only when there is more than one group,
                              which is also what the panel does: a column of
                              nothing but chores is just a list, and "Chores"
                              over the only section is noise.
                            */}
                            {open.length === 0 ? (
                              <div className="faint">All done 🎉</div>
                            ) : (() => {
                              const groups = SECTIONS
                                .map((block) => ({
                                  block,
                                  items: open.filter((c) => sectionOf(c) === block),
                                }))
                                .filter((g) => g.items.length > 0);
                              return groups.map(({ block, items }) => (
                                <div key={block ?? "chores"}>
                                  {groups.length > 1 ? (
                                    <h4 className="section-head">
                                      {sectionName(block)}
                                    </h4>
                                  ) : null}
                                  {items.map((chore) => (
                                    <Row key={`${column.id ?? "all"}-${chore.id}`}
                                         chore={chore} />
                                  ))}
                                </div>
                              ));
                            })()}
                            {/*
                              Always available once the column has anything at
                              all. Hiding it behind the empty state meant that
                              checking off the last chore -- which moves it into
                              the collapsed section rather than deleting it --
                              left the column with no way to add another.
                            */}
                            <button
                              className="add-chore"
                              onClick={() => setAdding({ categoryId: column.id })}
                            >
                              + Add Chore
                            </button>
                          </>
                        )}
                      </div>
                      {/*
                        Completed chores leave the column but are never deleted:
                        each one is a star-ledger event, and unchecking writes
                        the compensating entry.
                      */}
                      <CheckedSection count={done.length}>
                        {done.map((chore) => (
                          <Row key={`${column.id ?? "all"}-${chore.id}`} chore={chore} />
                        ))}
                      </CheckedSection>
                    </>
                  );
                })()}
              </section>
            );
          })}
        </div>
      )}

      <Fab onClick={() => setAdding({ categoryId: null })} label="Add chore" />

      {adding ? (
        <ChoreDialog
          profiles={people}
          day={key}
          defaultCategoryId={adding.categoryId}
          onClose={() => setAdding(null)}
          onSaved={() => {
            queryClient.invalidateQueries({ queryKey: ["chores"] });
            setAdding(null);
          }}
        />
      ) : null}

      {editing ? (
        <ChoreDialog
          profiles={people}
          day={editing.date ?? key}
          defaultCategoryId={editing.category_id ?? null}
          editing={editing}
          onClose={() => setEditing(null)}
          onSaved={() => {
            queryClient.invalidateQueries({ queryKey: ["chores"] });
            queryClient.invalidateQueries({ queryKey: ["balances"] });
            setEditing(null);
          }}
        />
      ) : null}

      {deleting ? (
        <DeleteChoreDialog
          chore={deleting}
          onClose={() => setDeleting(null)}
          onDeleted={() => {
            queryClient.invalidateQueries({ queryKey: ["chores"] });
            setDeleting(null);
          }}
        />
      ) : null}
    </>
  );
}

/** The blocks the device groups a day into. No block means "a chore". */
const ROUTINE_BLOCKS = ["morning", "afternoon", "evening"] as const;
type Block = (typeof ROUTINE_BLOCKS)[number];

/**
 * The hour each block sits at — the server's `ROUTINE_HOURS`, repeated here
 * only to *say* so in the form. Nothing is computed from it: the server sets
 * `start_time` from the block, and a second implementation of that rule would
 * be a second thing to keep in step.
 */
const BLOCK_HOURS: Record<Block, string> = {
  morning: "06:00", afternoon: "14:00", evening: "20:00",
};

/**
 * How a column is divided, in the frame's own order: the parts of the day as
 * they happen, then everything with no part of day under "Chores".
 */
const SECTIONS = [...ROUTINE_BLOCKS, null] as const;
const sectionOf = (c: Chore) => (c.routine_block as Block | null) ?? null;
const sectionName = (b: Block | null) =>
  b === null ? "Chores" : b.charAt(0).toUpperCase() + b.slice(1);

/**
 * Only the fields this edit actually changed (#221).
 *
 * **A save meant "make the row look like my form", not "change what I
 * edited".** Every field was sent on every save, each initialised from the
 * copy *that browser* had cached — so a second tab, or a phone opened before
 * the first edit, re-sent its own stale value and silently reverted it. Two
 * stars added from a laptop went back to zero nine minutes later from a
 * phone, and the response was a cheerful 200 carrying the reverted value.
 *
 * The endpoint has always been ready for this: `update_chore` uses
 * `model_dump(exclude_unset=True)`, so an absent key means "leave it alone".
 * The client simply never left one out.
 *
 * Comparison is `!==` against the chore as loaded. `recurrence_set` is the one
 * field the form cannot round-trip exactly — the dialog only knows how to
 * rebuild a rule, not to recognise the original text — so it is sent whenever
 * the *shape* differs, and `recurring` stands in for "had a rule at all".
 */
function changedFrom(before: Chore, after: Record<string, unknown>) {
  const now: Record<string, unknown> = {
    summary: before.summary,
    date: before.date ?? null,
    start_time: before.start_time ?? null,
    star_value: before.star_value ?? 0,
    up_for_grabs: before.up_for_grabs ?? false,
    routine_block: before.routine_block ?? null,
    category_id: before.category_id ?? null,
  };
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(after)) {
    if (key === "recurrence_set") {
      // No stored rule to compare against, so fall back to whether there is
      // one at all. Sending an unchanged rule is harmless; dropping a changed
      // one is not.
      if (Boolean(value) !== Boolean(before.recurring)) out[key] = value;
      continue;
    }
    if (!(key in now) || now[key] !== value) out[key] = value;
  }
  return out;
}


function ChoreDialog({ profiles, day, defaultCategoryId, editing, onClose, onSaved }: {
  profiles: Profile[]; day: string; defaultCategoryId: number | null;
  editing?: Chore | null;
  onClose: () => void; onSaved: () => void;
}) {
  const [summary, setSummary] = useState(editing?.summary ?? "");
  /*
   * A *set* of people, not one.
   *
   * Assigning a chore to three children is three rows sharing a `group`, and
   * the client's serialiser needs that group to be real. A form that posted
   * three independent chores would look identical on screen and be wrong in the
   * database, which `models.py` warns is painful to retrofit — so the picker is
   * multi-select and `create_multiple` is what sends it (#71).
   *
   * Editing stays single: the group already exists, and changing who a whole
   * assignment belongs to is a different operation from editing its text.
   */
  const [who, setWho] = useState<number[]>(() => {
    const initial = editing?.category_id ?? defaultCategoryId ?? profiles[0]?.id;
    return initial ? [initial] : [];
  });
  /*
   * Held as the text in the box, not as a number.
   *
   * A numeric state means every keystroke round-trips through `Number(...) ||
   * 0`, and the empty string that a cleared field sends becomes 0 — so the
   * default "0" typed itself straight back in and could only be replaced by
   * selecting it and overwriting. Keeping the raw text lets the field be
   * empty while it is being edited; `body()` reads the number back out.
   */
  const [stars, setStars] = useState(String(editing?.star_value ?? 0));
  const [dated, setDated] = useState(editing ? editing.date !== null : true);
  /*
   * The date the task is *for* (#187).
   *
   * Previously there was none: the payload used the screen's current day, so a
   * task could only be made for whatever the Tasks page happened to be showing,
   * and reaching another date meant walking the whole screen there one arrow at
   * a time. Editing an existing task could not move it at all.
   *
   * Defaults to the day in view, which is what the old behaviour did and is
   * almost always what is wanted — the difference is that it can now be changed.
   */
  const [when, setWhen] = useState(editing?.date ?? day);
  const [time, setTime] = useState(editing?.start_time ?? "");
  const [block, setBlock] = useState(editing?.routine_block ?? "morning");
  const [upForGrabs, setUpForGrabs] = useState(editing?.up_for_grabs ?? false);

  /*
   * Chore or routine — the frame's own first question (#222).
   *
   * On the panel, "Add Task" opens on a Chore/Routine choice and the rest of
   * the form follows from it: a chore has a date and a due time, a routine has
   * a cadence and a part of the day. The web app had the same capability but
   * never the word, exposing it as a "Part of day" dropdown whose blank option
   * silently meant "chore" — so there was no way to say "make this a routine"
   * and no way to tell what you had made.
   *
   * A routine *is* a chore with a `routine_block`; this is a view over one
   * field, not a new one. Which is why the mode is derived from that field
   * rather than stored beside it — two places to say the same thing is how
   * they come to disagree.
   */
  const [mode, setMode] = useState<"chore" | "routine">(
    editing?.routine_block ? "routine" : "chore");
  const isRoutine = mode === "routine";

  const rule = editing?.recurring ? "RRULE:FREQ=DAILY" : null;
  const [repeat, setRepeat] = useState<Repeat>(() => repeatOf(rule));
  const [days, setDays] = useState<string[]>(() => daysOf(rule));
  const [custom, setCustom] = useState("");

  const isEdit = Boolean(editing);
  const body = () => ({
    summary: summary.trim(),
    // A routine belongs to a part of the day, not to a date or a clock time:
    // the server derives its `start_time` from the block (06:00/14:00/20:00),
    // which is the hour the frame files it under. Sending a date as well would
    // pin a thing that repeats to one day.
    date: isRoutine ? null : (dated ? when : null),
    start_time: isRoutine ? null : (time || null),
    star_value: Number(stars) || 0,
    up_for_grabs: upForGrabs,
    routine_block: isRoutine ? block : null,
    // A routine that repeats on nothing is not a routine. The panel offers no
    // way to make one, so neither does this: falling back to daily matches
    // what picking "Routine" there already implies.
    recurrence_set: isRoutine
      ? (buildRule(repeat, days, custom) ?? "RRULE:FREQ=DAILY")
      : buildRule(repeat, days, custom),
  });

  const save = useMutation({
    mutationFn: () => {
      // Up for grabs is nobody's, so it names nobody (#158). Sending a profile
      // alongside the flag is the contradiction the server now refuses to
      // store, and it is not what the person ticking the box asked for.
      const owner = upForGrabs ? null : who[0];
      if (isEdit) {
        return api.patch(`/chores/${editing!.chore_id}`,
                         changedFrom(editing!, { ...body(), category_id: owner }));
      }
      // One person is a plain create; several is one grouped assignment.
      return who.length > 1 && !upForGrabs
        ? api.post("/chores/create_multiple", { ...body(), category_ids: who })
        : api.post("/chores", { ...body(), category_id: owner });
    },
    onSuccess: onSaved,
  });

  const toggleWho = (id: number) => setWho(
    who.includes(id) ? who.filter((w) => w !== id) : [...who, id]);

  return (
    <Dialog title={isEdit ? "Edit task" : "New task"} onClose={onClose}>
      <div className="field">
        <label id="mode-label">Kind</label>
        <div className="whopicker" role="group" aria-labelledby="mode-label">
          {([["chore", "Chore", "Once, on a day"],
             ["routine", "Routine", "Every day, in a part of the day"]] as const)
            .map(([value, label, hint]) => (
              <button
                key={value}
                type="button"
                className={`chip${mode === value ? " on" : ""}`}
                aria-pressed={mode === value}
                title={hint}
                onClick={() => setMode(value)}
              >
                {label}
              </button>
            ))}
        </div>
      </div>

      <div className="field">
        <label htmlFor="summary">What</label>
        <input id="summary" value={summary} autoFocus
               onChange={(e) => setSummary(e.target.value)} />
      </div>

      <div className="field">
        <label id="who-label">Who</label>
        {isEdit ? (
          <select aria-labelledby="who-label" value={who[0] ?? ""}
                  onChange={(e) => setWho([Number(e.target.value)])}>
            {profiles.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
          </select>
        ) : (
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
        )}
        {!isEdit && who.length > 1 ? (
          <div className="faint">
            One chore each — they stay linked, so you can edit or remove them
            together.
          </div>
        ) : null}
      </div>

      <div style={{ display: "flex", gap: 10 }}>
        <div className="field" style={{ flex: 1 }}>
          <label htmlFor="stars">Stars</label>
          <input id="stars" type="number" min={0} value={stars}
                 onChange={(e) => setStars(e.target.value)} />
        </div>
        {/* A routine's time comes from its block, so there is nothing to set. */}
        {isRoutine ? null : (
          <div className="field" style={{ flex: 1 }}>
            <label htmlFor="time">Time</label>
            <input id="time" type="time" value={time}
                   onChange={(e) => setTime(e.target.value)} />
          </div>
        )}
      </div>

      {isRoutine ? (
        <div className="field">
          <label id="block-label">In the</label>
          <div className="whopicker" role="group" aria-labelledby="block-label">
            {ROUTINE_BLOCKS.map((b) => (
              <button
                key={b}
                type="button"
                className={`chip${block === b ? " on" : ""}`}
                aria-pressed={block === b}
                onClick={() => setBlock(b)}
              >
                {b.charAt(0).toUpperCase() + b.slice(1)}
              </button>
            ))}
          </div>
          <div className="faint">
            {BLOCK_HOURS[block as Block] ?? "06:00"} on the frame — it files a
            routine under the part of day its hour falls in.
          </div>
        </div>
      ) : null}

      <RecurrenceField repeat={repeat} onRepeat={setRepeat} days={days}
                       onDays={setDays} custom={custom} onCustom={setCustom}
                       idPrefix="chore" />

      {/*
        * Was a bare "On this day" checkbox, which read as a no-op (#187): an
        * undated chore is returned for *every* day, so on the day you made it
        * both settings looked identical, and the difference only showed if you
        * navigated elsewhere. Saying both options out loud makes the choice
        * visible, and the date field appears only when it can do something.
        */}
      {isRoutine ? null : (
      <>
      <div className="field">
        <label htmlFor="chore-when">When</label>
        <select id="chore-when" value={dated ? "on" : "any"}
                onChange={(e) => setDated(e.target.value === "on")}>
          <option value="on">On a day</option>
          <option value="any">Any day — no date</option>
        </select>
      </div>

      {dated ? (
        <div className="field">
          <label htmlFor="chore-date">Date</label>
          <input id="chore-date" type="date" value={when}
                 onChange={(e) => setWhen(e.target.value)} />
        </div>
      ) : null}
      </>
      )}

      <div className="field">
        <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
          <input type="checkbox" checked={upForGrabs} style={{ width: "auto" }}
                 onChange={(e) => setUpForGrabs(e.target.checked)} />
          Up for grabs — anyone can claim it
        </label>
      </div>

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary"
                disabled={!summary.trim() || save.isPending
                          || (who.length === 0 && !upForGrabs)}
                onClick={() => save.mutate()}>
          {save.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </Dialog>
  );
}

/**
 * Deleting a chore that belongs to more than one thing.
 *
 * A row can be part of a recurring `series` and of a multi-profile `group` at
 * once, and "delete" means something different for each. Asking is better than
 * guessing: guessing wrong either leaves rows behind or removes a chore from
 * two other children as well.
 */
function DeleteChoreDialog({ chore, onClose, onDeleted }: {
  chore: Chore; onClose: () => void; onDeleted: () => void;
}) {
  // `group`/`series` default to the row's own id, so "belongs to others" means
  // some *other* row shares the value — which the id alone cannot tell us. The
  // safe reading is: offer the wider scopes only when the row admits to them.
  const grouped = Boolean(chore.group && chore.group !== String(chore.chore_id));
  const repeating = Boolean(chore.recurring);

  const remove = useMutation({
    mutationFn: (scope: "one" | "series" | "group") =>
      api.del(`/chores/${scope === "one" ? chore.id : chore.chore_id}`
              + `?scope=${scope}`),
    onSuccess: onDeleted,
  });

  return (
    <Dialog title={`Delete “${chore.summary}”?`} onClose={onClose}>
      {remove.error ? (
        <div className="banner">
          {remove.error instanceof ApiError
            ? remove.error.message : "Could not delete."}
        </div>
      ) : null}

      <div className="stack">
        <button className="btn" disabled={remove.isPending}
                onClick={() => remove.mutate("one")}>
          {repeating ? "Just this one" : "Delete it"}
        </button>
        {repeating ? (
          <button className="btn" disabled={remove.isPending}
                  onClick={() => remove.mutate("series")}>
            All of them — stop it repeating
          </button>
        ) : null}
        {grouped ? (
          <button className="btn" disabled={remove.isPending}
                  onClick={() => remove.mutate("group")}>
            Everyone it was assigned to
          </button>
        ) : null}
      </div>

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
      </div>
    </Dialog>
  );
}
