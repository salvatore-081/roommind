/**
 * Schedule suggestions from the occupancy history (backend `services/schedule_advisor.py`):
 * what the panel shows and how a suggestion changes a week. Pure functions only.
 */
import { WEEKDAYS, parseTime, type ScheduleBlock, type Week, type Weekday } from "./schedule-week";

export type SuggestionKind =
  | "shorten_end"
  | "shorten_start"
  | "remove_block"
  | "pause"
  | "extend_end"
  | "extend_start"
  | "add_block";

export interface ScheduleSuggestion {
  kind: SuggestionKind;
  weekdays: Weekday[];
  /** "HH:MM:SS" – the time the suggestion would heat, or stop heating. */
  from: string;
  to: string;
  /** Days of history behind it and the share of them the room was in use in that time. */
  days: number;
  share: number;
  /** Heated minutes per week the change adds (negative: saves). */
  minutes_per_week: number;
}

export interface ScheduleSuggestions {
  /** False without occupancy sensors or schedules. */
  available: boolean;
  lookback_days: number;
  min_days: number;
  schedules: { entity_id: string; suggestions: ScheduleSuggestion[] }[];
}

const REMOVING: SuggestionKind[] = ["shorten_end", "shorten_start", "remove_block", "pause"];

export function savesHeating(s: ScheduleSuggestion): boolean {
  return REMOVING.includes(s.kind);
}

function without(day: ScheduleBlock[], from: number, to: number): ScheduleBlock[] {
  const out: ScheduleBlock[] = [];
  for (const block of day) {
    if (block.end <= from || block.start >= to) {
      out.push(block);
      continue;
    }
    if (block.start < from) out.push({ ...block, end: from });
    if (block.end > to) out.push({ ...block, start: to });
  }
  return out;
}

function withHeating(day: ScheduleBlock[], from: number, to: number): ScheduleBlock[] {
  const before = day.find((b) => b.end === from);
  const after = day.find((b) => b.start === to);
  // Grow the neighbouring block, so the added time keeps its temperature
  if (before) return day.map((b) => (b === before ? { ...b, end: to } : b));
  if (after) return day.map((b) => (b === after ? { ...b, start: from } : b));
  // A block of its own: no data, the room's comfort temperature applies
  return [...without(day, from, to), { start: from, end: to }].sort((a, b) => a.start - b.start);
}

/** The week with the suggestion applied on its weekdays; the week passed in is not changed. */
export function applySuggestion(week: Week, suggestion: ScheduleSuggestion): Week {
  const from = parseTime(suggestion.from);
  const to = parseTime(suggestion.to);
  const days = new Set(suggestion.weekdays.map((d) => WEEKDAYS.indexOf(d)));
  return week.map((day, index) => {
    if (!days.has(index)) return day;
    return savesHeating(suggestion) ? without(day, from, to) : withHeating(day, from, to);
  });
}

/**
 * Weekdays as text: "Mon–Fri", "Sat, Sun", "Mon, Wed" (short names in the given language),
 * `everyDay` for all seven.
 */
export function weekdaysText(weekdays: Weekday[], language: string, everyDay: string): string {
  const indexes = weekdays.map((d) => WEEKDAYS.indexOf(d)).sort((a, b) => a - b);
  if (indexes.length === 7) return everyDay;
  // 2024-01-01 is a Monday
  const format = new Intl.DateTimeFormat(language, { weekday: "short", timeZone: "UTC" });
  const name = (i: number) => format.format(new Date(Date.UTC(2024, 0, 1 + i)));
  const parts: string[] = [];
  let start = 0;
  while (start < indexes.length) {
    let end = start;
    while (end + 1 < indexes.length && indexes[end + 1] === indexes[end] + 1) end++;
    if (end - start >= 2) parts.push(`${name(indexes[start])}–${name(indexes[end])}`);
    else for (let i = start; i <= end; i++) parts.push(name(indexes[i]));
    start = end + 1;
  }
  return parts.join(", ");
}
