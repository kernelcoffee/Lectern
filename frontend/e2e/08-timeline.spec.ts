// Smoke tier — the server Timeline tab, the crash banner, the Dashboard feed
// and the Timeline settings, against a stubbed API: the tab and its category
// chips (five on a proxy), filtering done by the backend (`category=`),
// "Load older" by `before_id`, the 10 s refresh that keeps older pages and
// drops a replaced row, rows that open in place, the files marker, an unknown
// kind shown under its category, the loading / empty / error states, a phone
// layout that never scrolls sideways, and the record switches on Settings.
// The page clock is installed so the 10 s poll can be fast-forwarded.

import { test, expect, Page, Route } from "@playwright/test";

const GAME = "e2e-timeline-game";
const PROXY = "e2e-timeline-proxy";

const summary = (id: string, name: string, type: string, status = "stopped") => ({
  id,
  name,
  type,
  mc_version: "26.3",
  loader_version: type === "fabric" ? "0.17.0" : null,
  port: type === "velocity" ? 25599 : 25598,
  memory_mb: 1024,
  status,
  created_at: "2026-01-01T00:00:00",
});

const detail = (id: string, name: string, type: string, status = "stopped") => ({
  ...summary(id, name, type, status),
  jvm_args: "",
  auto_start: false,
  auto_start_delay: 0,
  crash_restart: false,
  stop_command: "stop",
  shutdown_timeout: 30,
  log_retention_days: 7,
  backup_excluded: "",
  backup_max: 5,
  backup_compress: true,
  backup_stop_server: false,
  backup_skip_unchanged: false,
  eula_accepted: true,
  running: false,
});

interface Ev {
  id: number;
  server_id: string;
  created_at: string;
  kind: string;
  message: string;
  category: string;
  touches_files: boolean | null;
}

const ev = (id: number, over: Partial<Ev> = {}): Ev => ({
  id,
  server_id: GAME,
  created_at: "2026-12-18T11:00:00",
  kind: "started",
  message: `event ${id}`,
  category: "lifecycle",
  touches_files: null,
  ...over,
});

/** Rows `from` down to `to`, newest first, as the backend orders them. */
const range = (from: number, to: number) =>
  Array.from({ length: from - to + 1 }, (_, i) => ev(from - i));

interface Reply {
  status?: number;
  body: unknown;
}
type EventsHandler = (q: URLSearchParams) => Reply | Promise<Reply>;

interface Setting {
  key: string;
  type: "int" | "bool";
  label: string;
  help: string;
  unit: string;
  value: number;
  min: number;
  max: number;
  category: string;
}

const days = (cat: string, label: string): Setting => ({
  key: `timeline_${cat}_days`,
  type: "int",
  label,
  help: "Older events are deleted at the next hourly sweep.",
  unit: "days",
  value: 30,
  min: 1,
  max: 365,
  category: "Timeline",
});
const record = (cat: string, label: string): Setting => ({
  key: `timeline_record_${cat}`,
  type: "bool",
  label,
  help: "Actions taken while this is off are never recorded.",
  unit: "",
  value: 1,
  min: 0,
  max: 1,
  category: "Timeline",
});

const initialSettings = (): Setting[] => [
  {
    key: "default_memory_mb",
    type: "int",
    label: "Default server memory",
    help: "Prefilled on the create form.",
    unit: "MB",
    value: 2048,
    min: 512,
    max: 65536,
    category: "Servers",
  },
  days("lifecycle", "Keep lifecycle events"),
  days("backups", "Keep backup events"),
  days("schedules", "Keep schedule events"),
  days("players", "Keep player events"),
  days("changes", "Keep change events"),
  days("console", "Keep console events"),
  record("players", "Record player joins and leaves"),
  record("changes", "Record changes"),
  record("console", "Record console commands"),
  record("schedules", "Record schedule runs"),
];

const json = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

async function stub(
  page: Page,
  opts: {
    events?: EventsHandler;
    /** Every query string sent to the events endpoint, in order. */
    requests?: URLSearchParams[];
    status?: string;
    recent?: unknown[];
    settings?: Setting[];
    /** Captures PATCH /api/settings bodies; `patchError` answers 422. */
    patches?: unknown[];
    patchError?: string;
  } = {},
) {
  const servers = [
    summary(GAME, "Timeline game", "fabric", opts.status),
    summary(PROXY, "Timeline proxy", "velocity"),
  ];
  const details: Record<string, object> = {
    [GAME]: detail(GAME, "Timeline game", "fabric", opts.status),
    [PROXY]: detail(PROXY, "Timeline proxy", "velocity"),
  };
  const events = opts.events ?? (() => ({ body: [] }));
  let settings = opts.settings ?? initialSettings();

  await page.route(
    (url) => url.pathname.startsWith("/api/catalog/"),
    (route) => json(route, []),
  );
  await page.route(
    (url) => url.pathname === "/api/events",
    (route) => json(route, opts.recent ?? []),
  );
  await page.route(
    (url) => url.pathname === "/api/settings",
    (route) => {
      const method = route.request().method();
      if (method === "GET") return json(route, settings);
      if (method === "PATCH") {
        const body = route.request().postDataJSON() as Record<string, number>;
        opts.patches?.push(body);
        if (opts.patchError) return json(route, { detail: opts.patchError }, 422);
        settings = settings.map((s) => (s.key in body ? { ...s, value: body[s.key] } : s));
        return json(route, settings);
      }
      return route.fallback();
    },
  );
  await page.route(
    (url) => url.pathname.startsWith("/api/servers"),
    async (route) => {
      const url = new URL(route.request().url());
      const method = route.request().method();
      if (url.pathname === "/api/servers" && method === "GET") return json(route, servers);
      const one = url.pathname.match(/^\/api\/servers\/([^/]+)$/);
      if (one && method === "GET" && details[one[1]]) return json(route, details[one[1]]);
      const evs = url.pathname.match(/^\/api\/servers\/([^/]+)\/events$/);
      if (evs && method === "GET") {
        opts.requests?.push(url.searchParams);
        const reply = await events(url.searchParams);
        return json(route, reply.body, reply.status ?? 200);
      }
      return route.fallback();
    },
  );
  await page.clock.install();
  await page.goto("/");
}

async function openServer(page: Page, name: string, phone = false) {
  if (phone) await page.getByRole("button", { name: "Open navigation" }).click();
  await page.locator("aside").getByRole("button", { name: new RegExp(name) }).click();
  await expect(page.getByRole("heading", { name })).toBeVisible();
}

async function openTimeline(page: Page, name = "Timeline game", phone = false) {
  await openServer(page, name, phone);
  await page.locator("main").getByRole("button", { name: "Timeline", exact: true }).click();
}

const timeline = (page: Page) => page.getByRole("region", { name: "Timeline events" });
const rows = (page: Page) => timeline(page).locator("li");
const chip = (page: Page, name: string) =>
  page.getByRole("group", { name: "Filter by category" }).getByRole("checkbox", { name });
/** Click the visible chip, as a user does (the checkbox itself is sr-only). */
async function tick(page: Page, name: string) {
  const box = chip(page, name);
  const wasChecked = await box.isChecked();
  await box.locator("xpath=ancestor::label[1]").click();
  if (wasChecked) await expect(box).not.toBeChecked();
  else await expect(box).toBeChecked();
}
/** The categories of the newest events request. */
const lastCategories = (requests: URLSearchParams[]) => () =>
  requests.length ? requests[requests.length - 1].getAll("category") : null;

async function noSideScroll(page: Page, label: string) {
  const { scrollWidth, clientWidth } = await page.evaluate(() => ({
    scrollWidth: document.scrollingElement!.scrollWidth,
    clientWidth: document.scrollingElement!.clientWidth,
  }));
  expect(scrollWidth, `${label} scrolls horizontally`).toBeLessThanOrEqual(clientWidth);
}

test("timeline: tab, chips, filter sent to the backend, marker and unknown kind", async ({
  page,
}) => {
  const requests: URLSearchParams[] = [];
  const list = [
    ev(5, {
      kind: "files_changed",
      category: "changes",
      touches_files: true,
      message: "Saved config/a.yml",
    }),
    ev(4, {
      kind: "settings_changed",
      category: "changes",
      touches_files: false,
      message: "Settings changed: name",
    }),
    ev(3, { kind: "player_teleported", category: "players", message: "Steve" }),
    ev(2, { kind: "started", message: "" }),
    ev(1, { kind: "crashed", message: "exit code 1" }),
  ];
  await stub(page, { requests, events: () => ({ body: list }) });
  await openServer(page, "Timeline game");
  const main = page.locator("main");
  await expect(main.getByRole("button", { name: "Timeline", exact: true })).toHaveCount(1);
  await main.getByRole("button", { name: "Timeline", exact: true }).click();
  await expect(rows(page)).toHaveCount(5);

  // The chips are checkboxes: tab locators stay unambiguous.
  for (const name of ["Console", "Players", "Backups", "Timeline"]) {
    await expect(main.getByRole("button", { name, exact: true }), name).toHaveCount(1);
  }
  await expect(
    page.getByRole("group", { name: "Filter by category" }).getByRole("checkbox"),
  ).toHaveCount(6);
  await expect(timeline(page).getByText("All categories")).toBeVisible();

  // The files marker only on touches_files: true.
  const marker = timeline(page).getByText("files", { exact: true });
  await expect(marker).toHaveCount(1);
  await expect(marker).toHaveAttribute("title", "Changed files in the server directory");
  await expect(rows(page).filter({ hasText: "Saved config/a.yml" })).toContainText("files");

  // An unknown kind shows its category label, never the raw kind.
  const steve = rows(page).filter({ hasText: "Steve" });
  await expect(steve).toContainText("Players");
  await expect(timeline(page)).not.toContainText("player_teleported");

  expect(requests[0].get("limit")).toBe("50");
  expect(requests[0].getAll("category")).toEqual([]);

  await tick(page, "Players");
  await expect.poll(lastCategories(requests)).toEqual(["players"]);
  await tick(page, "Changes");
  await expect.poll(lastCategories(requests)).toEqual(["players", "changes"]);
  await expect(chip(page, "Players")).toBeChecked();
  // The backend filters; the browser shows what it returned.
  await expect(rows(page).filter({ hasText: "exit code 1" })).toHaveCount(1);

  await timeline(page).getByRole("button", { name: "Clear filter" }).click();
  await expect.poll(lastCategories(requests)).toEqual([]);
  await expect(chip(page, "Players")).not.toBeChecked();
});

test("timeline: a proxy has the tab and five chips, no Players", async ({ page }) => {
  await stub(page);
  await openTimeline(page, "Timeline proxy");
  await expect(timeline(page).getByText("Nothing recorded yet.")).toBeVisible();
  const chips = page.getByRole("group", { name: "Filter by category" }).getByRole("checkbox");
  await expect(chips).toHaveCount(5);
  await expect(chip(page, "Players")).toHaveCount(0);
  await expect(chip(page, "Lifecycle")).toHaveCount(1);
});

test("timeline: Load older pages by before_id; the refresh keeps it and drops a replaced row", async ({
  page,
}) => {
  const requests: URLSearchParams[] = [];
  let newest = range(200, 151);
  await stub(page, {
    requests,
    events: (q) => {
      if (q.get("before_id") === "151") return { body: range(150, 141) };
      return { body: newest };
    },
  });
  await openTimeline(page);
  await expect(rows(page)).toHaveCount(50);

  await tick(page, "Lifecycle");
  await expect.poll(lastCategories(requests)).toEqual(["lifecycle"]);
  await expect(rows(page)).toHaveCount(50);

  const older = timeline(page).getByRole("button", { name: "Load older" });
  await older.click();
  await expect(rows(page)).toHaveCount(60);
  const sent = requests[requests.length - 1];
  expect(sent.get("before_id")).toBe("151");
  expect(sent.getAll("category")).toEqual(["lifecycle"]);
  // A page shorter than 50: the oldest kept event is reached.
  await expect(older).toHaveCount(0);
  await expect(timeline(page).getByText(/^No older events\./)).toBeVisible();

  // 190 was replaced by 202 (a merged burst); 201 is new.
  newest = [ev(202), ev(201), ...range(200, 152).filter((e) => e.id !== 190)];
  expect(newest).toHaveLength(50);
  await page.clock.fastForward(10_000);
  await expect(timeline(page).getByText("event 202", { exact: true })).toBeVisible();
  await expect(timeline(page).getByText("event 190", { exact: true })).toHaveCount(0);
  await expect(timeline(page).getByText("event 141", { exact: true })).toHaveCount(1);
  await expect(timeline(page).getByText("event 151", { exact: true })).toHaveCount(1);
  await expect(rows(page)).toHaveCount(61);
});

test("timeline: Load older failing says so and keeps the rows", async ({ page }) => {
  await stub(page, {
    events: (q) =>
      q.get("before_id")
        ? { status: 500, body: { detail: "database is busy" } }
        : { body: range(100, 51) },
  });
  await openTimeline(page);
  await expect(rows(page)).toHaveCount(50);
  const older = timeline(page).getByRole("button", { name: "Load older" });
  await older.click();
  await expect(page.getByRole("alert").filter({ hasText: "database is busy" })).toBeVisible();
  await expect(older).toBeEnabled();
  await expect(rows(page)).toHaveCount(50);
});

test("timeline: loading, empty and filtered-empty look different", async ({ page }) => {
  let release: () => void = () => {};
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  await stub(page, {
    events: async (q) => {
      if (q.getAll("category").length === 0) await gate;
      return { body: [] };
    },
  });
  await openTimeline(page);
  await expect(timeline(page).getByText("Loading…")).toBeVisible();
  await expect(timeline(page).getByText("Nothing recorded yet.")).toHaveCount(0);
  release();
  await expect(timeline(page).getByText("Nothing recorded yet.")).toBeVisible();
  await expect(timeline(page).getByText("Loading…")).toHaveCount(0);

  await tick(page, "Backups");
  await expect(timeline(page).getByText("No events in the selected categories.")).toBeVisible();
  await expect(timeline(page).getByText("Nothing recorded yet.")).toHaveCount(0);
});

test("timeline: first-load error offers Retry; a failed refresh keeps the list", async ({
  page,
}) => {
  let fail = true;
  await stub(page, {
    events: () => (fail ? { status: 500, body: { detail: "boom" } } : { body: range(3, 1) }),
  });
  await openTimeline(page);
  await expect(timeline(page).getByText("Could not load the timeline: boom")).toBeVisible();
  await expect(timeline(page).getByText("Nothing recorded yet.")).toHaveCount(0);

  fail = false;
  await timeline(page).getByRole("button", { name: "Retry" }).click();
  await expect(rows(page)).toHaveCount(3);

  fail = true;
  await page.clock.fastForward(10_000);
  const line = timeline(page).getByRole("status");
  await expect(line).toHaveText("Could not refresh: boom. Showing the events loaded earlier.");
  await expect(rows(page)).toHaveCount(3);

  fail = false;
  await page.clock.fastForward(10_000);
  await expect(line).toHaveCount(0);
  await expect(rows(page)).toHaveCount(3);
});

test("timeline: keyboard toggles a chip and opens a row", async ({ page }) => {
  const requests: URLSearchParams[] = [];
  await stub(page, { requests, events: () => ({ body: [ev(1, { message: "exit code 1" })] }) });
  await openTimeline(page);
  await expect(rows(page)).toHaveCount(1);

  await chip(page, "Lifecycle").focus();
  await page.keyboard.press("Tab");
  await expect(chip(page, "Backups")).toBeFocused();
  await page.keyboard.press("Space");
  await expect(chip(page, "Backups")).toBeChecked();
  await expect.poll(lastCategories(requests)).toEqual(["backups"]);

  const row = rows(page).getByRole("button");
  await expect(row).toHaveAttribute("aria-expanded", "false");
  await row.focus();
  await page.keyboard.press("Enter");
  await expect(row).toHaveAttribute("aria-expanded", "true");
});

test("timeline: the Metrics tab has no events panel", async ({ page }) => {
  await stub(page);
  await openServer(page, "Timeline game");
  await page.locator("main").getByRole("button", { name: "Metrics", exact: true }).click();
  await expect(page.getByText("World size")).toBeVisible();
  await expect(page.locator("main").getByText("Recent events")).toHaveCount(0);
});

test("crash banner: reads lifecycle events, not hidden by newer joins", async ({ page }) => {
  const requests: URLSearchParams[] = [];
  const joins = range(30, 21).map((e) => ({
    ...e,
    kind: "player_joined",
    category: "players",
    message: `Player${e.id}`,
  }));
  await stub(page, {
    status: "crashed",
    requests,
    events: (q) =>
      q.getAll("category").join() === "lifecycle"
        ? { body: [ev(9, { kind: "crashed", message: "exit code 137" })] }
        : { body: joins },
  });
  await openServer(page, "Timeline game");
  await expect(page.locator("p", { hasText: "Crashed: exit code 137" })).toBeVisible();
  const banner = requests.find((q) => q.getAll("category").join() === "lifecycle");
  expect(banner?.get("limit")).toBe("10");
});

test("dashboard: recent events keep their look with server names", async ({ page }) => {
  await stub(page, {
    recent: [
      { ...ev(2, { kind: "crashed", message: "exit code 1" }), server_name: "Timeline game" },
      { ...ev(1, { kind: "backup_created", category: "backups" }), server_name: "Timeline game" },
    ],
  });
  const panel = page.locator("section", {
    has: page.getByRole("heading", { name: "Recent events" }),
  });
  await expect(panel.locator("li")).toHaveCount(2);
  await expect(panel.locator("li").first()).toContainText("Timeline game");
  await expect(panel.locator("li").first()).toContainText("Crashed");
  await expect(panel.locator("li").nth(1)).toContainText("Backup created");
});

test("settings: four record switches; switching one off sends 0", async ({ page }) => {
  const patches: unknown[] = [];
  await stub(page, { patches });
  await page.locator("aside").getByRole("button", { name: "Settings" }).click();
  await expect(page.getByRole("switch")).toHaveCount(4);
  const players = page.getByRole("switch", { name: "Record player joins and leaves" });
  await expect(players).toBeChecked();

  // Lowering a retention says what the next sweep deletes.
  await page.getByLabel("Keep player events").fill("7");
  await expect(
    page.getByText("Events older than 7 days will be deleted within the hour."),
  ).toBeVisible();
  await page.getByLabel("Keep player events").fill("30");
  await expect(page.getByText(/Events older than/)).toHaveCount(0);

  await players.uncheck();
  await page.getByRole("button", { name: "Save changes" }).click();
  await expect(page.getByText("Settings saved.")).toBeVisible();
  expect(patches).toEqual([{ timeline_record_players: 0 }]);
  await expect(players).not.toBeChecked();

  // The stored state shows after a reload.
  await page.reload();
  await page.locator("aside").getByRole("button", { name: "Settings" }).click();
  await expect(page.getByRole("switch", { name: "Record player joins and leaves" })).not.toBeChecked();
  await expect(page.getByRole("switch", { name: "Record changes" })).toBeChecked();
});

test("settings: a 422 shows the error and keeps the edit", async ({ page }) => {
  const patches: unknown[] = [];
  await stub(page, {
    patches,
    patchError: "Record changes must be 0 (off) or 1 (on)",
  });
  await page.locator("aside").getByRole("button", { name: "Settings" }).click();
  const changes = page.getByRole("switch", { name: "Record changes" });
  await changes.uncheck();
  await page.getByRole("button", { name: "Save changes" }).click();
  await expect(
    page.getByRole("alert").filter({ hasText: "Record changes must be 0 (off) or 1 (on)" }),
  ).toBeVisible();
  expect(patches).toEqual([{ timeline_record_changes: 0 }]);
  await expect(changes).not.toBeChecked();
  await expect(page.getByRole("button", { name: "Save changes" })).toBeEnabled();
});

test.describe("phone", () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test("timeline: a 4,000-character message opens without side scroll", async ({ page }) => {
    const long = "A".repeat(4000);
    await stub(page, {
      events: () => ({
        body: [
          ev(2, { kind: "console_command", category: "console", message: long }),
          ev(1, { kind: "files_changed", category: "changes", touches_files: true }),
        ],
      }),
    });
    await openTimeline(page, "Timeline game", true);
    await expect(rows(page)).toHaveCount(2);
    await noSideScroll(page, "timeline tab");

    const row = rows(page).first().getByRole("button");
    await row.click();
    await expect(row).toHaveAttribute("aria-expanded", "true");
    const detailId = await row.getAttribute("aria-controls");
    const opened = page.locator(`[id="${detailId}"]`);
    await expect(opened).toContainText(long);
    await noSideScroll(page, "opened message");
    const fits = await opened.evaluate((el) => el.scrollWidth <= el.clientWidth);
    expect(fits, "the opened message scrolls sideways").toBe(true);

    // Settings on the same phone: four switches, no side scroll.
    await page.getByRole("button", { name: "Open navigation" }).click();
    await page.locator("aside").getByRole("button", { name: "Settings" }).click();
    await expect(page.getByRole("switch")).toHaveCount(4);
    await noSideScroll(page, "settings page");
  });
});
