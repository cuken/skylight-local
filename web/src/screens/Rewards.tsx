/*
 * Rewards — one card per profile, tinted to that profile.
 *
 * Each reward shows progress toward its cost (`0/5`) rather than a bare price,
 * and the star count sits in a pill next to the name. Give/Remove Stars are in
 * the toolbar, matching the real product.
 *
 * The ledger view at the bottom is the first place anywhere that the star
 * history has ever been visible — the append-only ledger is the whole design,
 * and until now only a derived balance was readable.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  ApiError, api, type Balance, type Profile, type Reward,
} from "../api";
import {
  Avatar, Dialog, EmptyState, ErrorNote, Fab, IconButton, PageHead, Progress, tint,
} from "../components/ui";
import { MenuItem, OverflowMenu } from "../components/OverflowMenu";
import { StarIcon } from "../components/icons";

interface LedgerEntry {
  id: number;
  delta: number;
  reason: string | null;
  created_at: string;
}

export function RewardsScreen() {
  const queryClient = useQueryClient();
  const [adjusting, setAdjusting] = useState<"give" | "remove" | null>(null);
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<Reward | null>(null);
  const [historyFor, setHistoryFor] = useState<Profile | null>(null);

  const profiles = useQuery({
    queryKey: ["profiles"], queryFn: () => api.get<Profile[]>("/profiles"),
  });
  const rewards = useQuery({
    queryKey: ["rewards"], queryFn: () => api.get<Reward[]>("/rewards"),
  });
  const balances = useQuery({
    queryKey: ["balances"], queryFn: () => api.get<Balance[]>("/reward_points"),
  });

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["rewards"] });
    queryClient.invalidateQueries({ queryKey: ["balances"] });
    queryClient.invalidateQueries({ queryKey: ["ledger"] });
  };

  const redeem = useMutation({
    mutationFn: ({ reward, profileId }: { reward: Reward; profileId: number }) =>
      api.post(`/rewards/${reward.id}/redeem`, { category_id: profileId }),
    onSuccess: invalidate,
  });

  const unredeem = useMutation({
    mutationFn: ({ reward, profileId }: { reward: Reward; profileId: number }) =>
      api.post(`/rewards/${reward.id}/unredeem`, { category_id: profileId }),
    onSuccess: invalidate,
  });
  const removeReward = useMutation({
    mutationFn: (reward: Reward) => api.del(`/rewards/${reward.id}`),
    onSuccess: invalidate,
  });

  const people = profiles.data ?? [];
  const allRewards = rewards.data ?? [];
  const balanceOf = (id: number) =>
    balances.data?.find((b) => b.category_id === id)?.current_point_balance ?? 0;

  return (
    <>
      <PageHead title="Rewards">
        <IconButton icon={<StarIcon />} label="Give Stars"
                    onClick={() => setAdjusting("give")} />
        <IconButton
          icon={<StarIcon style={{ opacity: 0.6 }} />}
          label="Remove Stars"
          onClick={() => setAdjusting("remove")}
        />
      </PageHead>

      <ErrorNote error={rewards.error ?? redeem.error ?? unredeem.error
                        ?? removeReward.error} />

      {people.length === 0 ? (
        <EmptyState emoji="🙂">Add a profile — stars belong to someone.</EmptyState>
      ) : (
        <div className="grid-cards">
          {people.map((person) => {
            const balance = balanceOf(person.id);
            // A reward with no profile is available to everyone.
            const theirs = allRewards.filter(
              (r) => r.category_id === person.id || r.category_id === null);
            return (
              <section key={person.id} className="card"
                       style={{ background: tint(person.color, 0.14) }}>
                <div className="row" style={{ background: "transparent", padding: 0 }}>
                  <Avatar profile={person} size={44} />
                  <div className="grow">
                    <h3>{person.label}</h3>
                    <span className="pill"
                          style={{ background: tint(person.color, 0.4) }}>
                      ⭐ {balance}
                    </span>
                  </div>
                  <button className="btn" onClick={() => setHistoryFor(person)}>
                    History
                  </button>
                </div>

                <div className="stack" style={{ marginTop: 14 }}>
                  {theirs.length === 0 ? (
                    <div className="faint">No rewards yet.</div>
                  ) : theirs.map((reward) => (
                    <div key={reward.id} className="row"
                         style={{ background: "var(--surface-2)", display: "block" }}>
                      <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                        <div className="grow title">
                          {reward.emoji_icon ? `${reward.emoji_icon} ` : ""}
                          {reward.name}
                        </div>
                        <button
                          className="btn primary"
                          disabled={balance < reward.point_value || redeem.isPending}
                          onClick={() =>
                            redeem.mutate({ reward, profileId: person.id })}
                        >
                          Redeem
                        </button>
                        <OverflowMenu label={`Actions for ${reward.name}`}>
                          {(close) => (
                            <>
                              <MenuItem icon={null}
                                        onClick={() => { close(); setEditing(reward); }}>
                                Edit…
                              </MenuItem>
                              {/*
                                Undo goes back to the person the stars came
                                from, which is this column — a reward shared
                                across profiles was redeemed by one of them.
                              */}
                              <MenuItem
                                icon={null}
                                onClick={() => {
                                  close();
                                  unredeem.mutate({ reward, profileId: person.id });
                                }}
                              >
                                Undo a redemption
                              </MenuItem>
                              <MenuItem icon={null} danger
                                        onClick={() => { close();
                                                         removeReward.mutate(reward); }}>
                                Delete
                              </MenuItem>
                            </>
                          )}
                        </OverflowMenu>
                      </div>
                      <div style={{ marginTop: 8 }}>
                        <Progress
                          completed={Math.min(balance, reward.point_value)}
                          total={reward.point_value}
                          color={person.color}
                        />
                      </div>
                    </div>
                  ))}
                </div>
              </section>
            );
          })}
        </div>
      )}

      <Fab onClick={() => setAdding(true)} label="Add reward" />

      {adding ? (
        <RewardDialog profiles={people} onClose={() => setAdding(false)}
                      onSaved={() => { invalidate(); setAdding(false); }} />
      ) : null}

      {editing ? (
        <RewardDialog profiles={people} editing={editing}
                      onClose={() => setEditing(null)}
                      onSaved={() => { invalidate(); setEditing(null); }} />
      ) : null}

      {adjusting ? (
        <AdjustDialog
          profiles={people}
          mode={adjusting}
          onClose={() => setAdjusting(null)}
          onSaved={() => { invalidate(); setAdjusting(null); }}
        />
      ) : null}

      {historyFor ? (
        <HistoryDialog profile={historyFor} onClose={() => setHistoryFor(null)} />
      ) : null}
    </>
  );
}

function RewardDialog({ profiles, editing, onClose, onSaved }: {
  profiles: Profile[]; editing?: Reward; onClose: () => void; onSaved: () => void;
}) {
  const [name, setName] = useState(editing?.name ?? "");
  /*
   * The text in the box, not a number — the same reason the Stars field on
   * Tasks holds text. A numeric state runs every keystroke through
   * `Number(...) || 0`, so clearing the box put the old value straight back
   * under the cursor and it could only be replaced by typing over a
   * selection. Reported from an iPad, where that is fiddlier still.
   */
  const [cost, setCost] = useState(String(editing?.point_value ?? 5));
  const [categoryId, setCategoryId] = useState<number | "">(
    editing?.category_id ?? "");
  const [respawn, setRespawn] = useState(editing?.respawn_on_redemption ?? true);

  const create = useMutation({
    mutationFn: () => {
      const body = {
        name: name.trim(), point_value: Number(cost) || 0,
        respawn_on_redemption: respawn,
        category_id: categoryId === "" ? null : categoryId,
      };
      return editing
        ? api.patch(`/rewards/${editing.id}`, body)
        : api.post("/rewards", body);
    },
    onSuccess: onSaved,
  });

  return (
    <Dialog title={editing ? "Edit reward" : "New reward"} onClose={onClose}>
      <div className="field">
        <label htmlFor="name">Name</label>
        <input id="name" value={name} autoFocus
               onChange={(e) => setName(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="cost">Cost in stars</label>
        <input id="cost" type="number" min={0} value={cost}
               onChange={(e) => setCost(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="who">For</label>
        <select id="who" value={categoryId}
                onChange={(e) => setCategoryId(Number(e.target.value) || "")}>
          <option value="">Anyone</option>
          {profiles.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
        </select>
      </div>

      <div className="field">
        <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
          <input type="checkbox" checked={respawn} style={{ width: "auto" }}
                 onChange={(e) => setRespawn(e.target.checked)} />
          Can be earned again after it is redeemed
        </label>
      </div>

      {create.error ? (
        <div className="banner">
          {create.error instanceof ApiError ? create.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={!name.trim() || create.isPending}
                onClick={() => create.mutate()}>Save</button>
      </div>
    </Dialog>
  );
}

function AdjustDialog({ profiles, mode, onClose, onSaved }: {
  profiles: Profile[]; mode: "give" | "remove";
  onClose: () => void; onSaved: () => void;
}) {
  const [categoryId, setCategoryId] = useState<number | "">(profiles[0]?.id ?? "");
  // Text, so the box can be emptied while it is being retyped; the floor of
  // one is applied when it is sent, not on every keystroke.
  const [amount, setAmount] = useState("1");
  const [reason, setReason] = useState("");

  const stars = Math.max(1, Number(amount) || 1);
  const adjust = useMutation({
    mutationFn: () => api.post("/reward_points/adjust", {
      category_id: categoryId,
      delta: mode === "give" ? stars : -stars,
      reason: reason.trim() || undefined,
    }),
    onSuccess: onSaved,
  });

  return (
    <Dialog title={mode === "give" ? "Give stars" : "Remove stars"} onClose={onClose}>
      <div className="field">
        <label htmlFor="who">Who</label>
        <select id="who" value={categoryId}
                onChange={(e) => setCategoryId(Number(e.target.value) || "")}>
          {profiles.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
        </select>
      </div>
      <div className="field">
        <label htmlFor="amount">How many</label>
        <input id="amount" type="number" min={1} value={amount}
               onChange={(e) => setAmount(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="reason">Reason</label>
        <input id="reason" value={reason} placeholder="Optional"
               onChange={(e) => setReason(e.target.value)} />
      </div>

      {adjust.error ? (
        <div className="banner">
          {adjust.error instanceof ApiError ? adjust.error.message : "Could not save."}
        </div>
      ) : null}

      <div className="actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={!categoryId || adjust.isPending}
                onClick={() => adjust.mutate()}>Apply</button>
      </div>
    </Dialog>
  );
}

function HistoryDialog({ profile, onClose }: { profile: Profile; onClose: () => void }) {
  const ledger = useQuery({
    queryKey: ["ledger", profile.id],
    queryFn: () => api.get<{ entries: LedgerEntry[]; balance: number }>(
      `/reward_points/${profile.id}/history?limit=50`),
  });

  return (
    <Dialog title={`${profile.label}'s stars`} onClose={onClose}>
      <div className="muted" style={{ marginBottom: 12 }}>
        Balance: {ledger.data?.balance ?? "…"} ⭐
      </div>
      <div className="stack" style={{ maxHeight: "50vh", overflowY: "auto" }}>
        {(ledger.data?.entries ?? []).length === 0 ? (
          <div className="faint">No history yet.</div>
        ) : ledger.data!.entries.map((entry) => (
          <div key={entry.id} className="row">
            <div className="grow">
              <div className="title">{entry.reason ?? "Adjustment"}</div>
              <div className="sub">
                {new Date(entry.created_at).toLocaleString()}
              </div>
            </div>
            <div className="title"
                 style={{ color: entry.delta > 0 ? "#8FBF5A" : "#ff8a7a" }}>
              {entry.delta > 0 ? "+" : ""}{entry.delta}
            </div>
          </div>
        ))}
      </div>
      <div className="actions">
        <button className="btn" onClick={onClose}>Close</button>
      </div>
    </Dialog>
  );
}
