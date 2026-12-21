/*
 * Who may email documents into the household (#138).
 *
 * The card leads with the *address* rather than the list, because an allowlist
 * is useless to somebody who does not know what it guards — and "where do I
 * send it?" is the first question anybody has about this feature.
 *
 * It also says when the mailbox is not configured at all. An empty list and a
 * switched-off poller look identical from the outside, and telling somebody to
 * add their address when nothing is polling would send them round a loop.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError } from "../api";
import { TrashIcon } from "./icons";
import { IconButton } from "./ui";

type Sender = {
  id: number; address: string; label: string | null; created_at: string | null;
};

type Senders = {
  senders: Sender[];
  import_address: string | null;
  mail_enabled: boolean;
};

export function InboundSenders() {
  const queryClient = useQueryClient();
  const [address, setAddress] = useState("");
  const [label, setLabel] = useState("");

  const senders = useQuery({
    queryKey: ["inbound_senders"],
    queryFn: () => api.get<Senders>("/inbound_senders"),
  });

  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: ["inbound_senders"] });

  const add = useMutation({
    mutationFn: () => api.post<Sender>("/inbound_senders", {
      address: address.trim(),
      label: label.trim() || null,
    }),
    onSuccess: () => { setAddress(""); setLabel(""); refresh(); },
  });

  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/inbound_senders/${id}`),
    onSuccess: refresh,
  });

  const data = senders.data;

  return (
    <section className="card">
      <h3>Email import</h3>

      {data?.mail_enabled === false ? (
        <div className="banner">
          No mailbox is configured, so nothing is being polled. Set{" "}
          <code>SKYLIGHT_MAIL_USERNAME</code> and{" "}
          <code>SKYLIGHT_MAIL_PASSWORD</code> on the server.
        </div>
      ) : null}

      {data?.import_address ? (
        <p className="faint" style={{ fontSize: 13 }}>
          Forward a newsletter, flyer or PDF to{" "}
          <strong><code>{data.import_address}</code></strong> and you will get a
          reply listing what was found. Reply to that with the lines you want to
          keep.
        </p>
      ) : null}

      <p className="faint" style={{ fontSize: 13 }}>
        Only these addresses may send. Anything else is ignored — nothing
        reaches your calendar either way, but this keeps the review queue yours.
      </p>

      {senders.isLoading ? <p className="faint">Loading…</p> : null}

      {(data?.senders.length ?? 0) > 0 ? (
        <ul className="stack" style={{ listStyle: "none", padding: 0, gap: 8 }}>
          {data!.senders.map((s) => (
            <li key={s.id} className="rowlink"
                style={{ display: "flex", alignItems: "center", gap: 10 }}>
              <span style={{ flex: 1 }}>
                <code>{s.address}</code>
                {s.label ? <span className="faint"> — {s.label}</span> : null}
              </span>
              <IconButton label={`Remove ${s.address}`}
                          icon={<TrashIcon />}
                          onClick={() => remove.mutate(s.id)} />
            </li>
          ))}
        </ul>
      ) : (
        !senders.isLoading && (
          <p className="faint" style={{ fontSize: 13 }}>
            Nobody yet — until an address is added here, every forwarded message
            is refused.
          </p>
        )
      )}

      <div className="field" style={{ marginTop: 14 }}>
        <label htmlFor="sender-address">Add an address</label>
        <input
          id="sender-address"
          type="email"
          placeholder="you@example.com"
          value={address}
          onChange={(e) => setAddress(e.target.value)}
        />
      </div>
      <div className="field">
        <label htmlFor="sender-label">Whose is it? (optional)</label>
        <input
          id="sender-label"
          placeholder="Jordan"
          value={label}
          onChange={(e) => setLabel(e.target.value)}
        />
      </div>

      {add.error ? (
        <div className="banner">
          {add.error instanceof ApiError ? add.error.message : "Could not add."}
        </div>
      ) : null}
      {remove.error ? (
        <div className="banner">
          {remove.error instanceof ApiError
            ? remove.error.message : "Could not remove."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn primary"
                disabled={!address.trim() || add.isPending}
                onClick={() => add.mutate()}>
          {/* Not "Allow": the device-permissions dialog on this same screen
              already has a button by that name, and two identical accessible
              names on one page is a problem for anyone navigating by them —
              which is exactly what the existing test was asserting. */}
          {add.isPending ? "Adding…" : "Add address"}
        </button>
      </div>
    </section>
  );
}
