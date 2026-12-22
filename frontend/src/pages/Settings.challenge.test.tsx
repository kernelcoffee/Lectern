// @vitest-environment jsdom
// Challenger tests: the Settings page renders the new tunable
// `backup_skip_max_age_days` from the /api/settings metadata alone (contract
// item 5): in the existing Backups group, with its bounds and unit, without the
// timeline-retention deletion warning, and saved as an integer.
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AppSetting } from "../api/settings";
import { ToastProvider } from "../components/Toasts";
import Settings from "./Settings";

const SETTINGS: AppSetting[] = [
  {
    key: "restore_disk_reserve_mb",
    label: "Restore disk reserve",
    unit: "MB",
    value: 512,
    min: 0,
    max: 100000,
    category: "Backups",
    type: "int",
    help: "Free space kept when restoring.",
  },
  {
    key: "backup_skip_max_age_days",
    label: "Back up at least every",
    unit: "days",
    value: 7,
    min: 1,
    max: 365,
    category: "Backups",
    type: "int",
    help: 'A server set to "Skip scheduled backups when nothing changed" (Properties tab) still gets a scheduled backup once its newest backup is this old.',
  },
  {
    key: "timeline_changes_days",
    label: "Keep change events",
    unit: "days",
    value: 30,
    min: 1,
    max: 3650,
    category: "Timeline",
    type: "int",
    help: "",
  },
];

const json = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });

let patches: unknown[] = [];

beforeEach(() => {
  patches = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url === "/api/settings" && (!init || !init.method)) return json(SETTINGS);
      if (url === "/api/settings" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as Record<string, number>;
        patches.push(body);
        return json(SETTINGS.map((s) => (s.key in body ? { ...s, value: body[s.key] } : s)));
      }
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${url}`);
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Settings page: backup_skip_max_age_days (challenger)", () => {
  it("renders in the Backups group with its unit and bounds", async () => {
    render(
      <ToastProvider>
        <Settings />
      </ToastProvider>,
    );
    const input = await screen.findByLabelText<HTMLInputElement>("Back up at least every");
    expect(input.type).toBe("number");
    expect(input.min).toBe("1");
    expect(input.max).toBe("365");
    expect(input.value).toBe("7");
    const group = input.closest("fieldset");
    expect(group?.querySelector("legend")?.textContent).toBe("Backups");
    // One Backups group: the new tunable joins restore_disk_reserve_mb.
    expect(screen.getAllByText("Backups", { selector: "legend" })).toHaveLength(1);
    expect(group?.textContent).toContain("Restore disk reserve");
    expect(group?.textContent).toContain("days");
  });

  it("lowering it shows no event-deletion warning and saves an integer", async () => {
    render(
      <ToastProvider>
        <Settings />
      </ToastProvider>,
    );
    const input = await screen.findByLabelText<HTMLInputElement>("Back up at least every");
    fireEvent.change(input, { target: { value: "3" } });
    expect(screen.queryByText(/will be deleted within the hour/)).toBeNull();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    });
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ backup_skip_max_age_days: 3 });
    expect(Number.isInteger((patches[0] as Record<string, number>).backup_skip_max_age_days)).toBe(
      true,
    );
  });
});
