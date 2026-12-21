/*
 * Magic Import — hand the server a flyer, review what it found, keep what's right.
 *
 * The screen is scoped to *one* import rather than being an inbox of pending
 * drafts. That distinction is the whole design: a queue of things awaiting your
 * attention is a chore, while a review of the thing you just submitted is the
 * natural end of an action you already started. The batch list below is a
 * recovery path for "I submitted that and never finished", not the main event.
 *
 * Extraction is deliberately aggressive, so the server sends `preselected` per
 * item — high-confidence proposals arrive ticked, speculative ones arrive
 * unticked but visible. Nothing is hidden: a wrong proposal costs one click,
 * and a missed appointment costs the appointment.
 *
 * Nothing reaches the calendar until "Add selected". Undo stays available
 * afterwards because the commit is the first moment anything became real.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, type Profile } from "../api";
import { EmptyState, ErrorNote, PageHead } from "../components/ui";

type DraftItem = {
  id: number;
  code: string;
  kind: string;
  status: string;
  confidence: number;
  preselected: boolean;
  payload: Record<string, unknown>;
  source_quote: string | null;
  error: string | null;
};

type Batch = {
  id: number;
  source: string;
  status: string;
  error: string | null;
  original_filename: string | null;
  model_provider: string | null;
  model_name: string | null;
  created_at: string | null;
  committed_at: string | null;
  items: DraftItem[];
};

const KIND_LABELS: Record<string, string> = {
  event: "Events",
  chore: "Chores",
  list_item: "Lists",
  meal: "Meals",
};

const KIND_ORDER = ["event", "chore", "list_item", "meal"];

/**
 * Kinds that can belong to somebody, mirroring `PROFILED_KINDS` on the server.
 *
 * A list item belongs to a list and a meal to a date; neither has an owner, and
 * the server refuses a profile on one rather than accepting and dropping it. So
 * the control is not offered there — an input that 422s is worse than no input.
 */
const PROFILED_KINDS = ["event", "chore"];

/** The one-line summary of a proposal, in the shape its own kind reads best. */
/** Same words, ignoring the punctuation and case a model varies freely. */
function sameText(a: string, b: string): boolean {
  const norm = (s: string) =>
    s.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  return norm(a) === norm(b);
}

function describe(item: DraftItem): string {
  const p = item.payload as Record<string, string | boolean | null>;
  const bits: string[] = [];
  if (p.starts_at) {
    const when = new Date(String(p.starts_at));
    bits.push(
      p.all_day
        ? when.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" })
        : when.toLocaleString(undefined, {
            weekday: "short", month: "short", day: "numeric",
            hour: "numeric", minute: "2-digit",
          }),
    );
  }
  if (p.rrule) bits.push("repeats");
  if (p.location) bits.push(String(p.location));
  if (p.list_name) bits.push(String(p.list_name));
  if (p.assignee) bits.push(`for ${p.assignee}`);
  return bits.join(" · ");
}

export function MagicImportScreen() {
  const queryClient = useQueryClient();
  const [batch, setBatch] = useState<Batch | null>(null);
  const [chosen, setChosen] = useState<Record<string, boolean>>({});
  const [edits, setEdits] = useState<Record<string, Record<string, unknown>>>({});
  const [committed, setCommitted] = useState<{ committed: number; failed: number } | null>(null);

  const recent = useQuery({
    queryKey: ["imports"],
    queryFn: () => api.get<{ batches: Batch[] }>("/imports"),
  });
  const profiles = useQuery({
    queryKey: ["profiles"], queryFn: () => api.get<Profile[]>("/profiles"),
  });
  const people = profiles.data ?? [];

  /** The profile an item is currently headed for: the edit, else the proposal. */
  function profileOf(item: DraftItem): string {
    const edited = edits[item.code]?.category_id;
    if (edited !== undefined) return edited === null ? "" : String(edited);
    const proposed = item.payload.category_id;
    return proposed === undefined || proposed === null ? "" : String(proposed);
  }

  /**
   * Put one item on a profile, or back on nobody.
   *
   * `null` rather than dropping the key, because the payload is *merged* over
   * the proposal server-side — an absent key means "leave it alone", so
   * clearing has to be said out loud.
   */
  function setProfile(codes: string[], value: string) {
    const category_id = value === "" ? null : Number(value);
    setEdits((prev) => {
      const next = { ...prev };
      for (const code of codes) next[code] = { ...next[code], category_id };
      return next;
    });
  }

  function adopt(next: Batch) {
    setBatch(next);
    setCommitted(null);
    setEdits({});
    // The server decides what starts ticked — the confidence threshold lives in
    // one place rather than being reimplemented here.
    setChosen(Object.fromEntries(next.items.map((i) => [i.code, i.preselected])));
    queryClient.invalidateQueries({ queryKey: ["imports"] });
  }

  const submit = useMutation({
    mutationFn: (file: File) => api.upload<Batch>("/imports", file),
    onSuccess: adopt,
  });

  const [link, setLink] = useState("");
  const submitLink = useMutation({
    mutationFn: (url: string) => api.post<Batch>("/imports/link", { url }),
    onSuccess: (batch) => { setLink(""); adopt(batch); },
  });

  const commit = useMutation({
    mutationFn: async () => {
      if (!batch) throw new Error("nothing to add");
      const decisions = batch.items.map((item) => {
        if (!chosen[item.code]) return { code: item.code, action: "reject" };
        const changed = edits[item.code];
        return changed
          ? { code: item.code, action: "edit", payload: changed }
          : { code: item.code, action: "accept" };
      });
      await api.post(`/imports/${batch.id}/decisions`, { decisions });
      return api.post<{ batch: Batch; committed: number; failed: number }>(
        `/imports/${batch.id}/commit`,
      );
    },
    onSuccess: (result) => {
      setBatch(result.batch);
      setCommitted({ committed: result.committed, failed: result.failed });
      queryClient.invalidateQueries();
    },
  });

  const undo = useMutation({
    mutationFn: () => api.post<{ batch: Batch; removed: number }>(`/imports/${batch!.id}/undo`),
    onSuccess: (result) => {
      setBatch(result.batch);
      setCommitted(null);
      queryClient.invalidateQueries();
    },
  });

  const reviewing = batch?.status === "proposed";
  const selectedCount = batch ? batch.items.filter((i) => chosen[i.code]).length : 0;

  return (
    <div className="screen">
      <PageHead title="Magic Import" />

      <p className="muted">
        Send a photo of a school newsletter, a flyer, a PDF or a calendar
        (.ics) — or paste a link. Everything found is proposed for review,
        and nothing is added until you say so.
      </p>

      <label className="import-drop">
        <input
          type="file"
          accept="image/*,application/pdf,text/plain,text/calendar,.ics"
          disabled={submit.isPending}
          onChange={(e) => {
            const file = e.target.files?.[0];
            if (file) submit.mutate(file);
            e.target.value = "";
          }}
        />
        <span>{submit.isPending ? "Reading it…" : "Choose a file"}</span>
      </label>

      {/* A calendar page, or an .ics behind a subscribe link. Fetched by the
          server, which is why it refuses anything on this network. */}
      <form
        className="import-link"
        onSubmit={(e) => {
          e.preventDefault();
          const trimmed = link.trim();
          if (trimmed) submitLink.mutate(trimmed);
        }}
      >
        <input
          value={link}
          aria-label="Link to a page or calendar"
          placeholder="…or paste a link to a page or .ics calendar"
          disabled={submitLink.isPending}
          onChange={(e) => setLink(e.target.value)}
        />
        <button className="btn" disabled={!link.trim() || submitLink.isPending}>
          {submitLink.isPending ? "Fetching…" : "Import link"}
        </button>
      </form>
      <ErrorNote error={submitLink.error} />

      {submit.isPending && (
        <p className="muted">
          A local model can take up to a minute on a photo. This page will
          update when it is done.
        </p>
      )}
      <ErrorNote error={submit.error} />

      {batch?.status === "failed" && (
        <div className="note note-error">
          <strong>Could not read that.</strong>
          <p>{batch.error}</p>
        </div>
      )}

      {batch && batch.status !== "failed" && (
        <section className="import-review">
          <header>
            <h2>
              {batch.items.length} {batch.items.length === 1 ? "proposal" : "proposals"}
            </h2>
            {/* The filename is provenance, not a title. Photos arrive from a
                phone called things like `758765239_1221129727713.jpg`, which
                as a heading is a wall of digits that pushes the actual count
                off the side of the screen. */}
            {(batch.original_filename || batch.model_name) && (
              <p className="muted import-source">
                {batch.original_filename}
                {batch.original_filename && batch.model_name ? " · " : ""}
                {batch.model_name
                  ? `read by ${batch.model_name} on ${batch.model_provider}`
                  : ""}
              </p>
            )}
          </header>

          {batch.items.length === 0 && (
            <EmptyState emoji="🔍">
              Nothing was found in that document.
            </EmptyState>
          )}

          {/* One document is usually one person's — a school calendar is for
              one child. Setting seventy-two rows one at a time is not a review,
              it is data entry, so the batch answer comes first and the per-row
              control is there to disagree with it. */}
          {reviewing && people.length > 0
            && batch.items.some((i) => PROFILED_KINDS.includes(i.kind)) && (
            <label className="import-all-profile">
              Put everything on
              <select
                defaultValue=""
                onChange={(e) =>
                  setProfile(
                    batch.items
                      .filter((i) => PROFILED_KINDS.includes(i.kind))
                      .map((i) => i.code),
                    e.target.value,
                  )
                }
              >
                <option value="">Nobody</option>
                {people.map((p) => (
                  <option key={p.id} value={p.id}>{p.label}</option>
                ))}
              </select>
            </label>
          )}

          {KIND_ORDER.filter((kind) => batch.items.some((i) => i.kind === kind)).map((kind) => (
            <div key={kind} className="import-group">
              <h3>{KIND_LABELS[kind] ?? kind}</h3>
              <ul>
                {batch.items
                  .filter((item) => item.kind === kind)
                  .map((item) => (
                    <li key={item.code} className={item.status === "failed" ? "is-failed" : ""}>
                      <label>
                        <input
                          type="checkbox"
                          checked={!!chosen[item.code]}
                          disabled={!reviewing}
                          onChange={(e) =>
                            setChosen((prev) => ({ ...prev, [item.code]: e.target.checked }))
                          }
                        />
                        <span className="import-summary">
                          {reviewing ? (
                            <input
                              className="import-edit"
                              defaultValue={String(item.payload.summary ?? "")}
                              onChange={(e) =>
                                setEdits((prev) => ({
                                  ...prev,
                                  [item.code]: { ...prev[item.code], summary: e.target.value },
                                }))
                              }
                            />
                          ) : (
                            String(item.payload.summary ?? "")
                          )}
                          <small>{describe(item)}</small>
                          {/* Provenance, so a wrong proposal is traceable to the
                              line it was read from rather than being a mystery.
                              Hidden when it merely repeats the title, which is
                              the common case for a headline event: quoting a
                              line back at somebody verbatim tells them nothing
                              and costs a row of screen. */}
                          {item.source_quote
                            && !sameText(item.source_quote,
                                         String(item.payload.summary ?? "")) && (
                            <small className="muted">“{item.source_quote}”</small>
                          )}
                          {item.error && <small className="error">{item.error}</small>}
                        </span>
                        {reviewing && people.length > 0
                          && PROFILED_KINDS.includes(item.kind) && (
                          <select
                            className="import-profile"
                            aria-label={`Profile for ${item.payload.summary ?? item.code}`}
                            value={profileOf(item)}
                            onChange={(e) => setProfile([item.code], e.target.value)}
                          >
                            <option value="">Nobody</option>
                            {people.map((p) => (
                              <option key={p.id} value={p.id}>{p.label}</option>
                            ))}
                          </select>
                        )}
                        {!item.preselected && reviewing && (
                          <span className="chip" title={`Confidence ${item.confidence}`}>
                            unsure
                          </span>
                        )}
                      </label>
                    </li>
                  ))}
              </ul>
            </div>
          ))}

          {reviewing && batch.items.length > 0 && (
            <div className="import-actions">
              <button
                className="primary"
                disabled={selectedCount === 0 || commit.isPending}
                onClick={() => commit.mutate()}
              >
                {commit.isPending ? "Adding…" : `Add ${selectedCount} selected`}
              </button>
              <button onClick={() => setBatch(null)}>Discard</button>
            </div>
          )}
          <ErrorNote error={commit.error} />

          {committed && (
            <div className="note">
              <strong>
                Added {committed.committed}
                {committed.failed > 0 ? `, ${committed.failed} could not be added` : ""}.
              </strong>
              <button onClick={() => undo.mutate()} disabled={undo.isPending}>
                {undo.isPending ? "Undoing…" : "Undo"}
              </button>
            </div>
          )}
          <ErrorNote error={undo.error} />
        </section>
      )}

      {/* Recovery path, not the main event — see the file header. */}
      {(recent.data?.batches?.length ?? 0) > 0 && (
        <section className="import-history">
          <h3>Earlier imports</h3>
          <ul>
            {recent.data!.batches.map((b) => (
              <li key={b.id}>
                <button
                  className="linkish"
                  onClick={async () => adopt(await api.get<Batch>(`/imports/${b.id}`))}
                >
                  {b.original_filename ?? `Import ${b.id}`}
                </button>
                <small className="muted">
                  {b.status}
                  {b.created_at ? ` · ${new Date(b.created_at).toLocaleDateString()}` : ""}
                </small>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
