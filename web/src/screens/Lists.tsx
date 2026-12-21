/*
 * Lists — one card per list, items with a circular check, inline add.
 *
 * Sections are the structure the frame has and this screen did not (#71). They
 * are derived server-side from the items that use them, so there is no way to
 * create an empty one and nothing here pretends otherwise: a section exists
 * because something is in it, and disappears when the last item leaves.
 *
 * Reordering is offered twice on purpose. Dragging is what a person reaches for
 * and what the device does; the move-up/move-down buttons are the same
 * operation for anyone on a keyboard, and they are what the tests drive, since
 * jsdom has no drag. Both call the one `move` mutation, so they cannot diverge.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, api, type ListItem, type TodoList } from "../api";
import {
  Dialog, EmptyState, ErrorNote, Fab, PageHead, tint,
} from "../components/ui";
import {
  AmazonMark, CheckIcon, ChevronLeft, ChevronRight, HarrisTeeterMark, TrashIcon,
} from "../components/icons";
import { CheckedSection } from "../components/CheckedSection";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import { asText, copy } from "../copyList";
import { AmazonDialog } from "../components/AmazonDialog";
import { HarrisTeeterDialog } from "../components/HarrisTeeterDialog";

/** Items in render order, grouped the way the server orders them. */
function bySection(items: ListItem[]): [string | null, ListItem[]][] {
  const groups = new Map<string | null, ListItem[]>();
  for (const item of items) {
    const key = item.section ?? null;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)!.push(item);
  }
  // Unsectioned first, then alphabetically — the order `/hq` renders and the
  // one `sections` comes back in.
  return [...groups.entries()].sort(([a], [b]) => {
    if (a === null) return -1;
    if (b === null) return 1;
    return a.localeCompare(b);
  });
}

export function ListsScreen() {
  const queryClient = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<TodoList | null>(null);
  /** Item ids ticked for a bulk action, per list. */
  const [selected, setSelected] = useState<Record<number, number[]>>({});
  // Which list is being sent to a shop, if any, and to which one.
  const [sending, setSending] = useState<TodoList | null>(null);
  const [sendingToHT, setSendingToHT] = useState<TodoList | null>(null);
  /*
   * What the last copy did (#241). A menu item that closes silently is
   * indistinguishable from one that failed, and `navigator.clipboard` is
   * *absent* outside a secure context rather than throwing — so the failure it
   * has to report is the quiet one.
   */
  const [copied, setCopied] = useState<string | null>(null);

  async function copyList(list: TodoList) {
    const ok = await copy(asText(list));
    setCopied(ok
      ? `Copied “${list.label}” — ${(list.items ?? []).length} items`
      : "Could not copy — the clipboard needs a secure (https) connection");
    window.setTimeout(() => setCopied(null), 4000);
  }

  const lists = useQuery({
    queryKey: ["lists"],
    queryFn: () => api.get<TodoList[]>("/lists"),
  });
  const invalidate = () => queryClient.invalidateQueries({ queryKey: ["lists"] });

  const toggle = useMutation({
    mutationFn: (item: ListItem) => api.patch(`/lists/items/${item.id}`, {
      status: item.status === "completed" ? "pending" : "completed",
    }),
    onSuccess: invalidate,
  });
  const removeItem = useMutation({
    mutationFn: (item: ListItem) => api.del(`/lists/items/${item.id}`),
    onSuccess: invalidate,
  });
  /** Place `item` after `after` (null = first) inside `section`. */
  const move = useMutation({
    mutationFn: ({ item, after, section }:
                 { item: ListItem; after: ListItem | null; section?: string | null }) =>
      api.post(`/lists/items/${item.id}/move`, {
        after_item_id: after?.id ?? null,
        ...(section === undefined ? {} : { section }),
      }),
    onSuccess: invalidate,
  });
  const bulkDestroy = useMutation({
    mutationFn: (ids: number[]) =>
      api.post("/lists/items/bulk_destroy", { item_ids: ids }),
    onSuccess: invalidate,
  });
  const bulkSection = useMutation({
    mutationFn: ({ ids, section }: { ids: number[]; section: string | null }) =>
      api.post("/lists/items/bulk_section", { item_ids: ids, section }),
    onSuccess: invalidate,
  });
  const clearCompleted = useMutation({
    mutationFn: (listId: number) => api.post(`/lists/${listId}/clear_completed`),
    onSuccess: invalidate,
  });
  const removeList = useMutation({
    mutationFn: (listId: number) => api.del(`/lists/${listId}`),
    onSuccess: invalidate,
  });

  const rows = lists.data ?? [];
  const pick = (listId: number, itemId: number) => setSelected({
    ...selected,
    [listId]: (selected[listId] ?? []).includes(itemId)
      ? (selected[listId] ?? []).filter((i) => i !== itemId)
      : [...(selected[listId] ?? []), itemId],
  });
  const clearPicks = (listId: number) =>
    setSelected({ ...selected, [listId]: [] });

  return (
    <>
      <PageHead title="Lists" />
      <ErrorNote error={lists.error ?? toggle.error ?? move.error
                        ?? bulkDestroy.error ?? bulkSection.error} />

      {/* Says what the copy did (#241). `role="status"` so it is announced
          rather than only seen — the clipboard gives no visible feedback of
          its own, and the failure case is silent by nature. */}
      {copied ? (
        <div className="banner" role="status">{copied}</div>
      ) : null}

      {rows.length === 0 && !lists.isLoading ? (
        <EmptyState
          emoji="📝"
          action={<button className="btn primary" onClick={() => setAdding(true)}>
            Add List
          </button>}
        >
          Shopping, to-dos, anything you keep track of.
        </EmptyState>
      ) : (
        <div className="grid-cards">
          {rows.map((list) => {
            const open = list.items.filter((i) => i.status !== "completed");
            const done = list.items.filter((i) => i.status === "completed");
            const picks = selected[list.id] ?? [];

            const Item = ({ item, siblings }:
                          { item: ListItem; siblings: ListItem[] }) => {
              const index = siblings.findIndex((s) => s.id === item.id);
              return (
                <div
                  className="row"
                  draggable
                  onDragStart={(e) => e.dataTransfer.setData("text/plain",
                                                             String(item.id))}
                  onDragOver={(e) => e.preventDefault()}
                  onDrop={(e) => {
                    e.preventDefault();
                    const dragged = Number(e.dataTransfer.getData("text/plain"));
                    const source = list.items.find((i) => i.id === dragged);
                    if (!source || source.id === item.id) return;
                    // Dropped *onto* a row means "take its place": land after
                    // the row above it in that section.
                    const above = index > 0 ? siblings[index - 1] : null;
                    move.mutate({ item: source, after: above,
                                  section: item.section ?? null });
                  }}
                >
                  <input
                    type="checkbox"
                    className="pickbox"
                    checked={picks.includes(item.id)}
                    aria-label={`Select ${item.label}`}
                    style={{ width: "auto" }}
                    onChange={() => pick(list.id, item.id)}
                  />
                  <button
                    className={`check${item.status === "completed" ? " done" : ""}`}
                    aria-label={item.status === "completed"
                      ? `Uncheck ${item.label}` : `Check ${item.label}`}
                    aria-pressed={item.status === "completed"}
                    onClick={() => toggle.mutate(item)}
                  >
                    {item.status === "completed"
                      ? <CheckIcon width={15} height={15} /> : null}
                  </button>
                  <div
                    className="grow title"
                    style={item.status === "completed"
                      ? { textDecoration: "line-through", color: "var(--text-faint)" }
                      : undefined}
                  >
                    {item.label}
                  </div>
                  <button
                    className="back" aria-label={`Move ${item.label} up`}
                    disabled={index <= 0}
                    onClick={() => move.mutate({
                      item, after: index >= 2 ? siblings[index - 2] : null })}
                  >
                    <ChevronLeft width={16} height={16}
                                 style={{ transform: "rotate(90deg)" }} />
                  </button>
                  <button
                    className="back" aria-label={`Move ${item.label} down`}
                    disabled={index < 0 || index >= siblings.length - 1}
                    onClick={() => move.mutate({ item, after: siblings[index + 1] })}
                  >
                    <ChevronRight width={16} height={16}
                                  style={{ transform: "rotate(90deg)" }} />
                  </button>
                  <button className="back" aria-label={`Delete ${item.label}`}
                          onClick={() => removeItem.mutate(item)}>
                    <TrashIcon width={16} height={16} />
                  </button>
                </div>
              );
            };

            return (
              <section key={list.id} className="card"
                       style={{ background: tint(list.color, 0.12) }}>
                <div className="row list-head"
                     style={{ background: "transparent", padding: 0 }}>
                  <div className="grow list-head-text">
                    <h3>{list.label}</h3>
                    <div className="sub">
                      {list.kind === "shopping" ? "Grocery" : "To-do"}
                      {" · "}
                      {open.length} open
                      {list.default_grocery_list ? " · Default grocery list" : ""}
                    </div>
                  </div>
                  {/* Shopping lists only: sending a to-do list to a shop is not
                      a thing anybody wants. Hidden rather than disabled when the
                      list is empty, because a button that cannot do anything is
                      just a question you have to answer. (`open` is the same
                      "has unchecked items" test, already computed above.) */}
                  {list.kind === "shopping" && open.length > 0 ? (
                    <>
                      {/* Marks alone. Two full names plus a menu do not fit
                          beside "Grocery · 6 open · Default grocery list" at
                          card width, and the logo is the recognisable part —
                          the name lives in the accessible label and the
                          tooltip, so nothing is lost to a screen reader. */}
                      <button className="btn shopbtn" title="Harris Teeter"
                              aria-label="Harris Teeter"
                              onClick={() => setSendingToHT(list)}>
                        <HarrisTeeterMark size={20} />
                      </button>
                      <button className="btn shopbtn" title="Amazon"
                              aria-label="Amazon"
                              onClick={() => setSending(list)}>
                        <AmazonMark size={20} />
                      </button>
                    </>
                  ) : null}
                  <OverflowMenu label={`Actions for ${list.label}`}>
                    {(close) => (
                      <>
                        <MenuItem icon={null}
                                  onClick={() => { close(); setEditing(list); }}>
                          Rename…
                        </MenuItem>
                        <MenuItem icon={null}
                                  onClick={() => { close(); copyList(list); }}>
                          Copy list
                        </MenuItem>
                        <MenuItem
                          icon={null}
                          onClick={() => { close(); clearCompleted.mutate(list.id); }}
                        >
                          Clear checked items
                        </MenuItem>
                        <MenuItem icon={null} danger
                                  onClick={() => { close(); removeList.mutate(list.id); }}>
                          Delete list
                        </MenuItem>
                      </>
                    )}
                  </OverflowMenu>
                </div>

                {picks.length ? (
                  <BulkBar
                    count={picks.length}
                    sections={list.sections}
                    onMove={(section) => {
                      bulkSection.mutate({ ids: picks, section });
                      clearPicks(list.id);
                    }}
                    onDelete={() => {
                      bulkDestroy.mutate(picks);
                      clearPicks(list.id);
                    }}
                    onCancel={() => clearPicks(list.id)}
                  />
                ) : null}

                <div className="stack" style={{ marginTop: 12 }}>
                  {open.length === 0 && done.length === 0 ? (
                    <div className="faint">Nothing on this list yet.</div>
                  ) : bySection(open).map(([section, items]) => (
                    <div key={section ?? "__none"}>
                      {section ? (
                        <h4 className="section-head">{section}</h4>
                      ) : null}
                      {items.map((item) => (
                        <Item key={item.id} item={item} siblings={items} />
                      ))}
                    </div>
                  ))}
                  <AddItem listId={list.id} sections={list.sections}
                           onAdded={invalidate} />
                </div>

                {/* Checked items leave the working list and collapse here. */}
                <CheckedSection count={done.length}>
                  {done.map((item) => <Item key={item.id} item={item}
                                            siblings={done} />)}
                </CheckedSection>
              </section>
            );
          })}
        </div>
      )}

      <Fab onClick={() => setAdding(true)} label="Add list" />

      {adding ? (
        <ListDialog onClose={() => setAdding(false)}
                    onSaved={() => { invalidate(); setAdding(false); }} />
      ) : null}
      {editing ? (
        <ListDialog editing={editing} onClose={() => setEditing(null)}
                    onSaved={() => { invalidate(); setEditing(null); }} />
      ) : null}

      {sendingToHT ? (
        <HarrisTeeterDialog list={sendingToHT}
                            onClose={() => setSendingToHT(null)}
                            onChanged={invalidate} />
      ) : null}

      {sending ? (
        <AmazonDialog list={sending} onClose={() => setSending(null)}
                      onChanged={invalidate} />
      ) : null}
    </>
  );
}

function BulkBar({ count, sections, onMove, onDelete, onCancel }: {
  count: number; sections?: string[];
  onMove: (section: string | null) => void;
  onDelete: () => void; onCancel: () => void;
}) {
  const [target, setTarget] = useState("");
  return (
    <div className="bulkbar" role="group" aria-label="Selected items">
      <span className="grow">{count} selected</span>
      <select aria-label="Move selected to section" value={target}
              onChange={(e) => {
                const value = e.target.value;
                setTarget("");
                if (value === "__none") onMove(null);
                else if (value) onMove(value);
              }}>
        <option value="">Move to…</option>
        <option value="__none">No section</option>
        {(sections ?? []).map((s) => <option key={s} value={s}>{s}</option>)}
      </select>
      <button className="btn" onClick={onDelete}>Delete</button>
      <button className="btn" onClick={onCancel}>Cancel</button>
    </div>
  );
}

function AddItem({ listId, sections, onAdded }:
                 { listId: number; sections?: string[]; onAdded: () => void }) {
  const [label, setLabel] = useState("");
  const [section, setSection] = useState("");
  const add = useMutation({
    mutationFn: () => api.post(`/lists/${listId}/items`, {
      label: label.trim(),
      // Blank means unsectioned; the server normalises either spelling.
      section: section.trim() || null,
    }),
    onSuccess: () => { setLabel(""); onAdded(); },
  });

  return (
    <form
      onSubmit={(e) => { e.preventDefault(); if (label.trim()) add.mutate(); }}
      style={{ display: "flex", gap: 8 }}
    >
      <input
        value={label}
        placeholder="Add an item…"
        aria-label="Add an item"
        onChange={(e) => setLabel(e.target.value)}
      />
      <input
        value={section}
        list={`sections-${listId}`}
        placeholder="Section"
        aria-label="Section"
        style={{ maxWidth: 120 }}
        onChange={(e) => setSection(e.target.value)}
      />
      {/* Existing sections as suggestions, still free text: a section is just
          the name its items carry, so typing a new one creates it. */}
      {/* Suggestions only. A payload without `sections` is not worth taking
          the whole screen down for, so this degrades to "type your own". */}
      <datalist id={`sections-${listId}`}>
        {(sections ?? []).map((s) => <option key={s} value={s} />)}
      </datalist>
      <button className="btn" disabled={!label.trim() || add.isPending}>Add</button>
    </form>
  );
}

function ListDialog({ editing, onClose, onSaved }: {
  editing?: TodoList; onClose: () => void; onSaved: () => void;
}) {
  const [label, setLabel] = useState(editing?.label ?? "");
  const [kind, setKind] = useState(editing?.kind ?? "shopping");
  const [isDefault, setIsDefault] = useState(
    editing?.default_grocery_list ?? false);

  const save = useMutation({
    mutationFn: () => {
      const body = { label: label.trim(), kind,
                     default_grocery_list: isDefault };
      return editing
        ? api.patch(`/lists/${editing.id}`, body)
        : api.post("/lists", body);
    },
    onSuccess: onSaved,
  });

  return (
    <Dialog title={editing ? "Edit list" : "New list"} onClose={onClose}>
      <div className="field">
        <label htmlFor="label">Name</label>
        <input id="label" value={label} autoFocus
               onChange={(e) => setLabel(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="kind">Kind</label>
        <select id="kind" value={kind} onChange={(e) => setKind(e.target.value)}>
          <option value="shopping">Grocery</option>
          <option value="to_do">To-do</option>
        </select>
      </div>
      {kind === "shopping" ? (
        <div className="field">
          <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <input type="checkbox" checked={isDefault} style={{ width: "auto" }}
                   onChange={(e) => setIsDefault(e.target.checked)} />
            Use this one for recipe ingredients
          </label>
        </div>
      ) : null}

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={!label.trim() || save.isPending}
                onClick={() => save.mutate()}>
          {save.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </Dialog>
  );
}
