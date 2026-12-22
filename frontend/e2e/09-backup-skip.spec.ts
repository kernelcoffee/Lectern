// Smoke tier — the per-server option "Skip scheduled backups when nothing
// changed" on the Properties tab, on a phone, against a stubbed API: the field
// shows the stored value, Save sends a real boolean through
// PATCH /api/servers/{id}, a 422 validation body stays on the screen, and the
// page never scrolls sideways.

import { test, expect, Page, Route } from "@playwright/test";

const ID = "e2e-backup-skip";
const LABEL = "Skip scheduled backups when nothing changed";

const summary = {
  id: ID,
  name: "Skip game",
  type: "fabric",
  mc_version: "26.3",
  loader_version: "0.17.0",
  port: 25597,
  memory_mb: 1024,
  status: "stopped",
  created_at: "2026-01-01T00:00:00",
};

const detail = (skip: boolean) => ({
  ...summary,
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
  backup_skip_unchanged: skip,
  eula_accepted: true,
  running: false,
  msmp: null,
});

/** FastAPI's answer to a non-boolean `backup_skip_unchanged`. */
const VALIDATION_BODY = {
  detail: [
    {
      type: "bool_type",
      loc: ["body", "backup_skip_unchanged"],
      msg: "Input should be a valid boolean",
      input: "true",
    },
  ],
};

const json = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

/** Stubs every request the server page makes; `reject` answers the settings
 *  PATCH with the validation body instead of storing the value. */
async function stub(page: Page, opts: { reject?: boolean } = {}) {
  let stored = false;
  await page.route(
    (url) => url.pathname.startsWith("/api/catalog/"),
    (route) => json(route, []),
  );
  await page.route(
    (url) => url.pathname === "/api/events",
    (route) => json(route, []),
  );
  await page.route(
    (url) => url.pathname.startsWith("/api/servers"),
    async (route) => {
      const { pathname } = new URL(route.request().url());
      const method = route.request().method();
      if (pathname === "/api/servers" && method === "GET") return json(route, [summary]);
      if (pathname === `/api/servers/${ID}` && method === "GET") return json(route, detail(stored));
      if (pathname === `/api/servers/${ID}` && method === "PATCH") {
        if (opts.reject) return json(route, VALIDATION_BODY, 422);
        const body = route.request().postDataJSON() as { backup_skip_unchanged?: boolean };
        stored = body.backup_skip_unchanged === true;
        return json(route, detail(stored));
      }
      if (pathname === `/api/servers/${ID}/properties` && method === "GET")
        return json(route, { properties: {}, definitions: {}, applied_live: [] });
      if (pathname === `/api/servers/${ID}/events` && method === "GET") return json(route, []);
      return route.fallback();
    },
  );
  await page.goto("/");
}

async function openProperties(page: Page) {
  await page.getByRole("button", { name: "Open navigation" }).click();
  await page.locator("aside").getByRole("button", { name: /Skip game/ }).click();
  await expect(page.getByRole("heading", { name: "Skip game" })).toBeVisible();
  await page.locator("main").getByRole("button", { name: "Properties", exact: true }).click();
}

async function noSideScroll(page: Page, label: string) {
  const { scrollWidth, clientWidth } = await page.evaluate(() => ({
    scrollWidth: document.scrollingElement!.scrollWidth,
    clientWidth: document.scrollingElement!.clientWidth,
  }));
  expect(scrollWidth, `${label} scrolls horizontally`).toBeLessThanOrEqual(clientWidth);
}

/** The Lectern settings Save, the first of the two on the tab. */
const saveButton = (page: Page) => page.getByRole("button", { name: "Save", exact: true }).first();

test.use({ viewport: { width: 390, height: 844 } });

test("backup skip: the option saves a boolean on a phone", async ({ page }) => {
  await stub(page);
  await openProperties(page);
  const field = page.getByLabel(LABEL);
  await expect(field).toBeVisible();
  await expect(field).toHaveValue("false");
  await noSideScroll(page, "properties tab");

  await field.selectOption("true");
  const patch = page.waitForRequest(
    (r) => r.method() === "PATCH" && new URL(r.url()).pathname === `/api/servers/${ID}`,
  );
  await saveButton(page).click();
  expect((await patch).postDataJSON()).toEqual({ backup_skip_unchanged: true });

  await expect(page.getByText("Server settings saved.")).toBeVisible();
  await expect(field).toHaveValue("true");
  await expect(page.getByText("unsaved changes")).toHaveCount(0);
  await noSideScroll(page, "properties tab after save");
});

test("backup skip: a 422 validation body stays readable on a phone", async ({ page }) => {
  await stub(page, { reject: true });
  await openProperties(page);
  const field = page.getByLabel(LABEL);
  await field.selectOption("true");
  await saveButton(page).click();

  await expect(page.getByText(/Input should be a valid boolean/)).toBeVisible();
  await expect(field).toHaveValue("true");
  await expect(page.getByText("unsaved changes")).toBeVisible();
  await expect(saveButton(page)).toBeEnabled();
  await noSideScroll(page, "properties tab with the validation error");
});
