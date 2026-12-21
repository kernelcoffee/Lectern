// Server timeline: labels and dots for event kinds and categories, and the
// paging rules the Timeline tab applies to the pages it fetches. Pure, no
// React, so vitest covers it. The kinds and the paging contract are those of
// GET /api/servers/{id}/events (docs/reference/api.md).

import type { EventCategory, ServerEvent } from "../api/events";
import type { AppSetting } from "../api/settings";

export interface KindStyle {
  label: string;
  /** Tailwind background class of the dot, written out in full for the JIT. */
  dot: string;
}

export interface CategoryInfo extends KindStyle {
  key: EventCategory;
}

/** The six categories, in the order the filter shows them. */
export const CATEGORIES: readonly CategoryInfo[] = [
  { key: "lifecycle", label: "Lifecycle", dot: "bg-slate-500" },
  { key: "backups", label: "Backups", dot: "bg-emerald-500" },
  { key: "schedules", label: "Schedules", dot: "bg-violet-500" },
  { key: "players", label: "Players", dot: "bg-emerald-400" },
  { key: "changes", label: "Changes", dot: "bg-sky-500" },
  { key: "console", label: "Console", dot: "bg-slate-400" },
];

/**
 * Short area label and dot per kind; the backend message is the sentence.
 * The first ten are the Dashboard's kinds and keep their earlier look.
 */
export const KIND: Readonly<Record<string, KindStyle>> = {
  started: { label: "Started", dot: "bg-emerald-500" },
  stopped: { label: "Stopped", dot: "bg-slate-500" },
  crashed: { label: "Crashed", dot: "bg-red-500" },
  crash_restart: { label: "Auto-restart", dot: "bg-amber-500" },
  crash_gave_up: { label: "Auto-restart gave up", dot: "bg-red-500" },
  backup_created: { label: "Backup created", dot: "bg-emerald-500" },
  backup_restored: { label: "Backup restored", dot: "bg-sky-500" },
  backup_failed: { label: "Backup failed", dot: "bg-red-500" },
  schedule_failed: { label: "Schedule failed", dot: "bg-amber-500" },
  mods_updated: { label: "Mods updated", dot: "bg-sky-500" },

  schedule_ran: { label: "Schedule ran", dot: "bg-violet-500" },
  player_joined: { label: "Joined", dot: "bg-emerald-400" },
  player_left: { label: "Left", dot: "bg-slate-500" },
  console_command: { label: "Command", dot: "bg-slate-400" },
  content_changed: { label: "Content", dot: "bg-sky-500" },
  properties_changed: { label: "Properties", dot: "bg-sky-500" },
  settings_changed: { label: "Settings", dot: "bg-sky-500" },
  files_changed: { label: "Files", dot: "bg-sky-500" },
  playerlist_changed: { label: "Player list", dot: "bg-sky-500" },
  player_kicked: { label: "Kick", dot: "bg-amber-500" },
  world_imported: { label: "World", dot: "bg-sky-500" },
  version_changed: { label: "Version", dot: "bg-sky-500" },
  proxy_linked: { label: "Proxy", dot: "bg-sky-500" },
  eula_accepted: { label: "EULA", dot: "bg-sky-500" },
  schedule_changed: { label: "Schedule", dot: "bg-sky-500" },
  backup_deleted: { label: "Backup deleted", dot: "bg-amber-500" },
  pack_offered: { label: "Resource pack", dot: "bg-sky-500" },
  server_cloned: { label: "Server", dot: "bg-sky-500" },
  server_created: { label: "Server", dot: "bg-sky-500" },
  change_failed: { label: "Change failed", dot: "bg-red-500" },
};

/** The category's label and dot; Lifecycle for a value this build lacks. */
export function categoryInfo(category: EventCategory): CategoryInfo {
  return CATEGORIES.find((c) => c.key === category) ?? CATEGORIES[0];
}

/** Label and dot of a kind; an unknown kind shows its category, never itself. */
export function describeKind(kind: string, category: EventCategory): KindStyle {
  // Own keys only: "constructor" or "toString" must fall back too.
  if (Object.prototype.hasOwnProperty.call(KIND, kind)) return KIND[kind];
  const { label, dot } = categoryInfo(category);
  return { label, dot };
}

/** Rows per page of the Timeline tab. */
export const PAGE = 50;

/** Smallest id of a list of events, or null when it is empty. */
export function lowestId(rows: readonly ServerEvent[]): number | null {
  return rows.reduce<number | null>((low, e) => (low === null || e.id < low ? e.id : low), null);
}

/**
 * True when a newest page reaches the rows already shown: some known row has
 * an id at or above the page's lowest id. Ids only grow, so no event then lies
 * between the page and the known rows below it. False when more than a page of
 * events arrived since the rows were loaded (a tab suspended overnight, a bot
 * farm), or when nothing is known.
 */
export function reachesKnown(known: readonly ServerEvent[], page: readonly ServerEvent[]): boolean {
  const floor = lowestId(page);
  return floor !== null && known.some((e) => e.id >= floor);
}

/**
 * Apply a fresh newest page to the rows shown. A page shorter than `limit`
 * is the whole list. A full page that reaches the known rows replaces the rows
 * it covers and keeps the older rows already loaded below its lowest id, so a
 * row replaced by a newer one (a merged file-change burst) disappears and
 * nothing is listed twice. A full page that does not reach them replaces the
 * list: keeping them would hide the events in between.
 */
export function mergeNewestPage(
  known: readonly ServerEvent[],
  page: readonly ServerEvent[],
  limit: number,
): ServerEvent[] {
  const floor = lowestId(page);
  if (page.length < limit || floor === null || !reachesKnown(known, page)) return [...page];
  return [...page, ...known.filter((e) => e.id < floor)];
}

/** Append an older page: only its rows below the lowest id already shown. */
export function appendOlderPage(
  known: readonly ServerEvent[],
  page: readonly ServerEvent[],
): ServerEvent[] {
  const floor = lowestId(known);
  if (floor === null) return [...page];
  return [...known, ...page.filter((e) => e.id < floor)];
}

/** The rows shown and whether the oldest kept event is among them. */
export interface LoadedRows {
  rows: ServerEvent[];
  /** A page shorter than the limit came back: nothing older is kept. */
  end: boolean;
}

/**
 * Apply a polled newest page. A short page is the whole list and reaches the
 * oldest event. A full page that does not reach the known rows replaces them
 * and leaves older events to fetch, so "Load older" is offered again and pages
 * down into the gap. Otherwise the older rows (and whether the oldest was
 * reached) stay.
 */
export function applyNewestPage(
  prev: LoadedRows,
  page: readonly ServerEvent[],
  limit: number,
): LoadedRows {
  if (page.length < limit) return { rows: [...page], end: true };
  if (!reachesKnown(prev.rows, page)) return { rows: [...page], end: false };
  return { rows: mergeNewestPage(prev.rows, page, limit), end: prev.end };
}

/**
 * Apply an older page fetched with `before_id = beforeId`. When the list no
 * longer reaches down to that cursor (a newest page that did not reach the
 * rows replaced it meanwhile), appending would leave a gap, so the page is
 * dropped and the list stays as it is.
 */
export function applyOlderPage(
  prev: LoadedRows,
  beforeId: number,
  page: readonly ServerEvent[],
  limit: number,
): LoadedRows {
  const low = lowestId(prev.rows);
  if (low === null || low > beforeId) return prev;
  return { rows: appendOlderPage(prev.rows, page), end: prev.end || page.length < limit };
}

/** Longest message text a row's summary line (its button name) holds. */
export const LINE_MAX = 120;

/**
 * The message as the one-line summary of a row: at most LINE_MAX characters
 * (code points), with an ellipsis when cut. The whole text is shown only when
 * the row is opened, so a 4,000-character command never becomes a button name.
 */
export function messageLine(message: string): string {
  const chars = Array.from(message);
  return chars.length <= LINE_MAX ? message : `${chars.slice(0, LINE_MAX).join("")}…`;
}

const RETENTION_KEY = /^timeline_[a-z]+_days$/;

/**
 * True when `value` shortens a timeline retention setting below its stored
 * value (and is itself allowed): the next sweep deletes the events beyond it.
 */
export function lowersRetention(setting: AppSetting, value: number): boolean {
  return (
    RETENTION_KEY.test(setting.key) &&
    Number.isInteger(value) &&
    value >= setting.min &&
    value < setting.value
  );
}
