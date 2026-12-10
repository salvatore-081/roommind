/**
 * Schedule suggestions from the occupancy history (backend `services/schedule_advisor.py`):
 * what the panel shows and how a suggestion changes a week. Pure functions only.
 */
import type { HomeAssistant } from "../types";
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
  /**
   * "HH:MM:SS" when the end moved earlier for the room's inertia: the room is used until then
   * and, by its learned model, stays warm enough without heating. Null otherwise.
   */
  warm_until?: string | null;
}

export interface RoomSuggestions {
  area_id: string;
  suggestions: ScheduleSuggestion[];
}

/** What the rooms of one schedule suggest. */
export interface SharedSuggestions {
  /** Rooms that use the schedule for their temperature. */
  rooms: string[];
  /** Those of them without occupancy sensors: they have no say and get the change anyway. */
  without_sensors: string[];
  /** What every room with occupancy data agrees on (all of it, for a schedule of one room). */
  common: ScheduleSuggestion[];
  /** Rooms used differently from the others, each with what it would change on its own. */
  per_room: RoomSuggestions[];
}

/** Open suggestions by schedule entity id. */
export interface ScheduleSuggestions {
  lookback_days: number;
  min_days: number;
  schedules: Record<string, SharedSuggestions>;
}

/** A stretch of a day a suggestion would change: heat it (`add`) or stop heating it. */
export interface DayChange {
  start: number;
  end: number;
  add: boolean;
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
 * What the suggestions would still change on one day of the week as it is now: nothing once a
 * suggestion was applied or the blocks were moved there by hand.
 */
export function dayChanges(
  day: ScheduleBlock[],
  dayIndex: number,
  suggestions: ScheduleSuggestion[],
): DayChange[] {
  const out: DayChange[] = [];
  for (const s of suggestions) {
    if (!s.weekdays.includes(WEEKDAYS[dayIndex])) continue;
    const from = parseTime(s.from);
    const to = parseTime(s.to);
    if (savesHeating(s)) {
      for (const b of day) {
        const start = Math.max(b.start, from);
        const end = Math.min(b.end, to);
        if (start < end) out.push({ start, end, add: false });
      }
    } else {
      let start = from;
      for (const b of [...day].sort((x, y) => x.start - y.start)) {
        if (b.end <= start || b.start >= to) continue;
        if (b.start > start) out.push({ start, end: b.start, add: true });
        start = Math.max(start, b.end);
      }
      if (start < to) out.push({ start, end: to, add: true });
    }
  }
  return out.sort((a, b) => a.start - b.start);
}

export function weekChanges(week: Week, suggestions: ScheduleSuggestion[]): DayChange[][] {
  return week.map((day, index) => dayChanges(day, index, suggestions));
}

/** The week with every suggestion applied on one day only. */
export function applyToDay(week: Week, dayIndex: number, suggestions: ScheduleSuggestion[]): Week {
  const weekday = WEEKDAYS[dayIndex];
  return suggestions
    .filter((s) => s.weekdays.includes(weekday))
    .reduce((w, s) => applySuggestion(w, { ...s, weekdays: [weekday] }), week);
}

/** Open suggestions of all schedules; null from a backend without them. */
export async function fetchSuggestions(hass: HomeAssistant): Promise<ScheduleSuggestions | null> {
  try {
    return await hass.callWS<ScheduleSuggestions>({ type: "roommind/schedule_suggestions/list" });
  } catch {
    return null;
  }
}

/** How many suggestions a schedule has: the shared ones plus those of rooms used differently. */
export function suggestionCount(data: ScheduleSuggestions | null, entityId: string): number {
  const entry = data?.schedules[entityId];
  if (!entry) return 0;
  return entry.common.length + entry.per_room.reduce((n, room) => n + room.suggestions.length, 0);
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
