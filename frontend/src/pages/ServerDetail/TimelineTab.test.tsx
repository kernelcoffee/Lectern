// @vitest-environment jsdom
// The Timeline tab's loading effect: under StrictMode's double mount exactly
// one 10 s poll stays alive and none survives the unmount, a poll never starts
// while the previous one is in flight, and a response of a filter the user
// already left is never shown. A row's button holds a bounded summary line.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ServerEvent } from "../../api/events";
import { ToastProvider } from "../../components/Toasts";
import TimelineTab from "./TimelineTab";

const ev = (id: number, message: string): ServerEvent => ({
  id,
  server_id: "srv",
  created_at: "2026-12-18T12:00:00",
  kind: "started",
  message,
  category: "lifecycle",
  touches_files: null,
});

const json = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });

/** Let resolved fetches and the state updates they cause settle. */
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

describe("TimelineTab", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("keeps exactly one poll alive and stops it on unmount", async () => {
    const fetchMock = vi.fn(async (_url: string) => json([ev(1, "first")]));
    vi.stubGlobal("fetch", fetchMock);
    const view = renderTab();
    await flush();
    expect(screen.getByText("first")).toBeTruthy();
    const initial = fetchMock.mock.calls.length;

    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(fetchMock.mock.calls.length - initial).toBe(1);
    await act(() => vi.advanceTimersByTimeAsync(20_000));
    expect(fetchMock.mock.calls.length - initial).toBe(3);

    view.unmount();
    const atUnmount = fetchMock.mock.calls.length;
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(fetchMock.mock.calls.length).toBe(atUnmount);
  });

  it("never starts a poll while the previous one is still in flight", async () => {
    let calls = 0;
    const fetchMock = vi.fn((_url: string) => {
      calls += 1;
      // First load answers; every poll after it hangs (a backend stuck on a lock).
      return calls <= 2 ? Promise.resolve(json([ev(1, "first")])) : new Promise<Response>(() => {});
    });
    vi.stubGlobal("fetch", fetchMock);
    renderTab();
    await flush();
    expect(screen.getByText("first")).toBeTruthy();
    const initial = fetchMock.mock.calls.length;

    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(fetchMock.mock.calls.length - initial).toBe(1);
  });

  it("names a row's button with a bounded line and shows the whole text only when opened", async () => {
    const long = `${"x".repeat(200)}END`;
    vi.stubGlobal("fetch", vi.fn(async () => json([ev(1, long)])));
    renderTab();
    await flush();

    const row = screen.getByRole("button", { expanded: false });
    expect(row.textContent).toContain(`${"x".repeat(120)}…`);
    expect(row.textContent).not.toContain("END");
    expect(screen.queryByText(long)).toBeNull();

    fireEvent.click(row);
    expect(row.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText(long)).toBeTruthy();
  });

  it("marks a row's time with the UTC instant, not the naive backend value", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json([ev(1, "first")])));
    const view = renderTab();
    await flush();

    const time = view.container.querySelector("li time");
    expect(time?.getAttribute("dateTime")).toBe("2026-12-18T12:00:00.000Z");
  });

  it("ignores the late response of a filter the user left", async () => {
    let releaseAll: (r: Response) => void = () => {};
    const fetchMock = vi.fn((url: string) => {
      if (url.includes("category=players")) return Promise.resolve(json([ev(2, "players only")]));
      return new Promise<Response>((resolve) => {
        releaseAll = resolve;
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    renderTab();
    await flush();
    expect(screen.getByText("Loading…")).toBeTruthy();

    fireEvent.click(screen.getByRole("checkbox", { name: "Players" }));
    await flush();
    expect(screen.getByText("players only")).toBeTruthy();

    releaseAll(json([ev(1, "every category")]));
    await flush();
    expect(screen.queryByText("every category")).toBeNull();
    expect(screen.getByText("players only")).toBeTruthy();
    const last = String(fetchMock.mock.calls[fetchMock.mock.calls.length - 1][0]);
    expect(new URL(last, "http://x").searchParams.getAll("category")).toEqual(["players"]);
  });

  it("shows the first-load error with Retry, not the empty text", async () => {
    let fail = true;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        fail
          ? new Response(JSON.stringify({ detail: "Server not found" }), { status: 404 })
          : json([]),
      ),
    );
    renderTab();
    await flush();
    expect(screen.getByText("Could not load the timeline: Server not found")).toBeTruthy();
    expect(screen.queryByText("Nothing recorded yet.")).toBeNull();

    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await flush();
    expect(screen.getByText("Nothing recorded yet.")).toBeTruthy();
  });
});
