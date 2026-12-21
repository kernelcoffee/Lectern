// Challenger: a newest page that does not overlap the rows already shown
// (more than PAGE events arrived between two polls, e.g. a Carpet bot farm,
// or a phone tab suspended overnight) must not be glued onto the old rows.
// Doing so hides every event between the two as if it never happened, and
// Load older (which pages from the lowest id shown) can never bring them back.
import { describe, expect, it } from "vitest";
import type { ServerEvent } from "../api/events";
import { mergeNewestPage } from "./timeline";

const ev = (id: number): ServerEvent => ({
  id,
  server_id: "srv",
  created_at: "2026-12-18T12:00:00",
  kind: "player_joined",
  message: `event ${id}`,
  category: "players",
  touches_files: null,
});
const range = (from: number, to: number) =>
  Array.from({ length: from - to + 1 }, (_, i) => ev(from - i));
const ids = (rows: ServerEvent[]) => rows.map((e) => e.id);

describe("mergeNewestPage across a gap", () => {
  it("does not keep older rows when the full page does not reach them", () => {
    const known = range(50, 1); // what was shown
    const page = range(150, 101); // 100 events later; 51..100 are not in either
    const merged = mergeNewestPage(known, page, 50);
    // Whatever the fix, rows 1..50 must not sit directly under 101 while
    // 51..100 exist and are not shown.
    expect(ids(merged)).toEqual(ids(page));
  });

  it("still keeps older rows when the page overlaps them", () => {
    const merged = mergeNewestPage(range(60, 1), range(70, 21), 50);
    expect(ids(merged)).toEqual(ids(range(70, 1)));
  });
});
