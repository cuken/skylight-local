/*
 * The shared vocabulary.
 *
 * `IconButton` is the one control idiom in this product — a circular icon with
 * a small label underneath. It is the tab row, every toolbar, and the profile
 * filter strip. Built once, on purpose.
 */
import type { ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { ChevronLeft, PlusIcon } from "./icons";
import type { Profile } from "../api";

export function IconButton({
  icon, label, onClick, disabled, background, title,
}: {
  icon: ReactNode;
  label: string;
  onClick?: () => void;
  disabled?: boolean;
  background?: string;
  title?: string;
}) {
  return (
    <button
      className="iconbtn"
      onClick={onClick}
      disabled={disabled}
      title={title ?? label}
      aria-label={label}
    >
      <span className="disc" style={background ? { background } : undefined}>
        {icon}
      </span>
      <span className="label">{label}</span>
    </button>
  );
}

export function PageHead({ title, children }: { title: string; children?: ReactNode }) {
  const navigate = useNavigate();
  return (
    <>
      <div className="page-head">
        <button className="back" onClick={() => navigate("/")} aria-label="Back">
          <ChevronLeft width={20} height={20} />
        </button>
        <h1>{title}</h1>
      </div>
      {children ? <div className="toolbar">{children}</div> : null}
    </>
  );
}

/** Profile colour at low alpha for surfaces; full strength for rings and fills. */
export function tint(hex: string, alpha: number): string {
  const clean = hex.replace("#", "");
  const r = parseInt(clean.slice(0, 2), 16);
  const g = parseInt(clean.slice(2, 4), 16);
  const b = parseInt(clean.slice(4, 6), 16);
  if ([r, g, b].some(Number.isNaN)) return `rgba(110,155,224,${alpha})`;
  return `rgba(${r},${g},${b},${alpha})`;
}

export function Avatar({ profile, size = 40 }: { profile?: Profile; size?: number }) {
  const color = profile?.color ?? "#45454a";
  return (
    <span
      className="avatar"
      style={{
        width: size, height: size, background: tint(color, 0.35),
        boxShadow: `inset 0 0 0 2px ${color}`, fontSize: size * 0.4,
      }}
    >
      {profile?.avatar_url
        ? <img src={profile.avatar_url} alt="" />
        : (profile?.label ?? "?").slice(0, 1).toUpperCase()}
    </span>
  );
}

export function EmptyState({ emoji, children, action }: {
  emoji: string; children: ReactNode; action?: ReactNode;
}) {
  return (
    <div className="empty">
      <div className="emoji">{emoji}</div>
      <div>{children}</div>
      {action}
    </div>
  );
}

export function Fab({ onClick, label = "Add" }: { onClick: () => void; label?: string }) {
  return (
    <button className="fab" onClick={onClick} aria-label={label} title={label}>
      <PlusIcon />
    </button>
  );
}

export function Dialog({ title, onClose, children }: {
  title: string; onClose: () => void; children: ReactNode;
}) {
  return (
    <div
      className="scrim"
      onClick={onClose}
      onKeyDown={(e) => e.key === "Escape" && onClose()}
      role="presentation"
    >
      <div
        className="dialog"
        role="dialog"
        aria-modal="true"
        aria-label={title}
        onClick={(e) => e.stopPropagation()}
      >
        <h2>{title}</h2>
        {children}
      </div>
    </div>
  );
}

export function Progress({ completed, total, color }: {
  completed: number; total: number; color: string;
}) {
  const pct = total > 0 ? Math.round((completed / total) * 100) : 0;
  return (
    <div
      className="progress"
      style={{ background: tint(color, 0.18) }}
      role="progressbar"
      aria-valuenow={completed}
      aria-valuemin={0}
      aria-valuemax={total}
    >
      <span className="fill" style={{ width: `${pct}%`, background: tint(color, 0.55) }} />
      <span className="frac">{completed}/{total}</span>
    </div>
  );
}

export function ErrorNote({ error }: { error: unknown }) {
  if (!error) return null;
  const message = error instanceof Error ? error.message : String(error);
  return <div className="banner">{message}</div>;
}

/**
 * How an event's time reads *on a particular day*.
 *
 * The window query is overlap-based, so an event legitimately appears on every
 * day it touches — a night shift running 7pm Sunday to 7:30am Monday belongs on
 * both. Printing its start time on each of them is what makes that a lie: under
 * Monday's heading, a bare "7:00 PM" says the shift starts tonight, when it
 * started last night and was over before breakfast. Reported from a real
 * frame (2026-08-10).
 *
 * So the label says which end of the event actually falls on this day.
 */
export function eventTimeLabel(
  event: { starts_at: string; ends_at: string | null; all_day: boolean },
  day?: Date,
): string {
  if (event.all_day) return "All day";
  const opts: Intl.DateTimeFormatOptions = { hour: "numeric", minute: "2-digit" };
  const start = new Date(event.starts_at);
  const end = event.ends_at ? new Date(event.ends_at) : null;
  const at = (d: Date) => d.toLocaleTimeString(undefined, opts);

  if (!day) return end ? `${at(start)} — ${at(end)}` : at(start);

  const dayStart = new Date(day.getFullYear(), day.getMonth(), day.getDate());
  const dayEnd = new Date(day.getFullYear(), day.getMonth(), day.getDate(),
                          23, 59, 59, 999);

  const began = start < dayStart;
  const ends = end !== null && end > dayEnd;

  if (began && ends) return "All day";          // covers this day end to end
  if (began) return end ? `Until ${at(end)}` : "Earlier";
  if (ends) return `From ${at(start)}`;
  return end ? `${at(start)} — ${at(end)}` : at(start);
}
