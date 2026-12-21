# Architecture

Lectern is one FastAPI process. It serves the web UI and the API, and drives each Minecraft server as
a child process of its own.

```mermaid
flowchart TD
    spa["React SPA (frontend/)"] -->|"HTTP JSON, WebSocket"| guard["RequestGuard"]
    guard --> api["FastAPI routers (api/)"]
    api --> sm["ServerManager + hubs (servers/, ws.py)"]
    api --> cm["content/"]
    api --> bk["backups.py"]
    sched["scheduler.py"] --> sm
    sched --> cm
    sched --> bk
    sm -->|"asyncio subprocess"| mc["Minecraft servers"]
    sm --> prov["providers/ (httpx)"]
    cm --> prov
    prov --> ext["External services"]
    api --> db[("SQLite (models.py)")]
```

Requests and schedules reach the same services, and only `providers/` talks to the outside.

## Technology stack

| Layer | Choice | Notes |
|-------|--------|-------|
| Backend | **Python 3.11+ / FastAPI** | Async, native WebSocket support |
| ASGI server | **uvicorn** | |
| HTTP client | **httpx** (async) | All external service calls |
| ORM / DB | **SQLModel** on **SQLite** | Pydantic + SQLAlchemy; single-file DB |
| Scheduling | **APScheduler** (`AsyncIOScheduler`) | Cron actions |
| Process mgmt | **asyncio** subprocess + **psutil** | One async task per server, no thread-per-server |
| Management protocol | **websockets** (client) | JSON-RPC to 1.21.9+ servers ([management protocol](management-protocol.md)) |
| Frontend | **React + TypeScript (Vite)** | SPA, JSON API + WebSocket |
| Styling | **Tailwind** (minimal) | Simplicity over polish |
| Packaging | **Docker / docker-compose** | One-command LAN deploy |

**Design principle — async-first.** Unlike Crafty's thread-per-server model, each Minecraft
process is driven by an `asyncio` subprocess with a background task pumping stdout directly to
WebSocket subscribers. This is the natural fit for FastAPI and keeps concurrency simple.

## Backend modules (`backend/lectern/`)

```
main.py            App factory; lifespan: init DB, start scheduler,
                   reconcile statuses, auto-start flagged servers,
                   start the stats sampler.
config.py          Settings: LECTERN_DATA dir, host/port, LECTERN_ALLOWED_HOSTS, and the
                   env defaults of the runtime tunables (app_settings.py layers DB
                   overrides on top).
request_guard.py   RequestGuard: pure ASGI middleware, Host and Origin check.
db.py              SQLModel engine + session dependency.
models.py          ORM tables and request/response schemas.
ws.py              ConsoleHub / ProgressHub / StatusHub: in-process fan-out hubs
                   (per-server console + install progress, app-wide status).
servers/
  process.py       ServerProcess: asyncio subprocess, stdout pump, stdin.
  msmp.py          Server Management Protocol: version gate, server.properties
                   enablement, MsmpClient (JSON-RPC over WebSocket), method names.
  properties.py    server.properties parse/render, DEFINITIONS, LIVE_SETTINGS,
                   edit_lock (one read-modify-write per server at a time).
  playerlists.py   whitelist.json / ops.json / banned-players.json read + edit.
  roster.py        Online roster: MSMP snapshot + notifications, console fallback.
  manager.py       Registry {server_id: ServerProcess}; lifecycle ops.
  status.py        set_status: the one Server.status writer (persist + publish).
  install.py       Create-server pipeline (jar + Java + files + command).
  types.py         Registry of server types: versions, loader builds, jar.
  version_change.py, world_import.py, velocity.py, files.py, logs.py
  stats.py         Live CPU/memory and Server List Ping.
  stats_sampler.py Background samples for the history graphs.
content/
  manager.py       Install/remove/toggle/update; manifest.
  mrpack.py        .mrpack import.
  resourcepacks.py Vanilla Tweaks generation + pack.mcmeta parsing.
backups.py         Zip, list, restore, upload and prune.
scheduler.py       APScheduler wiring from Schedule rows.
events.py          Event timeline: record, burst merge, hourly retention sweep
                   (see explanation/timeline.md).
providers/         httpx clients: mojang, fabric, quilt, neoforge, forge, papermc,
                   modrinth, vanillatweaks, adoptium, avatars.
api/               Routers: servers, content, catalog, backups, schedules,
                   files, settings, players, proxy, events.
  upload.py        Streaming multipart helper (not a router) shared by the
                   backups and file-manager uploads.
```

## Frontend (`frontend/`)

- Typed API client (`fetch` wrapper) + shared model types.
- `useConsoleSocket(serverId)` hook for the live console WebSocket.
- `useStatusSocket()` hook for the app-wide status feed (`/ws/status`): App owns the one socket
  (reconnecting with backoff, 1 s doubling to 10 s) and overlays its status map on the server
  list; the sidebar, dashboard and an open server page follow it. The map is emptied when the
  socket closes, so REST data is shown as-is until a reconnect's snapshot refills it; each
  (re)connect also refetches the list.
- The server page refetches its row while a running server has a management client
  (`lib/msmp.ts` `msmpPollInterval`: 5 s while connecting, 15 s once connected), so the
  management-protocol chip and the Players tab's source line follow a late connect or a drop.
- Pages: **Dashboard**, **New server**, **Players**, **Settings** and **Server detail** with tabs:
  Console, Metrics, Timeline, Players, Mods, Resource packs, Datapacks, Backups, Schedule, Files,
  Version and Properties. A proxy has a Proxy tab in place of the game-server ones, and also gets
  Timeline, without the Players chip.

## Extensibility

Server types and content sources are added by implementing an interface, **not** by editing core
logic. Two seams matter:

- **Server types** (`servers/types.py`, `REGISTRY` keyed by `type`). Each entry knows how to list its
  Minecraft versions (`list_minecraft_versions`), list its loader builds (`list_loader_versions`) and
  say what to download or run to get a startable server (`resolve_jar`). Registered today: `vanilla`,
  `fabric`, `quilt`, `neoforge`, `forge` and `velocity`, a proxy that keys off `is_proxy`. Bedrock would
  need its own launch strategy, but could reuse the lifecycle, backup and schedule machinery.
- **Content sources** (`providers/`, `SOURCES` in `content/manager.py` keyed by `source`). Interface:
  `search`, `list_versions`, `get_project`, `get_projects`, `check_update`. `modrinth` is the only
  implementation, [by choice](functional-spec.md#why-no-curseforge). Differences such as the hash
  algorithm stay inside the provider.

The database carries these axes (`Server.type`, `ContentItem.source`), so a new provider needs no
schema change, only a class and its UI options.

## The manifest as a reconciliation input

Each server's `.lectern/manifest.json` ([fields](../reference/on-disk-layout.md#content-manifest)) is the
source of truth for installed content and the basis for update checks. It mirrors the intent of
Prism's packwiz `.pw.toml` files, which is why content stays *updatable* rather than being opaque
jars. Key rows are mirrored into SQLite, but the manifest lets a server be re-hydrated or inspected
independently.

**The manifest is a reconciliation input, not a log** (pattern borrowed from mc-image-helper —
see [mc-image-helper](mc-image-helper.md)). Content operations
compute the *desired* file set, diff it against the manifest, delete files present in
old-but-not-new, then write the new manifest. Install/remove/update and `.mrpack` (re-)import are
therefore convergent: re-running an import upgrades in place and removes files the new pack
version no longer ships.

## Deployment

- **Target:** a single Linux host on a trusted LAN.
- **One container** holds the backend and the built web UI, which FastAPI serves as static files.
  `LECTERN_DATA` is a volume. One command: `docker compose up -d`.
- No TLS or login is assumed (LAN trust); a single optional password may be added later.

## Risks and open questions

- **Quilt, NeoForge and Forge** have no direct server-jar endpoint, so Lectern runs their installer
  jars. The variance stays in `servers/types.py` and the providers.
- **Vanilla Tweaks** has no official API; the contract can change without notice. Keep it isolated and
  degrade gracefully.
- **Long downloads** (server jars, JREs) run as tracked background tasks with progress surfaced over
  WebSocket, so creating a server isn't a blocking spinner.
- **Modrinth rate limits / User-Agent policy** — respect their requirements; cache catalogs.
- **Java major mapping** must be revisited as new Minecraft versions raise Java requirements.
- **MSMP schema** is versioned and still moving (1.1.0 at 25w41a to 3.1.0 at 26.3). Lectern uses
  only `rpc.discover`, `minecraft:players`, `players/kick`, `server/status`, `server/save`, the
  `allowlist`/`operators`/`bans` add and remove methods, the seven `serversettings/*/set` of
  `LIVE_SETTINGS` (and their getters, plus `autosave` and `operator_user_permission_level`) and
  the player and server notifications, and falls back to the console (or the files) when a call
  fails.

## Testing strategy

- **Unit (pytest):** provider clients against recorded fixtures; MC→Java mapping; manifest and
  update-diff logic; backup path-traversal guard; `.mrpack` parsing; the MSMP client against a
  fake `websockets` server (Bearer check, late-opening port, notifications, list changes,
  `server/save`, live settings and their fallbacks).
- **Integration (marked):** real process start/stop, console streaming, end-to-end create → run.
- **Manual verification:** create a real server of each type, install a known mod
  (e.g. Fabric API), generate a Vanilla Tweaks pack, back up and restore — observing live
  behaviour in the browser (this is a server manager; behaviour must be seen, not just asserted).
