import { describe, expect, test } from "vitest";
import { emptyWeek, type Week, type Weekday } from "./schedule-week";
import {
  applySuggestion,
  applyToDay,
  dayChanges,
  savesHeating,
  suggestionCount,
  weekChanges,
  weekdaysText,
  type ScheduleSuggestion,
  type SuggestionKind,
} from "./schedule-suggestions";

const suggestion = (
  kind: SuggestionKind,
  from: string,
  to: string,
  weekdays: Weekday[] = ["monday"],
): ScheduleSuggestion => ({ kind, weekdays, from, to, days: 14, share: 0.1, minutes_per_week: 0 });

const week = (...blocks: [number, number, number?][]): Week => {
  const w = emptyWeek();
  w[0] = blocks.map(([start, end, temperature]) => ({
    start,
    end,
    ...(temperature === undefined ? {} : { data: { temperature } }),
  }));
  w[1] = [{ start: 540, end: 1320, data: { temperature: 20 } }];
  return w;
};

const h = (hours: number) => hours * 60;

describe("applySuggestion", () => {
  test("shorten_end moves the end, other days stay", () => {
    const before = week([h(9), h(22), 20]);
    const after = applySuggestion(before, suggestion("shorten_end", "21:30:00", "22:00:00"));
    expect(after[0]).toEqual([{ start: h(9), end: h(21.5), data: { temperature: 20 } }]);
    expect(after[1]).toEqual(before[1]);
    expect(before[0][0].end).toBe(h(22));
  });

  test("shorten_start moves the start", () => {
    const after = applySuggestion(
      week([h(6), h(22), 20]),
      suggestion("shorten_start", "06:00:00", "08:00:00"),
    );
    expect(after[0]).toEqual([{ start: h(8), end: h(22), data: { temperature: 20 } }]);
  });

  test("remove_block drops the block", () => {
    const after = applySuggestion(
      week([h(6), h(8), 21], [h(18), h(22), 20]),
      suggestion("remove_block", "06:00:00", "08:00:00"),
    );
    expect(after[0]).toEqual([{ start: h(18), end: h(22), data: { temperature: 20 } }]);
  });

  test("pause splits the block, both halves keep its data", () => {
    const after = applySuggestion(
      week([h(8), h(20), 20]),
      suggestion("pause", "12:00:00", "15:00:00"),
    );
    expect(after[0]).toEqual([
      { start: h(8), end: h(12), data: { temperature: 20 } },
      { start: h(15), end: h(20), data: { temperature: 20 } },
    ]);
  });

  test("a removal across two touching blocks cuts both", () => {
    const after = applySuggestion(
      week([h(7), h(21), 19], [h(21), h(23), 21]),
      suggestion("shorten_end", "20:00:00", "23:00:00"),
    );
    expect(after[0]).toEqual([{ start: h(7), end: h(20), data: { temperature: 19 } }]);
  });

  test("extend_end grows the block before it, up to the end of the day", () => {
    const after = applySuggestion(
      week([h(9), h(22), 20]),
      suggestion("extend_end", "22:00:00", "24:00:00"),
    );
    expect(after[0]).toEqual([{ start: h(9), end: h(24), data: { temperature: 20 } }]);
  });

  test("extend_start grows the block after it", () => {
    const after = applySuggestion(
      week([h(7), h(22), 20]),
      suggestion("extend_start", "06:00:00", "07:00:00"),
    );
    expect(after[0]).toEqual([{ start: h(6), end: h(22), data: { temperature: 20 } }]);
  });

  test("add_block adds a block without data, in order", () => {
    const after = applySuggestion(
      week([h(18), h(22), 20]),
      suggestion("add_block", "06:00:00", "08:00:00"),
    );
    expect(after[0]).toEqual([
      { start: h(6), end: h(8) },
      { start: h(18), end: h(22), data: { temperature: 20 } },
    ]);
  });

  test("applies to every weekday of the suggestion", () => {
    const after = applySuggestion(
      week([h(9), h(22), 20]),
      suggestion("shorten_end", "21:00:00", "22:00:00", ["monday", "tuesday"]),
    );
    expect(after[0][0].end).toBe(h(21));
    expect(after[1][0].end).toBe(h(21));
  });
});

test("savesHeating tells removals from additions", () => {
  expect(savesHeating(suggestion("pause", "", ""))).toBe(true);
  expect(savesHeating(suggestion("extend_end", "", ""))).toBe(false);
});

describe("weekdaysText", () => {
  test("runs of three or more become a range", () => {
    expect(
      weekdaysText(["monday", "tuesday", "wednesday", "thursday", "friday"], "en", "Every day"),
    ).toBe("Mon–Fri");
    expect(weekdaysText(["saturday", "sunday"], "en", "Every day")).toBe("Sat, Sun");
    expect(weekdaysText(["friday", "monday", "tuesday", "wednesday"], "en", "x")).toBe(
      "Mon–Wed, Fri",
    );
  });

  test("all seven days", () => {
    expect(
      weekdaysText(
        ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"],
        "en",
        "Every day",
      ),
    ).toBe("Every day");
  });
});

describe("dayChanges", () => {
  const both: Weekday[] = ["monday", "tuesday"];

  test("a removal is what it cuts from the blocks of that day", () => {
    const w = week([h(9), h(22), 20]);
    const s = [suggestion("shorten_end", "21:00:00", "23:00:00", both)];
    expect(dayChanges(w[0], 0, s)).toEqual([{ start: h(21), end: h(22), add: false }]);
    expect(dayChanges(w[2], 2, s)).toEqual([]);
  });

  test("an addition is what is not heated yet", () => {
    const w = week([h(9), h(22), 20], [h(23), h(24), 20]);
    const s = [suggestion("extend_end", "21:00:00", "24:00:00")];
    expect(dayChanges(w[0], 0, s)).toEqual([{ start: h(22), end: h(23), add: true }]);
  });

  test("nothing is left once the suggestion is applied to the day", () => {
    const s = [
      suggestion("shorten_start", "09:00:00", "10:00:00", both),
      suggestion("extend_end", "22:00:00", "23:30:00", both),
    ];
    const before = week([h(9), h(22), 20]);
    expect(weekChanges(before, s).map((d) => d.length)).toEqual([2, 2, 0, 0, 0, 0, 0]);
    const after = applyToDay(before, 0, s);
    expect(after[0]).toEqual([{ start: h(10), end: h(23.5), data: { temperature: 20 } }]);
    expect(after[1]).toEqual(before[1]);
    expect(weekChanges(after, s).map((d) => d.length)).toEqual([0, 2, 0, 0, 0, 0, 0]);
  });
});

test("suggestionCount adds the shared suggestions and those of rooms used differently", () => {
  const one = suggestion("pause", "12:00:00", "14:00:00");
  const data = {
    lookback_days: 56,
    min_days: 10,
    schedules: {
      "schedule.a": {
        rooms: ["x", "y"],
        without_sensors: [],
        common: [one],
        per_room: [{ area_id: "x", suggestions: [one, one] }],
      },
    },
  };
  expect(suggestionCount(data, "schedule.a")).toBe(3);
  expect(suggestionCount(data, "schedule.b")).toBe(0);
  expect(suggestionCount(null, "schedule.a")).toBe(0);
});
