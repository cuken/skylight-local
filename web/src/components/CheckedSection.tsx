/*
 * Google Keep's pattern for completed things.
 *
 * Checking something off removes it from the working list immediately, and it
 * collapses into a "N checked items" disclosure underneath. Unchecking from in
 * there puts it straight back where it belongs.
 *
 * The point is that the live list stays short — the completed pile is still
 * there, one click away, but it is not competing for attention. Nothing is
 * deleted, which matters here more than it does in Keep: a completed chore is a
 * star-ledger event, so "removed from view" and "removed" must stay different
 * things.
 */
import { useState, type ReactNode } from "react";
import { ChevronDown, ChevronRight } from "./icons";

export function CheckedSection({ count, children }: {
  count: number;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  if (count === 0) return null;

  return (
    <div style={{ marginTop: 6 }}>
      <button
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        style={{
          display: "flex", alignItems: "center", gap: 8, padding: "8px 4px",
          color: "var(--text-muted)", fontSize: 13, width: "100%",
        }}
      >
        {open ? <ChevronDown width={16} height={16} />
              : <ChevronRight width={16} height={16} />}
        {count} checked {count === 1 ? "item" : "items"}
      </button>
      {open ? <div className="stack">{children}</div> : null}
    </div>
  );
}
