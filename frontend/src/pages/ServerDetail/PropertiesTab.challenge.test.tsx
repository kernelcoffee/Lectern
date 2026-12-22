// @vitest-environment jsdom
// Challenger tests for the "Skip scheduled backups when nothing changed"
// option: turning it off must send a real JSON `false`, a proxy's save never
// carries the key, and a 422 stays inline in the Lectern settings Save row
// (not in a toast, not next to the server.properties Save).
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ServerDetail } from "../../api/servers";
import { ToastProvider } from "../../components/Toasts";
import PropertiesTab from "./PropertiesTab";

const LABEL = /^Skip scheduled backups when nothing changed/;

function server(over: Partial<ServerDetail> = {}): ServerDetail {
  return {
    id: "srv",
    name: "srv",
    type: "fabric",
    mc_version: "1.21.11",
    loader_version: null,
    port: 25565,
    memory_mb: 2048,
    status: "stopped",
    created_at: "2026-01-01T00:00:00",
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
    msmp: null,
    ...over,
  };
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

let patchReply: (body: Record<string, unknown>) => Response;
let patchBodies: Record<string, unknown>[] = [];

beforeEach(() => {
  patchBodies = [];
  patchReply = (body) => json(server(body as Partial<ServerDetail>));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url === "/api/servers/srv" && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        patchBodies.push(body);
        return patchReply(body);
      }
      if (url === "/api/servers/srv/properties" && (!init || !init.method)) {
        return json({ properties: {}, definitions: {}, applied_live: [] });
      }
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${url}`);
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const ui = (s: ServerDetail, onServerUpdate: (s: ServerDetail) => void = () => {}) => (
  <ToastProvider>
    <PropertiesTab serverId="srv" server={s} onServerUpdate={onServerUpdate} />
  </ToastProvider>
);

/** The Lectern settings section (the one holding the skip option). */
function settingsSection(): HTMLElement {
  const h = screen.getByRole("heading", { name: "Lectern settings" });
  const section = h.closest("section");
  if (!section) throw new Error("no Lectern settings section");
  return section;
}

async function clickSettingsSave() {
  const save = Array.from(settingsSection().querySelectorAll("button")).find(
    (b) => b.textContent === "Save",
  );
  if (!save) throw new Error("no Lectern settings Save");
  await act(async () => {
    fireEvent.click(save);
  });
  return save;
}

describe("skip unchanged backups option (challenger)", () => {
  it("turning the option off sends a real JSON false, not an omitted key", async () => {
    const onServerUpdate = vi.fn();
    render(ui(server({ backup_skip_unchanged: true }), onServerUpdate));
    const select = screen.getByRole<HTMLSelectElement>("combobox", { name: LABEL });
    expect(select.value).toBe("true");
    fireEvent.change(select, { target: { value: "false" } });
    await clickSettingsSave();

    await waitFor(() => expect(onServerUpdate).toHaveBeenCalledTimes(1));
    expect(patchBodies).toEqual([{ backup_skip_unchanged: false }]);
    expect(patchBodies[0].backup_skip_unchanged).toBe(false);
  });

  it("a proxy's settings save never carries the skip key", async () => {
    const onServerUpdate = vi.fn();
    render(ui(server({ type: "velocity", backup_skip_unchanged: true }), onServerUpdate));
    expect(screen.queryByRole("combobox", { name: LABEL })).toBeNull();
    fireEvent.change(screen.getByRole("combobox", { name: /^Stop server for backup/ }), {
      target: { value: "true" },
    });
    await clickSettingsSave();

    await waitFor(() => expect(onServerUpdate).toHaveBeenCalledTimes(1));
    expect(patchBodies).toEqual([{ backup_stop_server: true }]);
  });

  it("a 422 shows inline in the Lectern settings Save row, not as a toast", async () => {
    patchReply = () =>
      json(
        {
          detail: [
            {
              type: "bool_type",
              loc: ["body", "backup_skip_unchanged"],
              msg: "Input should be a valid boolean",
              input: "true",
            },
          ],
        },
        422,
      );
    render(ui(server()));
    fireEvent.change(screen.getByRole("combobox", { name: LABEL }), {
      target: { value: "true" },
    });
    const save = await clickSettingsSave();

    const msg = await screen.findByText(/Input should be a valid boolean/);
    // Same row as the Lectern settings Save button: "inline next to Save".
    expect(save.parentElement?.contains(msg)).toBe(true);
    // Not routed to the shared toast region.
    expect(screen.queryByRole("alert")).toBeNull();
    expect(msg.closest("[role=status]")).toBeNull();
  });
});
