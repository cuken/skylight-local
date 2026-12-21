/*
 * "Send to Harris Teeter" (#137), in the three steps the Amazon dialog
 * established (#122/#134/#135):
 *
 *   1. match    what does this list mean at your shop? Nothing is sent.
 *   2. review   ✕ anything wrong or unwanted, then add the rest to the cart.
 *   3. bought   I bought that cartful — tick exactly those off the list, and
 *               float everything else back to the top.
 *
 * The review step is not decoration. Amazon hands back a URL, so a bad guess
 * costs nothing until somebody opens it; here the household has *granted* us
 * cart access and a write is a real cart on Kroger's servers. Skylight does not
 * reach back into somebody's shopping to undo its own guess — so the only
 * honest place for "no, not that one" is before anything is sent.
 *
 * The setup states are ours alone, and are not interchangeable — each has a
 * different fix, so each gets its own answer instead of one "went wrong":
 *
 *   not_connected   sign in to Harris Teeter (a button that leaves the page)
 *   no_store        pick which shop (prices and stock are per-location)
 *   needs_reauth    the grant died; sign in again
 */
import { useEffect, useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";

import {
  ApiError, api, type HarrisTeeterMatch,
  type HarrisTeeterSent, type KrogerStatus, type KrogerStore, type TodoList,
} from "../api";
import { Dialog } from "./ui";

export function HarrisTeeterDialog({ list, onClose, onChanged }: {
  list: TodoList;
  onClose: () => void;
  onChanged: () => void;
}) {
  const status = useQuery({
    queryKey: ["krogerStatus"],
    queryFn: () => api.get<KrogerStatus>("/kroger/status"),
  });

  //: Item ids the household ✕'d. They never reach the cart call, which is the
  //: entire mechanism — there is no "remove from cart" to fall back on.
  const [rejected, setRejected] = useState<number[]>([]);

  const run = useMutation({
    mutationFn: () =>
      api.post<HarrisTeeterMatch>(`/lists/${list.id}/harristeeter`, {}),
  });

  const ready = Boolean(status.data?.connected && status.data?.store_id
                        && status.data?.status !== "needs_reauth");

  // Fires once, and only when it can succeed: the dialog exists because the
  // button was pressed, so asking again inside it would be asking twice — but
  // firing into a known-unconfigured state just to render its error would be
  // worse, since the setup panels below say the same thing better.
  useEffect(() => {
    if (ready && !run.isPending && !run.data && !run.error) run.mutate();
  }, [ready]);                                   // eslint-disable-line react-hooks/exhaustive-deps

  const pending = list.items.filter((i) => i.status !== "completed").length;
  const code = run.error instanceof ApiError ? run.error.code : null;

  return (
    <Dialog title={`Send ${list.label} to Harris Teeter`} onClose={onClose}>
      {status.isPending ? <div className="faint">Checking…</div> : null}

      {status.data && !status.data.configured ? (
        <div className="banner">
          This server has no Harris Teeter credentials configured, so there is
          nothing to connect to yet.
        </div>
      ) : null}

      {status.data?.configured && !status.data.connected ? (
        <Connect reason="Connect your Harris Teeter account to send lists straight
                         to your cart." />
      ) : null}

      {status.data?.connected && status.data.status === "needs_reauth" ? (
        <Connect reason="Harris Teeter needs to be connected again — the previous
                         sign-in has expired." />
      ) : null}

      {status.data?.connected && status.data.status !== "needs_reauth"
        && !status.data.store_id ? (
        <StorePicker onChosen={() => status.refetch()} />
      ) : null}

      {ready && run.isPending ? (
        <div className="faint">
          Matching {pending} {pending === 1 ? "item" : "items"} at{" "}
          {status.data?.store_name}…
        </div>
      ) : null}

      {/* A 409 here means the state changed under us — re-checking is more
          useful than an error, since the panels above can then say what to do. */}
      {run.error && code !== "not_connected" && code !== "no_store"
        && code !== "needs_reauth" ? (
        <div className="banner">
          {run.error instanceof ApiError
            ? run.error.message : "Could not reach Harris Teeter."}
        </div>
      ) : null}

      {run.data ? (
        <Review listId={list.id} match={run.data} rejected={rejected}
                onReject={(id) => setRejected((prior) => [...prior, id])}
                onClose={onClose} onChanged={onChanged} />
      ) : (
        <div className="actions">
          <button className="btn" onClick={onClose}>Close</button>
        </div>
      )}
    </Dialog>
  );
}

/** Leaves the page for Kroger's sign-in, and comes back to Settings. */
function Connect({ reason }: { reason: string }) {
  const start = useMutation({
    mutationFn: () => api.post<{ authorize_url: string }>("/kroger/connect"),
    onSuccess: (data) => { window.location.href = data.authorize_url; },
  });

  return (
    <>
      <div className="faint">{reason}</div>
      {start.error ? (
        <div className="banner">
          {start.error instanceof ApiError
            ? start.error.message : "Could not start the sign-in."}
        </div>
      ) : null}
      <div className="stack" style={{ marginTop: 10 }}>
        <button className="btn primary" disabled={start.isPending}
                onClick={() => start.mutate()}>
          {start.isPending ? "Opening…" : "Connect Harris Teeter"}
        </button>
      </div>
    </>
  );
}

/**
 * Which shop, found by ZIP.
 *
 * The ZIP is a means of finding the store and is not kept — the `locationId` is
 * the setting, because price, size and stock are all per-location.
 */
function StorePicker({ onChosen }: { onChosen: () => void }) {
  const [zip, setZip] = useState("");
  const [asked, setAsked] = useState("");

  const stores = useQuery({
    queryKey: ["krogerStores", asked],
    queryFn: () => api.get<KrogerStore[]>(
      `/kroger/stores?zip_code=${encodeURIComponent(asked)}`),
    enabled: asked.length >= 5,
  });

  const choose = useMutation({
    mutationFn: (store: KrogerStore) => api.put("/kroger/store", {
      location_id: store.location_id, name: store.name }),
    onSuccess: onChosen,
  });

  return (
    <>
      <div className="faint">
        Which Harris Teeter do you shop at? Prices and what is in stock are
        different at every store.
      </div>

      <form
        style={{ display: "flex", gap: 8, marginTop: 10 }}
        onSubmit={(e) => { e.preventDefault(); setAsked(zip.trim()); }}
      >
        <input value={zip} inputMode="numeric" aria-label="ZIP code"
               placeholder="ZIP code" maxLength={5}
               onChange={(e) => setZip(e.target.value)} />
        <button className="btn" disabled={zip.trim().length < 5}>Find</button>
      </form>

      {stores.error ? (
        <div className="banner">
          {stores.error instanceof ApiError
            ? stores.error.message : "Could not look up stores."}
        </div>
      ) : null}

      {stores.data?.length === 0 ? (
        <div className="faint" style={{ marginTop: 8 }}>
          No Harris Teeter near that ZIP.
        </div>
      ) : null}

      <div className="stack" style={{ marginTop: 8 }}>
        {(stores.data ?? []).map((store) => (
          <button key={store.location_id} className="btn"
                  disabled={choose.isPending}
                  onClick={() => choose.mutate(store)}>
            <span className="grow" style={{ textAlign: "left" }}>
              {store.name}
              <span className="sub" style={{ display: "block" }}>
                {store.address}
              </span>
            </span>
          </button>
        ))}
      </div>
    </>
  );
}

function Review({ listId, match, rejected, onReject, onClose, onChanged }: {
  listId: number;
  match: HarrisTeeterMatch;
  rejected: number[];
  onReject: (itemId: number) => void;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [sent, setSent] = useState<HarrisTeeterSent | null>(null);

  const keeping = match.items.filter(
    (i) => i.status === "matched" && !rejected.includes(i.item_id));
  //: Everything that will still be on the list afterwards: what never matched,
  //: and what was ✕'d. Both are things you still have to buy.
  const leftovers = match.items.filter(
    (i) => i.status !== "matched" || rejected.includes(i.item_id));

  const floatToTop = (itemId: number) =>
    api.post(`/lists/items/${itemId}/move`, { after_item_id: null });

  const send = useMutation({
    mutationFn: () => api.post<HarrisTeeterSent>(
      `/lists/${listId}/harristeeter/cart`,
      { picks: keeping.map((i) => ({ upc: i.upc, quantity: i.quantity ?? 1 })) }),
    onSuccess: (data) => { setSent(data); onChanged(); },
  });

  const bought = useMutation({
    mutationFn: async () => {
      await api.post("/lists/items/bulk_status", {
        item_ids: keeping.map((i) => i.item_id),
        status: "completed",
      });
      // Reverse order on purpose: each call puts one item first, so floating
      // them front-to-back would land them in the list backwards.
      for (const item of [...leftovers].reverse()) await floatToTop(item.item_id);
    },
    onSuccess: () => { onChanged(); onClose(); },
  });

  const busy = send.isPending || bought.isPending;
  const error = send.error ?? bought.error;

  return (
    <>
      <div className="banner" style={{ background: "transparent" }}>
        {sent
          ? `Added ${sent.added} ${sent.added === 1 ? "item" : "items"} to your `
            + `cart at ${match.store}.`
          : keeping.length === 0
            ? `Nothing to send to ${match.store}.`
            : `Check these ${keeping.length} before they go in your cart at `
              + `${match.store}.`}
      </div>

      {error ? (
        <div className="banner">
          {error instanceof ApiError ? error.message : "Could not reach Harris Teeter."}
        </div>
      ) : null}

      <ul className="stack" style={{ listStyle: "none", padding: 0 }}>
        {keeping.map((item) => (
          <li key={item.item_id} className="row">
            <div className="grow">
              <div className="title">
                {item.label}
                {item.quantity && item.quantity > 1
                  ? <span className="pill" style={{ marginLeft: 6 }}>
                      ×{item.quantity}
                    </span>
                  : null}
              </div>
              <div className="sub">
                {item.title}{item.size ? ` · ${item.size}` : ""}
              </div>
              {/* Why this jar and not another. Shown only when there was a
                  judgement to explain — a plain catalogue hit needs no note,
                  and a household that can see the reasoning can correct it. */}
              {item.chosen_by === "model" && item.why ? (
                <div className="faint" style={{ fontSize: 12 }}>
                  picked for you — {item.why}
                </div>
              ) : null}
              {/* The store has nothing in the size or type asked for. Said
                  here because this is the screen where saying no is free —
                  once it is in the cart we cannot take it out (#161). */}
              {item.caution ? (
                <div className="sub" style={{ color: "var(--warn, #c80)" }}>
                  {item.caution}
                </div>
              ) : null}
            </div>
            {item.price ? <span className="pill">{item.price}</span> : null}
            {/* Only before sending. Afterwards it would be a lie: we cannot
                take anything back out of a Kroger cart, and a button that
                looks like it can is worse than not having one. */}
            {!sent ? (
              <button className="back" disabled={busy}
                      aria-label={`Do not add ${item.label}`}
                      title="Wrong match, or not wanted"
                      onClick={() => onReject(item.item_id)}>
                ✕
              </button>
            ) : null}
          </li>
        ))}
      </ul>

      {leftovers.length ? (
        <>
          {/* Shown, never hidden: a list that silently drops what it could not
              find is one you cannot trust to be complete (#122). */}
          <div className="faint" style={{ marginTop: 10 }}>
            {sent ? "Still on your list:" : "Not going in the cart:"}
          </div>
          <ul className="stack" style={{ listStyle: "none", padding: 0 }}>
            {leftovers.map((item) => (
              <li key={item.item_id} className="row">
                <div className="grow">
                  <div className="title">{item.label}</div>
                  <div className="sub">
                    {rejected.includes(item.item_id)
                      ? "You said no to this match."
                      : item.detail ?? "No match."}
                  </div>
                </div>
              </li>
            ))}
          </ul>
        </>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose} disabled={busy}>
          {sent ? "Done" : "Cancel"}
        </button>

        {!sent ? (
          <button className="btn primary" disabled={busy || keeping.length === 0}
                  onClick={() => send.mutate()}>
            {send.isPending ? "Adding…" : `Add ${keeping.length} to cart`}
          </button>
        ) : (
          <>
            <a className="btn" href={sent.cart_url}
               target="_blank" rel="noreferrer noopener">
              Open cart
            </a>
            {/* The rule this lives or dies by: never tick off something that
                was not in the cart. Nineteen of twenty bought means the
                twentieth is the first line on the list afterwards (#135). */}
            <button className="btn primary" disabled={busy}
                    onClick={() => bought.mutate()}>
              {bought.isPending ? "Ticking off…" : `Bought these ${keeping.length}`}
            </button>
          </>
        )}
      </div>
    </>
  );
}
