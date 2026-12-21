/*
 * "Send to Amazon" — the result of `POST /lists/{id}/amazon`, and the
 * reconciliation that follows it.
 *
 * The server resolves each item to a product and hands back a URL that adds all
 * of them to the cart at once (#122). It holds no Amazon credentials, so the
 * last step is deliberately the person's: they open the link on a device where
 * they are already signed in, and Amazon shows them the cart.
 *
 * The dialog therefore leads with the cart button and then shows its work —
 * matching is a guess made from a search page, and a guess you cannot see is one
 * you cannot correct. Two corrections are offered:
 *
 *   ✕        this match is wrong. Drop it from the cart, put the item back at
 *            the top of the list (#134).
 *   Bought   I bought that cartful. Tick off exactly what was in it, and float
 *            everything that did not make it to the top (#135).
 *
 * The rule the second one lives or dies by: **never tick off something that was
 * not in the cart.** Nineteen of twenty bought means the twentieth is the first
 * line on the list afterwards, not a checked box nobody notices.
 */
import { useEffect, useState } from "react";
import { useMutation } from "@tanstack/react-query";

import {
  ApiError, api, type AmazonHandoff, type AmazonItem, type TodoList,
} from "../api";
import { Dialog } from "./ui";

export function AmazonDialog({ list, onClose, onChanged }: {
  list: TodoList;
  onClose: () => void;
  onChanged: () => void;
}) {
  const run = useMutation({
    mutationFn: () => api.post<AmazonHandoff>(`/lists/${list.id}/amazon`, {}),
  });

  // Fires once on open: the dialog exists *because* the button was pressed, so
  // making someone press a second one inside it would be asking twice.
  useEffect(() => { run.mutate(); }, []);           // eslint-disable-line react-hooks/exhaustive-deps

  const pending = list.items.filter((i) => i.status !== "completed").length;

  return (
    <Dialog title={`Send ${list.label} to Amazon`} onClose={onClose}>
      {run.isPending ? (
        <div className="faint">
          Looking up {pending} {pending === 1 ? "item" : "items"} on Amazon…
        </div>
      ) : null}

      {run.error ? (
        <div className="banner">
          {run.error instanceof ApiError
            ? run.error.message
            : "Could not reach Amazon."}
        </div>
      ) : null}

      {run.data ? (
        <Result listId={list.id} result={run.data}
                onClose={onClose} onChanged={onChanged} />
      ) : (
        <div className="actions">
          <button className="btn" onClick={onClose}>Close</button>
        </div>
      )}
    </Dialog>
  );
}

function Result({ listId, result, onClose, onChanged }: {
  listId: number;
  result: AmazonHandoff;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [rejected, setRejected] = useState<number[]>([]);
  const [cartUrls, setCartUrls] = useState<string[]>(result.cart_urls);

  const matched = result.items.filter(
    (i) => i.status === "matched" && !rejected.includes(i.item_id));
  const leftovers = result.items.filter(
    (i) => i.status !== "matched" || rejected.includes(i.item_id));

  // Amazon throttles bursts, and a throttled lookup looks exactly like "nothing
  // matched" unless it is called out — which would send someone hunting for
  // products that are right there.
  const refused = result.items.length > 0
    && result.items.every((i) => i.status === "blocked");

  /** Float an item to the top of its section, leaving it pending. */
  const floatToTop = (itemId: number) =>
    api.post(`/lists/items/${itemId}/move`, { after_item_id: null });

  const reject = useMutation({
    mutationFn: async (item: AmazonItem) => {
      const keep = matched.filter((i) => i.item_id !== item.item_id);
      // Rebuild server-side rather than editing the URL here: the associate
      // tag, the ASIN numbering and the length splitting have exactly one
      // implementation, and it is not this one (#134).
      const rebuilt = await api.post<{ cart_urls: string[] }>(
        `/lists/${listId}/amazon/cart`,
        { asins: keep.map((i) => i.asin).filter(Boolean) });
      await floatToTop(item.item_id);
      return { itemId: item.item_id, cartUrls: rebuilt.cart_urls };
    },
    onSuccess: ({ itemId, cartUrls: urls }) => {
      setRejected((prior) => [...prior, itemId]);
      setCartUrls(urls);
      onChanged();
    },
  });

  const bought = useMutation({
    mutationFn: async () => {
      await api.post("/lists/items/bulk_status", {
        item_ids: matched.map((i) => i.item_id),
        status: "completed",
      });
      // Reverse order on purpose: each call puts one item first, so floating
      // them front-to-back would land them in the list backwards.
      for (const item of [...leftovers].reverse()) {
        if (!rejected.includes(item.item_id)) await floatToTop(item.item_id);
      }
    },
    onSuccess: () => { onChanged(); onClose(); },
  });

  const busy = reject.isPending || bought.isPending;

  return (
    <>
      {refused && result.search_enabled ? (
        <div className="banner">
          Amazon turned the lookup away — it rate-limits bursts of searches.
          Try again in a minute; the items below can still be added one at a
          time in the meantime.
        </div>
      ) : null}

      {!result.search_enabled ? (
        <div className="banner">
          Product lookup is off, so there is no single cart link — the items
          below can still be added one at a time.
        </div>
      ) : null}

      {reject.error || bought.error ? (
        <div className="banner">
          {(reject.error ?? bought.error) instanceof ApiError
            ? (reject.error ?? bought.error as ApiError).message
            : "That did not save. Nothing was changed."}
        </div>
      ) : null}

      {cartUrls.length > 0 ? (
        <div className="stack" style={{ gap: 8 }}>
          {cartUrls.map((url, index) => (
            <a key={url} className="btn primary" href={url}
               target="_blank" rel="noreferrer noopener">
              {/* Usually one. A list long enough to exceed what a browser will
                  carry in a URL is split, and both halves have to be opened. */}
              {cartUrls.length === 1
                ? `Add ${matched.length} to Amazon cart`
                : `Add to cart (${index + 1} of ${cartUrls.length})`}
            </a>
          ))}
          <div className="faint" style={{ fontSize: 13 }}>
            Opens Amazon signed in as you. Nothing is bought until you check out.
          </div>
        </div>
      ) : null}

      {result.items.length === 0 ? (
        <div className="faint">Nothing on this list to send.</div>
      ) : null}

      {matched.length > 0 ? (
        <>
          <div className="row" style={{ background: "transparent", padding: 0,
                                        marginTop: 14 }}>
            <div className="grow sub">In the cart</div>
            {/* The count is in the label on purpose: "Bought all" reads as a
                claim about the whole list, and it is not one. */}
            <button className="btn" disabled={busy}
                    onClick={() => bought.mutate()}>
              {bought.isPending ? "Ticking off…" : `Bought these ${matched.length}`}
            </button>
          </div>

          <ul className="stack" style={{ listStyle: "none", padding: 0 }}>
            {matched.map((item) => (
              <li key={item.item_id} className="row">
                <div className="grow">
                  <div className="title">{item.label}</div>
                  <div className="sub">{item.title}</div>
                  {/* Why this one and not the first result. Shown only when
                      there was a judgement to explain — a plain ranking hit
                      needs no note, and a household that can see the reasoning
                      can correct it (#131). */}
                  {item.chosen_by === "model" && item.why ? (
                    <div className="faint" style={{ fontSize: 12 }}>
                      picked for you — {item.why}
                    </div>
                  ) : null}
                </div>
                {item.price ? <div className="faint">{item.price}</div> : null}
                <button className="back" disabled={busy}
                        aria-label={`Not a match: ${item.label}`}
                        title="Wrong match — keep it on the list"
                        onClick={() => reject.mutate(item)}>
                  ✕
                </button>
              </li>
            ))}
          </ul>
        </>
      ) : null}

      {leftovers.length > 0 ? (
        <div style={{ marginTop: 14 }}>
          <div className="sub" style={{ marginBottom: 6 }}>
            {leftovers.length} staying on the list — add {leftovers.length === 1
              ? "it" : "them"} yourself:
          </div>
          <ul className="stack" style={{ listStyle: "none", padding: 0 }}>
            {leftovers.map((item) => (
              <li key={item.item_id} className="row">
                <div className="grow title">{item.label}</div>
                {item.add_url ? (
                  <a className="btn" href={item.add_url}
                     target="_blank" rel="noreferrer noopener">Search</a>
                ) : null}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose} disabled={busy}>Close</button>
      </div>
    </>
  );
}
