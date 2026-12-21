/*
 * The recurrence humaniser.
 *
 * Clean inputs, clean outputs, and it renders a sentence people act on — "until
 * Saturday, Nov 21" is a claim about when something stops happening. A wrong
 * sentence here is worse than none, which is why the fallback is the raw rule
 * rather than a guess.
 */
import { describe, expect, it } from "vitest";

import { describeRecurrence } from "./recurrence";

describe("describeRecurrence", () => {
  it("names the frequency", () => {
    expect(describeRecurrence("RRULE:FREQ=DAILY")).toBe("Daily");
    expect(describeRecurrence("RRULE:FREQ=WEEKLY")).toBe("Weekly");
    expect(describeRecurrence("RRULE:FREQ=MONTHLY")).toBe("Monthly");
    expect(describeRecurrence("RRULE:FREQ=YEARLY")).toBe("Yearly");
  });

  it("reads an interval as 'every N'", () => {
    expect(describeRecurrence("RRULE:FREQ=DAILY;INTERVAL=3")).toBe("Every 3 days");
    expect(describeRecurrence("RRULE:FREQ=WEEKLY;INTERVAL=2")).toBe("Every 2 weeks");
  });

  it("lists the weekdays", () => {
    expect(describeRecurrence("RRULE:FREQ=WEEKLY;BYDAY=MO"))
      .toBe("Weekly on Monday");
    expect(describeRecurrence("RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR"))
      .toBe("Weekly on Monday, Wednesday and Friday");
    expect(describeRecurrence("RRULE:FREQ=WEEKLY;BYDAY=SA,SU"))
      .toBe("Weekly on Saturday and Sunday");
  });

  it("reads UNTIL as a date", () => {
    expect(describeRecurrence("RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20261121T000000Z"))
      .toBe("Weekly on Monday until Saturday, Nov 21");
    // The date-only form is equally legal on the wire.
    expect(describeRecurrence("RRULE:FREQ=WEEKLY;UNTIL=20261121"))
      .toBe("Weekly until Saturday, Nov 21");
  });

  it("reads COUNT as a number of times", () => {
    expect(describeRecurrence("RRULE:FREQ=WEEKLY;COUNT=6")).toBe("Weekly, 6 times");
    expect(describeRecurrence("RRULE:FREQ=DAILY;COUNT=1")).toBe("Daily, 1 time");
  });

  it("ignores EXDATE lines in a recurrence set", () => {
    // `rrule` is stored as a set — an RRULE plus any exclusions — so the
    // parser has to find the rule rather than assume line one.
    expect(describeRecurrence("RRULE:FREQ=MONTHLY\nEXDATE:20260901T090000"))
      .toBe("Monthly");
    expect(describeRecurrence("EXDATE:20260901T090000\nRRULE:FREQ=WEEKLY"))
      .toBe("Weekly");
  });

  it("returns null when there is nothing to describe", () => {
    expect(describeRecurrence(null)).toBeNull();
    expect(describeRecurrence(undefined)).toBeNull();
    expect(describeRecurrence("")).toBeNull();
    expect(describeRecurrence("EXDATE:20260901T090000")).toBeNull();
  });

  it("falls back to the raw rule rather than inventing a sentence", () => {
    // Frequencies this app cannot phrase. Showing the rule is honest; making
    // something up about when a thing repeats is not.
    expect(describeRecurrence("RRULE:FREQ=SECONDLY")).toBe("RRULE:FREQ=SECONDLY");
    expect(describeRecurrence("RRULE:FREQ=HOURLY;INTERVAL=6"))
      .toBe("RRULE:FREQ=HOURLY;INTERVAL=6");
    expect(describeRecurrence("RRULE:INTERVAL=2")).toBe("RRULE:INTERVAL=2");
  });

  it("survives a malformed UNTIL instead of throwing", () => {
    // A feed can contain anything; a bad date must not take the page down.
    expect(describeRecurrence("RRULE:FREQ=WEEKLY;UNTIL=nonsense")).toBe("Weekly");
  });

  it("tolerates a BYDAY position prefix", () => {
    // `BYDAY=2MO` is "the second Monday"; we do not phrase the position yet,
    // but must not emit a broken day name for it.
    expect(describeRecurrence("RRULE:FREQ=MONTHLY;BYDAY=2MO")).toBe("Monthly");
  });
});
