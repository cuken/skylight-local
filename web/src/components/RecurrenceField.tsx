/*
 * Choosing how something repeats.
 *
 * Shared by chores and calendar events, because both store an RFC 5545 rule and
 * both had no way to make one from the browser — a repeating chore or event
 * could only be created on the frame (#71).
 *
 * Deliberately narrow: the presets cover what a household actually sets, and
 * anything else drops through to a raw rule box. Inventing a full RRULE builder
 * (BYSETPOS, COUNT-vs-UNTIL, secondly frequencies) would be a lot of surface for
 * cases nobody here has. What is typed in the custom box is validated by the
 * server at write time, which is where the authority already lives — expansion
 * degrades to "no occurrences" on a bad rule, so a chore with one silently
 * vanishes from the chart rather than erroring.
 */
import { useMemo } from "react";
import { describeRecurrence } from "../recurrence";

/** Weekday codes in RFC 5545 order, Sunday first to match the pickers. */
const DAYS = [
  { code: "SU", label: "S" }, { code: "MO", label: "M" },
  { code: "TU", label: "T" }, { code: "WE", label: "W" },
  { code: "TH", label: "T" }, { code: "FR", label: "F" },
  { code: "SA", label: "S" },
] as const;

const DAY_FULL: Record<string, string> = {
  SU: "Sunday", MO: "Monday", TU: "Tuesday", WE: "Wednesday",
  TH: "Thursday", FR: "Friday", SA: "Saturday",
};

export type Repeat = "none" | "daily" | "weekly" | "monthly" | "custom";

/** Which preset a stored rule came from, so editing one re-opens as itself. */
export function repeatOf(rule: string | null | undefined): Repeat {
  if (!rule) return "none";
  const line = rule.split(/\r?\n/).find((l) => l.toUpperCase().startsWith("RRULE"));
  if (!line) return "custom";
  const body = line.slice(line.indexOf(":") + 1).toUpperCase();
  const parts = new Map(
    body.split(";").map((p) => p.split("=") as [string, string]));
  // A preset is only a preset if it is *exactly* what we would have written;
  // an INTERVAL or a COUNT means someone meant something more specific.
  const extra = [...parts.keys()].filter(
    (k) => k !== "FREQ" && k !== "BYDAY");
  if (extra.length) return "custom";
  const freq = parts.get("FREQ");
  if (freq === "DAILY" && !parts.has("BYDAY")) return "daily";
  if (freq === "WEEKLY") return "weekly";
  if (freq === "MONTHLY" && !parts.has("BYDAY")) return "monthly";
  return "custom";
}

/** The BYDAY codes in a stored weekly rule. */
export function daysOf(rule: string | null | undefined): string[] {
  if (!rule) return [];
  const match = /BYDAY=([A-Z,]+)/i.exec(rule);
  return match ? match[1].toUpperCase().split(",").filter(Boolean) : [];
}

/** Build the rule a given selection means. `null` is "does not repeat". */
export function buildRule(repeat: Repeat, days: string[], custom: string):
    string | null {
  switch (repeat) {
    case "none": return null;
    case "daily": return "RRULE:FREQ=DAILY";
    case "monthly": return "RRULE:FREQ=MONTHLY";
    case "weekly":
      return days.length
        ? `RRULE:FREQ=WEEKLY;BYDAY=${days.join(",")}`
        // No day ticked means "weekly on whatever day it starts", which is what
        // a bare weekly rule already does — anchored at DTSTART.
        : "RRULE:FREQ=WEEKLY";
    case "custom": return custom.trim() || null;
  }
}

export function RecurrenceField({
  repeat, onRepeat, days, onDays, custom, onCustom, idPrefix = "repeat",
}: {
  repeat: Repeat;
  onRepeat: (value: Repeat) => void;
  days: string[];
  onDays: (value: string[]) => void;
  custom: string;
  onCustom: (value: string) => void;
  idPrefix?: string;
}) {
  const preview = useMemo(
    () => describeRecurrence(buildRule(repeat, days, custom)),
    [repeat, days, custom]);

  return (
    <>
      <div className="field">
        <label htmlFor={`${idPrefix}-freq`}>Repeats</label>
        <select
          id={`${idPrefix}-freq`}
          value={repeat}
          onChange={(e) => onRepeat(e.target.value as Repeat)}
        >
          <option value="none">Does not repeat</option>
          <option value="daily">Every day</option>
          <option value="weekly">Every week</option>
          <option value="monthly">Every month</option>
          <option value="custom">Custom rule…</option>
        </select>
      </div>

      {repeat === "weekly" ? (
        <div className="field">
          <label id={`${idPrefix}-days-label`}>On these days</label>
          <div className="daypicker" role="group"
               aria-labelledby={`${idPrefix}-days-label`}>
            {DAYS.map(({ code, label }) => {
              const on = days.includes(code);
              return (
                <button
                  key={code}
                  type="button"
                  className={`daybtn${on ? " on" : ""}`}
                  aria-pressed={on}
                  aria-label={DAY_FULL[code]}
                  onClick={() => onDays(on
                    ? days.filter((d) => d !== code)
                    : [...DAYS.map((d) => d.code)].filter(
                        (d) => d === code || days.includes(d)))}
                >
                  {label}
                </button>
              );
            })}
          </div>
        </div>
      ) : null}

      {repeat === "custom" ? (
        <div className="field">
          <label htmlFor={`${idPrefix}-custom`}>Rule</label>
          <input
            id={`${idPrefix}-custom`}
            value={custom}
            placeholder="RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO"
            onChange={(e) => onCustom(e.target.value)}
          />
        </div>
      ) : null}

      {preview ? <div className="faint">{preview}</div> : null}
    </>
  );
}
