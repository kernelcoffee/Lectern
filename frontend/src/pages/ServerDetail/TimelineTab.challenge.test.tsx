// @vitest-environment jsdom
// Challenger tests for the Timeline tab's refresh rules.
import { act, cleanup, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ServerEvent } from "../../api/events";
import { ToastProvider } from "../../components/Toasts";
import TimelineTab from "./TimelineTab";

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

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const flush = () => act(() => vi.advanceTimersByTimeAsync(0));

function renderTab() {
  return render(
    <StrictMode>
      <ToastProvider>
        <TimelineTab serverId="srv" isProxy={false} />
      </ToastProvider>
    </StrictMode>,
  );
}

describe("TimelineTab refresh (challenger)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("does not hide events when more than a page arrived between two polls", async () => {
    // First load: 3 rows, short page, so "oldest reached". Then 147 events
    // arrive before the next poll (ids 4..150); the poll returns 101..150.
    let page: ServerEvent[] = range(3, 1);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const before = new URL(url, "http://x").searchParams.get("before_id");
        if (before !== null) {
          return json(page.length ? range(Math.min(Number(before) - 1, 100), 51) : []);
        }
        return json(page);
      }),
    );
    renderTab();
    await flush();
    expect(screen.getByText("event 3")).toBeTruthy();

    page = range(150, 101);
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(screen.getByText("event 150")).toBeTruthy();

    // Events 4..100 exist on the backend. The tab must either show them or
    // offer a way to reach them; it must not show 1..3 right under 101 with
    // "No older events" as if nothing happened in between.
    const shownOld = screen.queryByText("event 3") !== null;
    const offersOlder = screen.queryByRole("button", { name: "Load older" }) !== null;
    expect(shownOld && !offersOlder).toBe(false);
    expect(offersOlder).toBe(true);
  });

  it("says a refresh failed even when the list loaded empty", async () => {
    let fail = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => (fail ? json({ detail: "boom" }, 500) : json([]))),
    );
    renderTab();
    await flush();
    expect(screen.getByText("Nothing recorded yet.")).toBeTruthy();

    fail = true;
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(screen.getByRole("status").textContent).toContain("Could not refresh: boom.");
  });
});
