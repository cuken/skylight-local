/*
 * Turning an RFC 5545 rule into the sentence the real app shows:
 *
 *     "Weekly on Monday until Saturday, Nov 21"
 *
 * Done in the browser rather than the server because the browser already has
 * `Intl` — dates and day names come out in the viewer's locale for free, and
 * the server would otherwise be doing localisation in Python.
 *
 * Deliberately partial. It covers the rules this app can *create* plus the
 * common shapes an imported feed produces, and falls back to the raw text
 * rather than inventing a description it cannot justify. A wrong sentence about
 * when something repeats is worse than no sentence.
 */

const DAY_NAMES: Record<string, number> = {
  SU: 0, MO: 1, TU: 2, WE: 3, TH: 4, FR: 5, SA: 6,
};

/** A reference Sunday, so `Intl` can name weekdays without a real date. */
function weekdayName(code: string, long = true): string | null {
  const index = DAY_NAMES[code];
  if (index === undefined) return null;
  const reference = new Date(Date.UTC(2024, 0, 7 + index)); // 2024-01-07 was a Sunday
  return reference.toLocaleDateString(undefined, {
    weekday: long ? "long" : "short", timeZone: "UTC",
  });
}

function formatDate(value: Date): string {
  return value.toLocaleDateString(undefined, {
    weekday: "long", month: "short", day: "numeric",
  });
}

/** `20261121T000000Z` / `20261121` -> Date. */
function parseUntil(raw: string): Date | null {
  const match = /^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})Z?)?$/.exec(raw.trim());
  if (!match) return null;
  const [, y, m, d, hh, mm, ss] = match;
  return new Date(
    Number(y), Number(m) - 1, Number(d),
    Number(hh ?? 0), Number(mm ?? 0), Number(ss ?? 0));
}

function list(parts: string[]): string {
  if (parts.length <= 1) return parts[0] ?? "";
  if (parts.length === 2) return `${parts[0]} and ${parts[1]}`;
  return `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`;
}

/**
 * `rrule` is stored as a recurrence *set* — an `RRULE:` line plus any `EXDATE:`
 * lines — so pull out the rule and ignore the exclusions.
 */
export function describeRecurrence(rrule: string | null | undefined): string | null {
  if (!rrule) return null;

  const line = rrule
    .split(/\r?\n/)
    .map((l) => l.trim())
    .find((l) => l.toUpperCase().startsWith("RRULE"));
  if (!line) return null;

  const parts: Record<string, string> = {};
  for (const pair of line.replace(/^RRULE[:;]/i, "").split(";")) {
    const [key, value] = pair.split("=");
    if (key && value) parts[key.toUpperCase()] = value;
  }

  const freq = parts.FREQ?.toUpperCase();
  if (!freq) return rrule;

  const interval = Number(parts.INTERVAL ?? 1);
  const every: Record<string, [string, string]> = {
    DAILY: ["Daily", "days"],
    WEEKLY: ["Weekly", "weeks"],
    MONTHLY: ["Monthly", "months"],
    YEARLY: ["Yearly", "years"],
  };
  if (!every[freq]) return rrule;          // HOURLY, MINUTELY, SECONDLY — punt

  let text = interval > 1
    ? `Every ${interval} ${every[freq][1]}`
    : every[freq][0];

  if (freq === "WEEKLY" && parts.BYDAY) {
    const names = parts.BYDAY.split(",")
      .map((code) => weekdayName(code.replace(/^[+-]?\d+/, "").toUpperCase()))
      .filter((n): n is string => Boolean(n));
    if (names.length) text += ` on ${list(names)}`;
  }

  if (parts.UNTIL) {
    const until = parseUntil(parts.UNTIL);
    if (until) text += ` until ${formatDate(until)}`;
  } else if (parts.COUNT) {
    const count = Number(parts.COUNT);
    if (count > 0) text += `, ${count} ${count === 1 ? "time" : "times"}`;
  }

  return text;
}
