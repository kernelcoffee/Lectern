import { describe, expect, it } from "vitest";
import { formatBytes, parseUtc, timeAgo, utcDateTime } from "./format";

describe("parseUtc", () => {
  const expected = Date.UTC(2026, 9, 16, 16, 30, 41, 768);

  it("treats a naive timestamp as UTC", () => {
    expect(parseUtc("2026-10-16T16:30:41.768635").getTime()).toBe(expected);
  });

  it("accepts a timestamp that already ends in Z", () => {
    expect(parseUtc("2026-10-16T16:30:41.768635Z").getTime()).toBe(expected);
  });

  it("accepts a numeric offset", () => {
    expect(parseUtc("2026-10-16T18:30:41.768635+02:00").getTime()).toBe(expected);
  });

  it("never yields an invalid date for either form", () => {
    for (const iso of ["2026-10-16T16:30:41", "2026-10-16T16:30:41Z"]) {
      expect(Number.isNaN(parseUtc(iso).getTime())).toBe(false);
    }
  });
});

describe("utcDateTime", () => {
  it("gives a naive backend value its UTC zone", () => {
    expect(utcDateTime("2026-12-18T12:00:00")).toBe("2026-12-18T12:00:00.000Z");
  });

  it("normalises an offset to the same UTC instant", () => {
    expect(utcDateTime("2026-12-18T14:00:00+02:00")).toBe("2026-12-18T12:00:00.000Z");
    expect(utcDateTime("2026-12-18T12:00:00Z")).toBe("2026-12-18T12:00:00.000Z");
  });

  it("returns a value that does not parse unchanged instead of throwing", () => {
    expect(utcDateTime("not a date")).toBe("not a date");
  });
});

describe("timeAgo", () => {
  const now = Date.UTC(2026, 11, 18, 12, 0, 0);
  const ago = (ms: number) => new Date(now - ms).toISOString().replace("Z", "");
  const MIN = 60_000;

  it("says just now under half a minute", () => {
    expect(timeAgo(ago(0), now)).toBe("just now");
    expect(timeAgo(ago(29_000), now)).toBe("just now");
  });

  it("counts minutes below an hour", () => {
    expect(timeAgo(ago(MIN), now)).toBe("1m ago");
    expect(timeAgo(ago(59 * MIN), now)).toBe("59m ago");
  });

  it("counts hours below a day", () => {
    expect(timeAgo(ago(60 * MIN), now)).toBe("1h ago");
    expect(timeAgo(ago(23 * 60 * MIN), now)).toBe("23h ago");
  });

  it("counts days below a week", () => {
    expect(timeAgo(ago(24 * 60 * MIN), now)).toBe("1d ago");
    expect(timeAgo(ago(6 * 24 * 60 * MIN), now)).toBe("6d ago");
  });

  it("shows the date from a week on", () => {
    const iso = ago(7 * 24 * 60 * MIN);
    expect(timeAgo(iso, now)).toBe(parseUtc(iso).toLocaleDateString());
  });

  it("reads a naive timestamp as UTC", () => {
    expect(timeAgo("2026-12-18T11:55:00", now)).toBe("5m ago");
  });
});

describe("formatBytes", () => {
  it("picks the unit by magnitude", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(2048)).toBe("2 KB");
    expect(formatBytes(1.5 * (1 << 20))).toBe("1.5 MB");
  });
});
