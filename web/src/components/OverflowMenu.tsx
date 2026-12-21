/*
 * The "•••" button and its popover.
 *
 * Closes on outside click and on Escape, and returns focus to the trigger —
 * a menu that traps you is worse than no menu, and this app is expected to be
 * keyboard-navigable because it replaces a touch UI.
 */
import { useEffect, useRef, useState, type ReactNode } from "react";
import { MoreIcon } from "./icons";

export function OverflowMenu({ children, label = "More actions" }: {
  children: (close: () => void) => ReactNode;
  label?: string;
}) {
  const [open, setOpen] = useState(false);
  const wrapper = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!open) return;
    function onPointer(event: MouseEvent) {
      if (!wrapper.current?.contains(event.target as Node)) setOpen(false);
    }
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") {
        setOpen(false);
        trigger.current?.focus();
      }
    }
    document.addEventListener("mousedown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  return (
    <div className="overflow" ref={wrapper}>
      <button
        ref={trigger}
        className={`overflow-trigger${open ? " open" : ""}`}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={label}
        onClick={() => setOpen(!open)}
      >
        <MoreIcon width={20} height={20} />
      </button>
      {open ? (
        <div className="overflow-menu" role="menu">
          {children(() => setOpen(false))}
        </div>
      ) : null}
    </div>
  );
}

export function MenuItem({ icon, children, danger, onClick }: {
  icon: ReactNode; children: ReactNode; danger?: boolean; onClick: () => void;
}) {
  return (
    <button className={`overflow-item${danger ? " danger" : ""}`} role="menuitem"
            onClick={onClick}>
      {icon}
      <span>{children}</span>
    </button>
  );
}
