/*
 * The household header, and the device shade it pulls down.
 *
 * The header is a pill button; clicking it drops a panel listing the Skylight
 * devices bound to this household, each with a rename pencil and a selected
 * dot, plus "Add a Device" at the bottom.
 *
 * "Add a Device" takes the code the frame is showing and approves it (#177).
 * That direction is not arbitrary: app 26.20.0 runs an OAuth device grant and
 * never prompts for a code, so the frame displays one and a human confirms it
 * here. Typing it is the security control — it proves whoever approves can see
 * the screen — and without it the server was approving any device that asked.
 *
 * Minting a code is still offered below it, for devices old enough to use the
 * legacy bind. That code is shown once and never readable again: it is a bearer
 * credential for the whole household, so an endpoint that could re-read it
 * would leak it from every later screen.
 */
import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, api } from "../api";
import { ChevronDown, PencilIcon } from "./icons";

interface Device {
  id: number;
  name: string;
  released: boolean;
  timezone: string | null;
  last_seen_at: string | null;
  apps: string[];
}

interface ApprovedDevice {
  user_code: string;
  hardware: string | null;
  already_approved: boolean;
}

export function DeviceShade({ householdName }: { householdName: string }) {
  const [open, setOpen] = useState(false);
  const [renaming, setRenaming] = useState<Device | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [newCode, setNewCode] = useState<string | null>(null);
  const [pairCode, setPairCode] = useState("");
  const [approved, setApproved] = useState<ApprovedDevice | null>(null);
  const wrapper = useRef<HTMLDivElement>(null);
  const queryClient = useQueryClient();

  const devices = useQuery({
    queryKey: ["frames"],
    queryFn: () => api.get<Device[]>("/frames"),
    enabled: open,
  });

  // The main pairing path. The frame shows a code and polls; approving it here
  // is what lets its next poll succeed.
  const approveDevice = useMutation({
    mutationFn: () =>
      api.post<ApprovedDevice>("/device_authorizations/approve", {
        user_code: pairCode,
      }),
    onSuccess: (result) => {
      setApproved(result);
      setPairCode("");
      // The frame only becomes a device once it finishes activating, a second
      // or two after approval, so this list is worth refetching.
      queryClient.invalidateQueries({ queryKey: ["frames"] });
    },
  });

  // Kept for devices old enough to use the legacy bind, which asks the operator
  // for a code instead of showing one.
  const addDevice = useMutation({
    mutationFn: () => api.post<{ code: string }>("/activation_codes", { hours: 24 }),
    onSuccess: (result) => setNewCode(result.code),
  });

  useEffect(() => {
    if (!open) return;
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") setOpen(false);
    }
    function onPointer(event: MouseEvent) {
      if (!wrapper.current?.contains(event.target as Node)) setOpen(false);
    }
    document.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onPointer);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("mousedown", onPointer);
    };
  }, [open]);

  const list = devices.data ?? [];
  const active = selected ?? list[0]?.id ?? null;

  return (
    <div className="shade-wrap" ref={wrapper}>
      <button
        className={`shade-trigger${open ? " open" : ""}`}
        aria-expanded={open}
        aria-haspopup="true"
        onClick={() => setOpen(!open)}
      >
        <span>{householdName}</span>
        <ChevronDown
          style={{ transform: open ? "rotate(180deg)" : undefined,
                   transition: "transform 140ms ease" }}
        />
      </button>

      {open ? (
        <div className="shade">
          <h2 style={{ marginBottom: 12 }}>Devices</h2>

          {devices.isLoading ? (
            <div className="muted">Loading…</div>
          ) : list.length === 0 ? (
            <div className="faint" style={{ marginBottom: 14 }}>
              No devices paired yet.
            </div>
          ) : (
            <div className="stack" style={{ marginBottom: 16 }}>
              {list.map((device) => (
                <div key={device.id} className="device-card">
                  <div className="device-head">
                    <div className="grow">
                      <div className="title">{device.name}</div>
                    </div>
                    <button className="back" aria-label={`Rename ${device.name}`}
                            onClick={() => setRenaming(device)}>
                      <PencilIcon width={17} height={17} />
                    </button>
                    <button
                      className={`radio${active === device.id ? " on" : ""}`}
                      aria-label={`Select ${device.name}`}
                      aria-pressed={active === device.id}
                      onClick={() => setSelected(device.id)}
                    />
                  </div>

                  {/* Upstream shows a photo-to-email address here. We have no
                      inbound mail, so this is the frame's own identity. */}
                  <span className="pill device-id">{device.name}</span>

                  <div className="stack" style={{ marginTop: 10 }}>
                    {device.apps.map((app) => (
                      <div key={app} className="row device-app">
                        <span className="app-thumb" aria-hidden="true">📅</span>
                        <span className="grow title" style={{ textTransform: "capitalize" }}>
                          {app}
                        </span>
                        <span className="sub">
                          {device.released ? "Released"
                            : device.last_seen_at
                              ? `Seen ${new Date(device.last_seen_at).toLocaleDateString()}`
                              : "Never seen"}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          )}

          {approved ? (
            <div className="banner">
              Approved{approved.hardware ? ` ${approved.hardware}` : ""}
              {approved.already_approved ? " (already was)" : ""} — the device
              finishes activating on its next check, within a few seconds.
            </div>
          ) : null}

          {approveDevice.error ? (
            <div className="banner">
              {approveDevice.error instanceof ApiError
                ? approveDevice.error.message : "Could not approve that code."}
            </div>
          ) : null}

          <form
            className="add-device"
            onSubmit={(event) => {
              event.preventDefault();
              if (pairCode.trim()) approveDevice.mutate();
            }}
          >
            <label htmlFor="pair-code">
              Add a Device — type the code shown on its screen
            </label>
            <input
              id="pair-code"
              value={pairCode}
              autoComplete="off"
              placeholder="FHGN-TMNB"
              style={{ letterSpacing: 2, textTransform: "uppercase" }}
              onChange={(event) => {
                setPairCode(event.target.value);
                if (approved) setApproved(null);
              }}
            />
            <button
              className="btn primary"
              type="submit"
              disabled={approveDevice.isPending || !pairCode.trim()}
            >
              {approveDevice.isPending ? "Approving…" : "Approve"}
            </button>
          </form>

          {newCode ? (
            <div className="banner">
              Pairing code <strong style={{ fontSize: 20, letterSpacing: 2 }}>
                {newCode}
              </strong> — enter it on the device. Valid 24 hours, and shown only
              once.
            </div>
          ) : null}

          {addDevice.error ? (
            <div className="banner">
              {addDevice.error instanceof ApiError
                ? addDevice.error.message : "Could not create a code."}
            </div>
          ) : null}

          <button
            className="btn link"
            disabled={addDevice.isPending}
            onClick={() => addDevice.mutate()}
          >
            {addDevice.isPending
              ? "Creating…"
              : "Older device that asks for a code?"}
          </button>
        </div>
      ) : null}

      {renaming ? (
        <RenameDialog
          device={renaming}
          onClose={() => setRenaming(null)}
          onSaved={() => {
            queryClient.invalidateQueries({ queryKey: ["frames"] });
            queryClient.invalidateQueries({ queryKey: ["household"] });
            setRenaming(null);
          }}
        />
      ) : null}
    </div>
  );
}

function RenameDialog({ device, onClose, onSaved }: {
  device: Device; onClose: () => void; onSaved: () => void;
}) {
  const [name, setName] = useState(device.name);
  const save = useMutation({
    mutationFn: () => api.patch(`/frames/${device.id}`, { name: name.trim() }),
    onSuccess: onSaved,
  });

  return (
    <div className="scrim" onClick={onClose} role="presentation">
      <div className="dialog" role="dialog" aria-modal="true" aria-label="Rename device"
           onClick={(e) => e.stopPropagation()}>
        <h2>Rename device</h2>
        <div className="field">
          <label htmlFor="device-name">Name</label>
          <input id="device-name" value={name} autoFocus
                 onChange={(e) => setName(e.target.value)} />
        </div>
        <p className="faint" style={{ fontSize: 13, marginTop: 0 }}>
          The device addresses itself by name on every request, so this has to
          stay unique.
        </p>
        {save.error ? (
          <div className="banner">
            {save.error instanceof ApiError ? save.error.message : "Could not save."}
          </div>
        ) : null}
        <div className="actions">
          <button className="btn" onClick={onClose}>Cancel</button>
          <button className="btn primary"
                  disabled={!name.trim() || save.isPending}
                  onClick={() => save.mutate()}>
            {save.isPending ? "Saving…" : "Save"}
          </button>
        </div>
      </div>
    </div>
  );
}
