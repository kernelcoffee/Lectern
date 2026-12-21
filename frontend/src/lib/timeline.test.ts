import { describe, expect, it } from "vitest";
import type { EventCategory, ServerEvent } from "../api/events";
import type { AppSetting } from "../api/settings";
import {
  appendOlderPage,
  applyNewestPage,
  applyOlderPage,
  CATEGORIES,
  categoryInfo,
  describeKind,
  KIND,
  LINE_MAX,
  lowersRetention,
  lowestId,
  mergeNewestPage,
  messageLine,
  reachesKnown,
} from "./timeline";

/** Every kind the backend writes, by category (the API contract). */
const CONTRACT_KINDS: Record<EventCategory, string[]> = {
  lifecycle: ["started", "stopped", "crashed", "crash_restart", "crash_gave_up"],
  backups: ["backup_created", "backup_restored", "backup_failed"],
  schedules: ["schedule_ran", "schedule_failed"],
  players: ["player_joined", "player_left"],
  console: ["console_command"],
  changes: [
    "content_changed",
    "mods_updated",
    "properties_changed",
    "settings_changed",
    "files_changed",
    "playerlist_changed",
    "player_kicked",
    "world_imported",
    "version_changed",
    "proxy_linked",
    "eula_accepted",
    "schedule_changed",
    "backup_deleted",
    "pack_offered",
    "server_cloned",
    "server_created",
    "change_failed",
  ],
};

const ev = (id: number, category: EventCategory = "lifecycle"): ServerEvent => ({
  id,
  server_id: "srv",
  created_at: "2026-12-18T12:00:00",
  kind: "started",
  message: `event ${id}`,
  category,
  touches_files: null,
});

/** Rows `from` down to `to`, newest first, as the backend orders them. */
const range = (from: number, to: number) =>
  Array.from({ length: from - to + 1 }, (_, i) => ev(from - i));

const ids = (rows: ServerEvent[]) => rows.map((e) => e.id);

describe("CATEGORIES", () => {
  it("lists the six categories in the filter order", () => {
    expect(CATEGORIES.map((c) => c.label)).toEqual([
      "Lifecycle",
      "Backups",
      "Schedules",
      "Players",
      "Changes",
      "Console",
    ]);
  });
});

describe("describeKind", () => {
  it("has its own label for every kind of the contract", () => {
    for (const [category, kinds] of Object.entries(CONTRACT_KINDS)) {
      for (const kind of kinds) {
        expect(Object.keys(KIND), `${category}/${kind}`).toContain(kind);
        const style = describeKind(kind, category as EventCategory);
        expect(style.label).not.toBe("");
        expect(style.label).not.toBe(kind);
        expect(style.dot).toMatch(/^bg-[a-z]+-\d{3}$/);
      }
    }
  });

  it("keeps the Dashboard labels and dots", () => {
    expect(describeKind("crash_gave_up", "lifecycle")).toEqual({
      label: "Auto-restart gave up",
      dot: "bg-red-500",
    });
    expect(describeKind("mods_updated", "changes")).toEqual({
      label: "Mods updated",
      dot: "bg-sky-500",
    });
  });

  it("marks a failed change red", () => {
    expect(describeKind("change_failed", "changes")).toEqual({
      label: "Change failed",
      dot: "bg-red-500",
    });
  });

  it("shows an unknown kind under its category, never the raw kind", () => {
    expect(describeKind("player_teleported", "players")).toEqual({
      label: "Players",
      dot: "bg-emerald-400",
    });
    expect(describeKind("something_new", "console").label).toBe("Console");
  });

  it("does not take inherited object keys for kinds", () => {
    expect(describeKind("constructor", "backups").label).toBe("Backups");
    expect(describeKind("toString", "changes").label).toBe("Changes");
  });

  it("falls back to Lifecycle for a category this build does not know", () => {
    expect(categoryInfo("bogus" as EventCategory).label).toBe("Lifecycle");
  });
});

describe("lowestId", () => {
  it("is null for no rows and the smallest id otherwise", () => {
    expect(lowestId([])).toBeNull();
    expect(lowestId([ev(7), ev(3), ev(5)])).toBe(3);
  });
});

describe("mergeNewestPage", () => {
  it("replaces the whole list with a page shorter than the limit", () => {
    const known = range(60, 1);
    expect(ids(mergeNewestPage(known, range(5, 1), 50))).toEqual([5, 4, 3, 2, 1]);
  });

  it("empties the list when the page is empty", () => {
    expect(mergeNewestPage(range(3, 1), [], 50)).toEqual([]);
  });

  it("keeps older rows already loaded below a full page", () => {
    const known = range(60, 1); // two pages loaded
    const merged = mergeNewestPage(known, range(62, 13), 50);
    expect(ids(merged)).toEqual(ids(range(62, 1)));
  });

  it("drops a row the newest page no longer holds", () => {
    // 58 was a burst row replaced by 63 with a higher count.
    const known = range(60, 1);
    const page = [ev(63), ...range(62, 13).filter((e) => e.id !== 58)];
    expect(page).toHaveLength(50);
    const merged = mergeNewestPage(known, page, 50);
    expect(ids(merged)).not.toContain(58);
    expect(ids(merged)[0]).toBe(63);
    expect(ids(merged)[merged.length - 1]).toBe(1);
  });

  it("never lists a row twice", () => {
    const merged = mergeNewestPage(range(60, 1), range(55, 6), 50);
    expect(new Set(ids(merged)).size).toBe(merged.length);
    expect(ids(merged)).toEqual(ids(range(55, 1)));
  });

  it("drops the known rows when a full page does not reach them", () => {
    // 51..100 arrived between two polls and are in neither list.
    expect(ids(mergeNewestPage(range(50, 1), range(150, 101), 50))).toEqual(ids(range(150, 101)));
  });
});

describe("reachesKnown", () => {
  it("is true when a known row is at or above the page's lowest id", () => {
    expect(reachesKnown(range(60, 1), range(70, 21))).toBe(true);
    expect(reachesKnown(range(21, 1), range(70, 21))).toBe(true);
  });

  it("is false across a gap, with nothing known, or for an empty page", () => {
    expect(reachesKnown(range(20, 1), range(70, 21))).toBe(false);
    expect(reachesKnown([], range(70, 21))).toBe(false);
    expect(reachesKnown(range(3, 1), [])).toBe(false);
  });

  it("counts a known row the page no longer holds (a replaced burst row)", () => {
    // 25 was replaced by 71; the known rows still reach the page's floor (21).
    const page = [ev(71), ...range(70, 21).filter((e) => e.id !== 25)];
    expect(page).toHaveLength(50);
    expect(reachesKnown(range(30, 1), page)).toBe(true);
  });

  it("reports a gap when it cannot tell, which costs a Load older, never a hidden row", () => {
    // Known rows end at 21, just below the floor (22): nothing proves 22..70
    // were seen, so the page is treated as not reaching them.
    expect(reachesKnown(range(21, 1), range(71, 22))).toBe(false);
  });
});

describe("applyNewestPage", () => {
  it("marks the oldest reached for a short page", () => {
    const next = applyNewestPage({ rows: range(60, 1), end: false }, range(5, 1), 50);
    expect(ids(next.rows)).toEqual([5, 4, 3, 2, 1]);
    expect(next.end).toBe(true);
  });

  it("keeps the older rows and the end flag when a full page overlaps", () => {
    const next = applyNewestPage({ rows: range(60, 1), end: true }, range(70, 21), 50);
    expect(ids(next.rows)).toEqual(ids(range(70, 1)));
    expect(next.end).toBe(true);
    const open = applyNewestPage({ rows: range(60, 11), end: false }, range(70, 21), 50);
    expect(open.end).toBe(false);
  });

  it("offers older events again when a full page does not reach the rows", () => {
    // First load was short (end), then 147 events arrived before the poll.
    const next = applyNewestPage({ rows: range(3, 1), end: true }, range(150, 101), 50);
    expect(ids(next.rows)).toEqual(ids(range(150, 101)));
    expect(next.end).toBe(false);
  });

  it("offers older events when the list was empty and a full page arrives", () => {
    const next = applyNewestPage({ rows: [], end: true }, range(50, 1), 50);
    expect(next.end).toBe(false);
  });
});

describe("applyOlderPage", () => {
  it("appends below the cursor and marks the end on a short page", () => {
    const next = applyOlderPage({ rows: range(60, 11), end: false }, 11, range(10, 1), 50);
    expect(ids(next.rows)).toEqual(ids(range(60, 1)));
    expect(next.end).toBe(true);
  });

  it("keeps offering older events after a full page", () => {
    const next = applyOlderPage({ rows: range(100, 51), end: false }, 51, range(50, 1), 50);
    expect(ids(next.rows)).toEqual(ids(range(100, 1)));
    expect(next.end).toBe(false);
  });

  it("drops the page when a newest page replaced the list across a gap meanwhile", () => {
    // Load older asked before 51; a poll then replaced the list with 201..250.
    const prev = { rows: range(250, 201), end: false };
    expect(applyOlderPage(prev, 51, range(50, 1), 50)).toBe(prev);
  });

  it("appends only the rows below the list when a poll moved its lowest row down", () => {
    const next = applyOlderPage({ rows: range(60, 6), end: false }, 11, range(10, 1), 50);
    expect(ids(next.rows)).toEqual(ids(range(60, 1)));
  });
});

describe("messageLine", () => {
  it("keeps a message up to the bound as it is", () => {
    expect(messageLine("")).toBe("");
    const exact = "a".repeat(LINE_MAX);
    expect(messageLine(exact)).toBe(exact);
  });

  it("cuts a longer message and marks the cut", () => {
    const line = messageLine("A".repeat(4000));
    expect(line).toBe(`${"A".repeat(LINE_MAX)}…`);
  });

  it("never splits a character made of two code units", () => {
    const line = messageLine("😀".repeat(LINE_MAX + 5));
    expect(line).toBe(`${"😀".repeat(LINE_MAX)}…`);
  });
});

describe("appendOlderPage", () => {
  it("appends the older rows after the known ones, in order", () => {
    expect(ids(appendOlderPage(range(60, 11), range(10, 1)))).toEqual(ids(range(60, 1)));
  });

  it("skips rows already shown", () => {
    // A poll moved the list on while the older request ran.
    expect(ids(appendOlderPage(range(60, 11), range(15, 6)))).toEqual(ids(range(60, 6)));
  });

  it("takes the page as is when nothing is known", () => {
    expect(ids(appendOlderPage([], range(3, 1)))).toEqual([3, 2, 1]);
  });
});

describe("lowersRetention", () => {
  const days: AppSetting = {
    key: "timeline_players_days",
    type: "int",
    label: "Keep player events",
    help: "",
    unit: "days",
    value: 30,
    min: 1,
    max: 365,
    category: "Timeline",
  };

  it("is true for a lower allowed number of days", () => {
    expect(lowersRetention(days, 7)).toBe(true);
    expect(lowersRetention(days, 1)).toBe(true);
  });

  it("is false for the same, a higher or an invalid value", () => {
    expect(lowersRetention(days, 30)).toBe(false);
    expect(lowersRetention(days, 90)).toBe(false);
    expect(lowersRetention(days, 0)).toBe(false);
    expect(lowersRetention(days, 2.5)).toBe(false);
  });

  it("is false for a setting that is not a timeline retention", () => {
    expect(lowersRetention({ ...days, key: "upload_max_mb", category: "Uploads" }, 7)).toBe(
      false,
    );
    expect(
      lowersRetention({ ...days, key: "timeline_record_players", type: "bool", value: 1 }, 0),
    ).toBe(false);
  });
});
