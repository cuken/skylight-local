/*
 * Profiles — a top-level tab, not a settings sub-page.
 *
 * The flagship screen: "there is no way to add a profile" is the problem this
 * whole web app exists to solve, and deleting one is the operation with real
 * teeth behind it (six tables reference `categories.id`).
 */
import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, api, type Me, type Profile } from "../api";
import { Avatar, Dialog, EmptyState, ErrorNote, Fab, PageHead, tint } from "../components/ui";
import { TrashIcon } from "../components/icons";

const DEFAULT_COLOURS = [
  "#6E9BE0", "#C05B4D", "#6FC9A2", "#E5A263", "#B07FD0", "#E695B0",
  "#7FA8E8", "#8FBF5A",
];

type BuiltInAvatar = {
  name: string; label: string; kind: string;
  urls: { original: string; xl: string; large: string; medium: string; small: string };
};

/*
 * Pick a built-in avatar.
 *
 * The premium set is simply absent until the household turns the add-on on
 * from the frame — the server decides that, and the picker renders whatever it
 * is given rather than reimplementing the rule. So there is no greyed-out row
 * to explain here: either they are on offer or the feature is off.
 *
 * Uploading a photo stays the other way to do this, and wins when both are
 * used: a picture of an actual child beats a built-in avatar, and guessing the
 * other way round would be annoying.
 */
function AvatarPicker({ chosen, onChoose }: {
  chosen: string | null; onChoose: (name: string | null) => void;
}) {
  const avatars = useQuery({
    queryKey: ["avatars"],
    queryFn: () => api.get<BuiltInAvatar[]>("/avatars"),
  });

  if (avatars.isLoading) return <p className="faint">Loading avatars…</p>;
  if (avatars.error || !avatars.data?.length) return null;

  const groups: [string, BuiltInAvatar[]][] = [
    ["Characters", avatars.data.filter((a) => a.kind === "default")],
    ["Premium", avatars.data.filter((a) => a.kind === "disney")],
  ];

  return (
    <>
      {groups.map(([title, list]) => list.length === 0 ? null : (
        <div key={title} style={{ marginTop: 8 }}>
          <div className="faint" style={{ fontSize: 13, marginBottom: 6 }}>{title}</div>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            {list.map((a) => (
              <button
                key={a.name}
                type="button"
                aria-label={a.label}
                aria-pressed={chosen === a.name}
                title={a.label}
                onClick={() => onChoose(chosen === a.name ? null : a.name)}
                style={{
                  padding: 0, borderRadius: "50%", lineHeight: 0,
                  background: "transparent", border: "none", cursor: "pointer",
                  boxShadow: chosen === a.name ? "0 0 0 3px var(--text)" : undefined,
                }}
              >
                <img src={a.urls.medium} alt="" width={48} height={48}
                     style={{ display: "block", borderRadius: "50%" }} />
              </button>
            ))}
          </div>
        </div>
      ))}
    </>
  );
}

export function ProfilesScreen() {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState<Profile | "new" | null>(null);
  const [deleting, setDeleting] = useState<Profile | null>(null);

  const profiles = useQuery({
    queryKey: ["profiles"],
    queryFn: () => api.get<Profile[]>("/profiles"),
  });
  const me = useQuery({ queryKey: ["me"], queryFn: () => api.get<Me>("/me") });

  /**
   * May the signed-in person change this profile?
   *
   * Mirrors `services.profiles.may_manage` on the server. Duplicated
   * deliberately — the server is the authority and enforces it regardless, but
   * offering a button that is going to 403 is its own kind of lie.
   */
  const canManage = (profile: Profile) => {
    const caps = me.data?.capabilities ?? [];
    if (me.data?.profile?.id === profile.id) return true;   // yours
    if (caps.includes("manage_any_profile")) return true;   // break-glass
    if (profile.web_username) return false;                 // someone else's
    return caps.includes("manage_household");               // unclaimed
  };

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["profiles"] });
    queryClient.invalidateQueries({ queryKey: ["household"] });
    queryClient.invalidateQueries({ queryKey: ["me"] });
  };

  const rows = profiles.data ?? [];

  return (
    <>
      <PageHead title="Profiles" />
      <ErrorNote error={profiles.error} />

      {rows.length === 0 && !profiles.isLoading ? (
        <EmptyState
          emoji="🙂"
          action={
            <button className="btn primary" onClick={() => setEditing("new")}>
              Add Profile
            </button>
          }
        >
          Everyone in the household lives here.
        </EmptyState>
      ) : (
        <div className="grid-cards">
          {rows.map((profile) => (
            <div
              key={profile.id}
              className="card"
              style={{ background: tint(profile.color, 0.14) }}
            >
              <div className="row" style={{ background: "transparent", padding: 0 }}>
                <Avatar profile={profile} size={48} />
                <div className="grow">
                  <h3>
                    {profile.label}
                    {me.data?.profile?.id === profile.id ? (
                      <>
                        {/* The space is load-bearing. Without it the
                            accessible name runs together as "Tomyou", which
                            is what a screen reader announces. */}
                        {" "}
                        <span className="pill"
                              style={{ marginLeft: 8, fontSize: 11,
                                       background: "var(--surface-3)" }}>
                          you
                        </span>
                      </>
                    ) : null}
                  </h3>
                  <div className="sub">
                    {profile.web_username
                      ? `Signed in as ${profile.web_username}`
                      : "No account linked"}
                  </div>
                </div>
                {canManage(profile) ? (
                  <button
                    className="back"
                    title={`Delete ${profile.label}`}
                    aria-label={`Delete ${profile.label}`}
                    onClick={() => setDeleting(profile)}
                  >
                    <TrashIcon width={18} height={18} />
                  </button>
                ) : null}
              </div>
              <div className="actions" style={{ marginTop: 14 }}>
                {canManage(profile) ? (
                  <button className="btn" onClick={() => setEditing(profile)}>
                    Edit
                  </button>
                ) : (
                  <span className="faint" style={{ fontSize: 13 }}>
                    Only {profile.web_username} can change this
                  </span>
                )}
              </div>
            </div>
          ))}
        </div>
      )}

      <Fab onClick={() => setEditing("new")} label="Add profile" />

      {editing ? (
        <ProfileDialog
          profile={editing === "new" ? null : editing}
          canRelink={
            editing === "new" ||
            !editing.web_username ||
            me.data?.profile?.id === editing.id ||
            (me.data?.capabilities ?? []).includes("manage_any_profile")
          }
          onClose={() => setEditing(null)}
          onSaved={() => { invalidate(); setEditing(null); }}
        />
      ) : null}

      {deleting ? (
        <DeleteDialog
          profile={deleting}
          others={rows.filter((p) => p.id !== deleting.id)}
          onClose={() => setDeleting(null)}
          onDone={() => { invalidate(); setDeleting(null); }}
        />
      ) : null}
    </>
  );
}

function ProfileDialog({ profile, canRelink, onClose, onSaved }: {
  profile: Profile | null; canRelink: boolean;
  onClose: () => void; onSaved: () => void;
}) {
  const [label, setLabel] = useState(profile?.label ?? "");
  const [color, setColor] = useState(profile?.color ?? DEFAULT_COLOURS[0]);
  const [username, setUsername] = useState(profile?.web_username ?? "");
  const [avatar, setAvatar] = useState<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);

  const save = useMutation({
    mutationFn: async () => {
      // Sent even when blank: an empty string is how a link is removed.
      // Only sent when the link is editable: including it otherwise would be
      // rejected, and there is nothing to change anyway.
      const body: Record<string, unknown> = { label: label.trim(), color };
      if (canRelink) body.web_username = username.trim();
      const saved = profile
        ? await api.patch<Profile>(`/profiles/${profile.id}`, body)
        : await api.post<Profile>("/profiles", body);
      // An uploaded photo wins over a picked character: it is the more
      // specific intent, and a family that did both meant the photo.
      const file = fileInput.current?.files?.[0];
      if (file) await api.upload<Profile>(`/profiles/${saved.id}/avatar`, file);
      else if (avatar) await api.put<Profile>(`/profiles/${saved.id}/avatar`,
                                              { name: avatar });
      return saved;
    },
    onSuccess: onSaved,
  });

  return (
    <Dialog title={profile ? `Edit ${profile.label}` : "Add profile"} onClose={onClose}>
      <div className="field">
        <label htmlFor="label">Name</label>
        <input id="label" value={label} autoFocus
               onChange={(e) => setLabel(e.target.value)} />
      </div>

      <div className="field">
        <label>Colour</label>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          {DEFAULT_COLOURS.map((hex) => (
            <button
              key={hex}
              className="swatch"
              aria-label={hex}
              onClick={() => setColor(hex)}
              style={{
                background: hex,
                boxShadow: color === hex ? "0 0 0 2px var(--text)" : undefined,
              }}
            />
          ))}
          {/* Colour is free-form upstream, so a picker, not a fixed palette. */}
          <input type="color" value={color} aria-label="Custom colour"
                 onChange={(e) => setColor(e.target.value)}
                 style={{ width: 44, height: 34, padding: 2 }} />
        </div>
      </div>

      <div className="field">
        <label htmlFor="avatar">Picture</label>
        <input id="avatar" type="file" ref={fileInput}
               accept="image/png,image/jpeg,image/gif,image/webp" />
        <AvatarPicker chosen={avatar} onChoose={setAvatar} />
      </div>

      {canRelink ? (
        <div className="field">
          <label htmlFor="account">Sign-in account</label>
          <input id="account" value={username} placeholder="Nobody — leave blank"
                 onChange={(e) => setUsername(e.target.value)} />
          <div className="faint" style={{ fontSize: 13, marginTop: 6 }}>
            The username this person signs in with, so the app knows which
            profile is you. Most profiles are family members without an account
            and should be left blank. Clearing it releases the profile.
          </div>
        </div>
      ) : null}

      {save.error ? (
        <div className="banner">
          {save.error instanceof ApiError ? save.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button
          className="btn primary"
          disabled={!label.trim() || save.isPending}
          onClick={() => save.mutate()}
        >
          {save.isPending ? "Saving…" : "Save"}
        </button>
      </div>
    </Dialog>
  );
}

/**
 * Deleting a profile needs somewhere for its dependents to go.
 *
 * The server answers 409 with the counts when something still points at the
 * profile, so this shows that message rather than a generic failure — "3 chores
 * and 12 ledger entries" is actionable where "in use" is not.
 */
function DeleteDialog({ profile, others, onClose, onDone }: {
  profile: Profile; others: Profile[]; onClose: () => void; onDone: () => void;
}) {
  const [reassignTo, setReassignTo] = useState<number | "">("");
  // "move" hands everything to another profile; "unassign" leaves it owned by
  // nobody (#191). Reassignment is right for "Casey left, give her chores to
  // Riley" and wrong for a bucket that was never a person — its events are
  // the household's, not whoever happens to inherit them.
  const [what, setWhat] = useState<"move" | "unassign">("move");

  const remove = useMutation({
    mutationFn: () => {
      const query = what === "unassign"
        ? "?unassign=true"
        : (reassignTo ? `?reassign_to=${reassignTo}` : "");
      return api.del(`/profiles/${profile.id}${query}`);
    },
    onSuccess: onDone,
  });

  const conflict = remove.error instanceof ApiError
    && remove.error.code === "profile_in_use";
  // Distinct from the above, because unassigning harder will not fix it: star
  // history is the one thing that cannot belong to nobody, so the only way out
  // is naming a target.
  const ledgerBlocked = remove.error instanceof ApiError
    && remove.error.code === "ledger_needs_an_owner";

  return (
    <Dialog title={`Delete ${profile.label}?`} onClose={onClose}>
      {conflict || ledgerBlocked ? (
        <>
          <div className="banner">{(remove.error as ApiError).message}</div>
          <div className="field">
            <label htmlFor="what-happens">What happens to their things</label>
            <select
              id="what-happens"
              value={ledgerBlocked ? "move" : what}
              disabled={ledgerBlocked}
              onChange={(e) => setWhat(e.target.value as "move" | "unassign")}
            >
              <option value="move">Move them to another profile</option>
              <option value="unassign">Leave them unassigned</option>
            </select>
          </div>
          {what === "move" || ledgerBlocked ? (
            <div className="field">
              <label htmlFor="reassign">Move everything to</label>
              <select
                id="reassign"
                value={reassignTo}
                onChange={(e) => setReassignTo(Number(e.target.value) || "")}
              >
                <option value="">Choose a profile…</option>
                {others.map((other) => (
                  <option key={other.id} value={other.id}>{other.label}</option>
                ))}
              </select>
            </div>
          ) : (
            <p className="muted">
              Their chores become Up for Grabs, and their events and calendars
              stop being tied to anyone. Nothing is deleted.
            </p>
          )}
        </>
      ) : (
        <p className="muted" style={{ marginTop: 0 }}>
          Their events, chores, rewards and star history will be moved to another
          profile if anything still refers to them.
        </p>
      )}

      {remove.error && !conflict && !ledgerBlocked ? (
        <div className="banner">{(remove.error as Error).message}</div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button
          className="btn danger"
          disabled={remove.isPending
            || ((conflict || ledgerBlocked) && what === "move" && !reassignTo)}
          onClick={() => remove.mutate()}
        >
          {remove.isPending ? "Deleting…" : "Delete"}
        </button>
      </div>
    </Dialog>
  );
}
