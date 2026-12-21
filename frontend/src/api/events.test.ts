import { afterEach, describe, expect, it, vi } from "vitest";
import { getRecentEvents, getServerEvents, serverEventsUrl } from "./events";

describe("serverEventsUrl", () => {
  it("has no query without parameters", () => {
    expect(serverEventsUrl("srv")).toBe("/api/servers/srv/events");
    expect(serverEventsUrl("srv", {})).toBe("/api/servers/srv/events");
  });

  it("carries the limit", () => {
    expect(serverEventsUrl("srv", { limit: 50 })).toBe("/api/servers/srv/events?limit=50");
  });

  it("carries before_id", () => {
    expect(serverEventsUrl("srv", { limit: 50, beforeId: 151 })).toBe(
      "/api/servers/srv/events?limit=50&before_id=151",
    );
  });

  it("repeats category once per selected category", () => {
    const url = serverEventsUrl("srv", { categories: ["players", "changes"] });
    expect(url).toBe("/api/servers/srv/events?category=players&category=changes");
    const params = new URL(url, "http://x").searchParams;
    expect(params.getAll("category")).toEqual(["players", "changes"]);
  });

  it("sends no category for an empty selection", () => {
    expect(serverEventsUrl("srv", { limit: 10, categories: [] })).toBe(
      "/api/servers/srv/events?limit=10",
    );
  });

  it("encodes the server id", () => {
    expect(serverEventsUrl("a/b?c")).toBe("/api/servers/a%2Fb%3Fc/events");
  });
});

describe("getServerEvents", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("requests the built URL and returns the rows", async () => {
    const rows = [
      {
        id: 3,
        server_id: "srv",
        created_at: "2026-12-18T12:00:00",
        kind: "player_joined",
        message: "Steve",
        category: "players",
        touches_files: null,
      },
    ];
    const fetchMock = vi.fn(
      async (_url: string) =>
        new Response(JSON.stringify(rows), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);
    await expect(
      getServerEvents("srv", { limit: 10, categories: ["lifecycle"] }),
    ).resolves.toEqual(rows);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/servers/srv/events?limit=10&category=lifecycle");
  });

  it("rejects with the backend's detail", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ detail: "Server not found" }), {
            status: 404,
            headers: { "Content-Type": "application/json" },
          }),
      ),
    );
    await expect(getServerEvents("gone")).rejects.toThrow("Server not found");
  });
});

describe("getRecentEvents", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  const row = {
    id: 9,
    server_id: "srv",
    server_name: "Survival",
    created_at: "2026-12-18T12:00:00",
    kind: "crashed",
    message: "exit code 1",
    category: "lifecycle",
    touches_files: null,
  };

  function stubFetch() {
    const fetchMock = vi.fn(
      async (_url: string) =>
        new Response(JSON.stringify([row]), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  }

  it("asks the cross-server feed for 30 rows by default", async () => {
    const fetchMock = stubFetch();
    await expect(getRecentEvents()).resolves.toEqual([row]);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/events?limit=30");
  });

  it("passes a given limit", async () => {
    const fetchMock = stubFetch();
    await getRecentEvents(12);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/events?limit=12");
  });
});
