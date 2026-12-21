// @vitest-environment jsdom
// QA tests for the Timeline tab, through the component and a fetch stub at
// the network boundary: the category parameters sent, Load older paging,
// refreshes that keep older pages and drop replaced rows, the refresh-error
// line, the files marker, unknown kinds, the proxy chips and text rendering.
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { EventCategory, ServerEvent } from "../../api/events";
import { ToastProvider } from "../../components/Toasts";
import TimelineTab from "./TimelineTab";

const ev = (id: number, over: Partial<ServerEvent> = {}): ServerEvent => ({
  id,
  server_id: "srv",
  created_at: "2026-12-18T12:00:00",
  kind: "player_joined",
  message: `event ${id}`,
  category: "players",
  touches_files: null,
  ...over,
});
/** Rows ``from`` down to ``to`` (id descending, as the backend sends them). */
const range = (from: number, to: number) =>
  Array.from({ length: from - to + 1 }, (_, i) => ev(from - i));

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const flush = () => act(() => vi.advanceTimersByTimeAsync(0));
const poll = () => act(() => vi.advanceTimersByTimeAsync(10_000));

type Query = { categories: string[]; beforeId: number | null; limit: string | null };
const parse = (url: string): Query => {
  const params = new URL(url, "http://x").searchParams;
  const before = params.get("before_id");
  return {
    categories: params.getAll("category"),
    beforeId: before === null ? null : Number(before),
    limit: params.get("limit"),
  };
};

function renderTab(isProxy = false) {
  return render(
    <StrictMode>
      <ToastProvider>
        <TimelineTab serverId="srv" isProxy={isProxy} />
      </ToastProvider>
    </StrictMode>,
  );
}

/** Messages of the rows shown, top to bottom. */
const shown = (container: HTMLElement) =>
  Array.from(container.querySelectorAll("li")).map(
    (li) => li.querySelector("button span.truncate")?.textContent ?? "",
  );

describe("TimelineTab (QA)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("sends exactly the ticked categories, and none once the filter is cleared", async () => {
    const fetchMock = vi.fn(async (_url: string) => json([ev(1)]));
    vi.stubGlobal("fetch", fetchMock);
    renderTab();
    await flush();
    const last = () => parse(String(fetchMock.mock.calls[fetchMock.mock.calls.length - 1][0]));
    expect(last()).toEqual({ categories: [], beforeId: null, limit: "50" });

    fireEvent.click(screen.getByRole("checkbox", { name: "Changes" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Players" }));
    await flush();
    expect(last().categories.sort()).toEqual(["changes", "players"]);

    // A poll repeats the same filter.
    await poll();
    expect(last().categories.sort()).toEqual(["changes", "players"]);

    fireEvent.click(screen.getByRole("button", { name: "Clear filter" }));
    await flush();
    expect(last().categories).toEqual([]);
    expect(screen.getByText("All categories")).toBeTruthy();
  });

  it("goes back to Loading… on a filter change until the new page arrives", async () => {
    let release: (r: Response) => void = () => {};
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) =>
        parse(url).categories.length === 0
          ? Promise.resolve(json([ev(1)]))
          : new Promise<Response>((resolve) => {
              release = resolve;
            }),
      ),
    );
    renderTab();
    await flush();
    expect(screen.getByText("event 1")).toBeTruthy();

    fireEvent.click(screen.getByRole("checkbox", { name: "Console" }));
    await flush();
    expect(screen.getByText("Loading…")).toBeTruthy();
    expect(screen.queryByText("event 1")).toBeNull();
    expect(screen.queryByText("No events in the selected categories.")).toBeNull();

    release(json([]));
    await flush();
    expect(screen.getByText("No events in the selected categories.")).toBeTruthy();
  });

  it("loads older rows by before_id with the same categories, once each, until a short page", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      const q = parse(url);
      if (q.beforeId === null) return json(range(100, 51));
      if (q.beforeId === 51) return json(range(50, 1).slice(0, 20)); // 50..31: short page
      return json([]);
    });
    vi.stubGlobal("fetch", fetchMock);
    const view = renderTab();
    fireEvent.click(screen.getByRole("checkbox", { name: "Players" }));
    await flush();
    expect(view.container.querySelectorAll("li")).toHaveLength(50);

    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    await flush();
    const older = fetchMock.mock.calls
      .map((c) => parse(String(c[0])))
      .filter((q) => q.beforeId !== null);
    expect(older).toEqual([{ categories: ["players"], beforeId: 51, limit: "50" }]);

    const messages = shown(view.container);
    expect(messages).toHaveLength(70);
    expect(new Set(messages).size).toBe(70);
    expect(messages[0]).toBe("event 100");
    expect(messages[69]).toBe("event 31");
    // The short page was the last: no more Load older, and the end is explained.
    expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
    expect(screen.getByText(/No older events\./)).toBeTruthy();
  });

  it("hides Load older when the first page is shorter than 50", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json(range(49, 1))));
    renderTab();
    await flush();
    expect(screen.getByText("event 49")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
  });

  it("keeps older pages on refresh, shows new rows once, and drops a replaced burst row", async () => {
    let newest: ServerEvent[] = range(100, 51);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const q = parse(url);
        if (q.beforeId === null) return json(newest);
        return json(range(Math.min(q.beforeId - 1, 50), 1));
      }),
    );
    const view = renderTab();
    await flush();
    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    await flush();
    expect(shown(view.container)).toHaveLength(100);

    // A burst row (id 99) was replaced by a merged one (id 102); one new event (101).
    const merged = ev(102, {
      kind: "files_changed",
      category: "changes",
      message: "2 file changes: Saved a.yml; Saved b.yml",
      touches_files: true,
    });
    newest = [merged, ev(101), ...range(100, 52).filter((e) => e.id !== 99)];
    expect(newest).toHaveLength(50);
    await poll();

    const messages = shown(view.container);
    expect(messages[0]).toBe("2 file changes: Saved a.yml; Saved b.yml");
    expect(messages[1]).toBe("event 101");
    expect(messages).not.toContain("event 99");
    expect(messages).toContain("event 51"); // the older page stayed, whole
    expect(messages).toContain("event 1");
    expect(new Set(messages).size).toBe(messages.length);
  });

  it("keeps the list on a failed refresh and clears the line on the next success", async () => {
    let fail = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => (fail ? json({ detail: "database is locked" }, 500) : json([ev(1)]))),
    );
    renderTab();
    await flush();
    fail = true;
    await poll();
    expect(screen.getByRole("status").textContent).toBe(
      "Could not refresh: database is locked. Showing the events loaded earlier.",
    );
    expect(screen.getByText("event 1")).toBeTruthy();

    fail = false;
    await poll();
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByText("event 1")).toBeTruthy();
  });

  it("keeps the rows and says so when Load older fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) =>
        parse(url).beforeId === null ? json(range(50, 1)) : json({ detail: "boom" }, 500),
      ),
    );
    const view = renderTab();
    await flush();
    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    await flush();
    expect(screen.getByText("boom")).toBeTruthy(); // the error toast
    expect(shown(view.container)).toHaveLength(50);
    const button = screen.getByRole("button", { name: "Load older" }) as HTMLButtonElement;
    expect(button.disabled).toBe(false);
  });

  it("shows the files marker only for touches_files true", async () => {
    const rows: ServerEvent[] = [
      ev(3, { kind: "files_changed", category: "changes", message: "yes", touches_files: true }),
      ev(2, { kind: "settings_changed", category: "changes", message: "no", touches_files: false }),
      ev(1, { kind: "crashed", category: "lifecycle", message: "unknown", touches_files: null }),
    ];
    vi.stubGlobal("fetch", vi.fn(async () => json(rows)));
    const view = renderTab();
    await flush();
    const items = Array.from(view.container.querySelectorAll("li"));
    const marked = items.map((li) => within(li).queryByText("files") !== null);
    expect(marked).toEqual([true, false, false]);
  });

  it("shows a kind it does not know under its category's label, never the raw kind", async () => {
    const rows: ServerEvent[] = [
      ev(2, { kind: "player_teleported", category: "players", message: "Steve" }),
      ev(1, { kind: "future_change", category: "changes" as EventCategory, message: "x" }),
    ];
    vi.stubGlobal("fetch", vi.fn(async () => json(rows)));
    const view = renderTab();
    await flush();
    const text = view.container.textContent ?? "";
    expect(text).not.toContain("player_teleported");
    expect(text).not.toContain("future_change");
    const labels = Array.from(view.container.querySelectorAll("li")).map((li) =>
      within(li).getAllByRole("button")[0].textContent,
    );
    expect(labels[0]).toMatch(/^Players/);
    expect(labels[1]).toMatch(/^Changes/);
  });

  it("offers five chips on a proxy, without Players", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json([])));
    renderTab(true);
    await flush();
    const chips = screen.getAllByRole("checkbox").map((c) => c.closest("label")?.textContent);
    expect(chips).toEqual(["Lifecycle", "Backups", "Schedules", "Changes", "Console"]);
    expect(screen.queryByRole("checkbox", { name: "Players" })).toBeNull();
  });

  it("renders a message holding markup as text, never as HTML", async () => {
    const hostile = '<img src=x onerror="alert(1)"><b>bold</b>';
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => json([ev(1, { kind: "console_command", category: "console", message: hostile })])),
    );
    const view = renderTab();
    await flush();
    fireEvent.click(screen.getByRole("button", { expanded: false }));
    expect(view.container.querySelector("img")).toBeNull();
    expect(view.container.querySelector("b")).toBeNull();
    // Shown as typed, in the summary line and in the opened detail.
    expect(screen.getAllByText(hostile)).toHaveLength(2);
  });

  it("adds no button named like a server tab", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        json([
          ev(2, { kind: "console_command", category: "console", message: "" }),
          ev(1, { kind: "player_left", category: "players", message: "" }),
        ]),
      ),
    );
    renderTab();
    await flush();
    for (const name of ["Console", "Players", "Backups", "Timeline"]) {
      expect(screen.queryAllByRole("button", { name })).toHaveLength(0);
    }
  });
});
