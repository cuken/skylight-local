/*
 * The Magic Import mailbox, editable rather than redeployed (#148).
 *
 * Two things this card has to be honest about, because both are invisible
 * otherwise:
 *
 *   - **Where the settings came from.** A deployment configured by environment
 *     variable looks identical to one configured here until you try to change
 *     it, so the card says which, and that saving takes over from the
 *     environment.
 *   - **Whether polling is actually working.** "Saved" and "working" are
 *     different claims. `last_polled_at` is the one that means the credential
 *     is still good, and `status` is what says why it stopped if it did.
 *
 * The password is write-only: it is never sent back, so the field is always
 * blank and saving requires re-entering it. That is the correct trade for a
 * credential that reads every message sent to the household.
 */
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError } from "../api";

type Mailbox = {
  configured: boolean;
  source: "stored" | "environment" | "none";
  username: string | null;
  imap_host: string | null; imap_port: number | null;
  smtp_host: string | null; smtp_port: number | null;
  address: string | null; folder: string | null;
  enabled: boolean;
  status: string | null;
  last_error: string | null;
  last_polled_at: string | null;
  credentials_encrypted: boolean;
};

export function MailboxSettings() {
  const queryClient = useQueryClient();
  const mailbox = useQuery({
    queryKey: ["mailbox"],
    queryFn: () => api.get<Mailbox>("/mailbox"),
  });

  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [address, setAddress] = useState("");
  const [imapHost, setImapHost] = useState("imap.gmail.com");
  const [smtpHost, setSmtpHost] = useState("smtp.gmail.com");

  // Prefill from whatever is in force, including the environment, so editing
  // starts from the current arrangement rather than from blank defaults that
  // would quietly change the host.
  useEffect(() => {
    const d = mailbox.data;
    if (!d) return;
    setUsername((u) => u || d.username || "");
    setAddress((a) => a || d.address || "");
    if (d.imap_host) setImapHost((h) => (h === "imap.gmail.com" ? d.imap_host! : h));
    if (d.smtp_host) setSmtpHost((h) => (h === "smtp.gmail.com" ? d.smtp_host! : h));
  }, [mailbox.data]);

  const save = useMutation({
    mutationFn: () => api.put<Mailbox>("/mailbox", {
      username: username.trim(),
      password,
      address: address.trim() || null,
      imap_host: imapHost.trim(),
      smtp_host: smtpHost.trim(),
    }),
    onSuccess: () => {
      setPassword("");
      queryClient.invalidateQueries({ queryKey: ["mailbox"] });
      queryClient.invalidateQueries({ queryKey: ["inbound_senders"] });
    },
  });

  const forget = useMutation({
    mutationFn: () => api.del("/mailbox"),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["mailbox"] }),
  });

  const d = mailbox.data;

  return (
    <section className="card">
      <h3>Import mailbox</h3>

      {d && !d.credentials_encrypted ? (
        <div className="banner">
          <code>SKYLIGHT_SECRET_KEY</code> is not set, so a password cannot be
          stored — it would sit in plaintext in every backup. Set it on the
          server first.
        </div>
      ) : null}

      {d?.source === "environment" ? (
        <p className="faint" style={{ fontSize: 13 }}>
          Currently set by the server's environment as{" "}
          <code>{d.username}</code>. Saving here takes over from that.
        </p>
      ) : null}

      {d?.source === "none" ? (
        <p className="faint" style={{ fontSize: 13 }}>
          No mailbox yet, so nothing is being polled and forwarded documents go
          nowhere.
        </p>
      ) : null}

      {d?.status === "needs_credential" ? (
        <div className="banner">
          Polling stopped: {d.last_error ?? "the mailbox refused the password."}{" "}
          Gmail expires app passwords — generate a new one and save it here.
        </div>
      ) : null}

      {d?.source === "stored" && d.last_polled_at ? (
        <p className="faint" style={{ fontSize: 13 }}>
          Last checked {new Date(d.last_polled_at).toLocaleString()}.
        </p>
      ) : null}

      <div className="field" style={{ marginTop: 12 }}>
        <label htmlFor="mb-user">Mailbox address</label>
        <input id="mb-user" type="email" value={username}
               placeholder="something@gmail.com"
               onChange={(e) => setUsername(e.target.value)} />
      </div>

      <div className="field">
        <label htmlFor="mb-pass">App password</label>
        <input id="mb-pass" type="password" value={password}
               autoComplete="new-password"
               placeholder={d?.source === "stored" ? "unchanged" : ""}
               onChange={(e) => setPassword(e.target.value)} />
        <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
          For Gmail this is an app password, not the account password — created
          at myaccount.google.com/apppasswords with 2-step verification on. It
          is never shown again after saving.
        </div>
      </div>

      <div className="field">
        <label htmlFor="mb-addr">Address people send to</label>
        <input id="mb-addr" value={address}
               placeholder="import@example.family"
               onChange={(e) => setAddress(e.target.value)} />
        <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
          Leave blank to use the mailbox itself. A custom domain forwarding here
          works as long as it keeps the <code>+tag</code> on replies.
        </div>
      </div>

      <details style={{ marginTop: 6 }}>
        <summary className="faint" style={{ fontSize: 13 }}>Servers</summary>
        <div className="field" style={{ marginTop: 10 }}>
          <label htmlFor="mb-imap">IMAP host</label>
          <input id="mb-imap" value={imapHost}
                 onChange={(e) => setImapHost(e.target.value)} />
        </div>
        <div className="field">
          <label htmlFor="mb-smtp">SMTP host</label>
          <input id="mb-smtp" value={smtpHost}
                 onChange={(e) => setSmtpHost(e.target.value)} />
        </div>
      </details>

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        {save.isSuccess && !save.isPending ? (
          <span className="faint">Signed in and saved</span>
        ) : null}
        {d?.source === "stored" ? (
          <button className="btn" disabled={forget.isPending}
                  onClick={() => forget.mutate()}>
            {forget.isPending ? "Removing…" : "Forget"}
          </button>
        ) : null}
        <button className="btn primary"
                disabled={!username.trim() || !password || save.isPending
                          || d?.credentials_encrypted === false}
                onClick={() => save.mutate()}>
          {/* Says what it does: the server logs in over IMAP and SMTP before
              storing anything, so this is not a blind save. */}
          {save.isPending ? "Signing in…" : "Check and save"}
        </button>
      </div>
    </section>
  );
}
