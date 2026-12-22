# Functional specification

> What Lectern is expected to **do**: scope and behaviour from a product/user perspective. The design
> that serves it is in [Architecture](architecture.md).

## Vision

Lectern is a **self-hosted web application for creating and managing modded Minecraft
servers**, built with **simplicity** as the primary design value.

It should let a single admin, from a browser on their home/private network:

- Spin up a Minecraft server (vanilla or modded) in a few clicks, without touching a terminal.
- Add mods, plugins, and resource packs from the web, and keep them up to date automatically.
- Generate Vanilla Tweaks resource packs directly.
- Back up and restore worlds, and schedule routine tasks (restarts, backups).

### Why it exists

The two closest existing tools each solve only half the problem:

| Tool | Strength | Gap Lectern fills |
|------|----------|-------------------|
| **Crafty Controller 4** | Web-based server run/manage | No mod support; heavy auth/RBAC/2FA we don't need |
| **PrismLauncher** | Excellent mod/modpack/loader management | Desktop-only; no Vanilla Tweaks support |

Lectern = *Crafty's "server runs in the background, managed over the web" model* +
*Prism's mod management* − *the auth weight* + *Vanilla Tweaks*.

## Usage context and audience

- **Deployment:** Self-hosted on a trusted LAN (a home server, NAS, or spare PC).
- **User:** A single technical hobbyist admin (server owner). Not multi-tenant.
- **Security posture:** Trusted network — **no login or role-based access at launch**. A single
  optional password may be added later. No per-user permissions, no 2FA.
- **Scale:** One Lectern instance managing a handful of servers on one host.

### Deferred — not in the first version, but the design must keep the door open

These were **out of the initial scope** to keep the first version small and are still open. Lectern's
architecture lets them be added **without a rewrite** (see
[Extensibility](architecture.md#extensibility)):

- **Bedrock edition** servers (pluggable server editions/runtimes).
- **Paper** servers and their plugins (pluggable server types).
- An optional **single-password gate** for when the host is less trusted.

### True non-goals (not planned)

- Multi-user accounts, roles/permissions, audit logs, 2FA/WebAuthn.
- Public/hosted SaaS, billing, or hardening for exposure to the open internet.
- In-browser world editing or map rendering.
- **CurseForge** as a second content source.

### Why no CurseForge

The official CurseForge API is key-gated per application. Desktop
launchers can embed an approved key in their compiled binaries, but Lectern is open source with
a public image — an embedded key would be public, which the key terms forbid — so every
deployment would need to apply for its own key just to search mods. Modrinth needs no key and
covers the actively-maintained modding ecosystem; for CurseForge-only mods, download the jar in
a browser and drop it onto the server with the file manager (mods land in `mods/`).

A provider would need the API at `https://api.curseforge.com/v1` (search
`GET /mods/search?gameId=432&…`, files `GET /mods/{id}/files`), SHA1 fingerprints instead of SHA512, and
handling of its redistribution flags.

## Scope

Lectern is built in an extensible way, but the **first version deliberately targets a narrow,
end-to-end slice**:

### Initial focus (first version)

- **Fabric** mod loader (plus the **Vanilla** base server it builds on).
- **Modrinth** as the content source (mods + resource packs + `.mrpack` modpacks).
- **Vanilla Tweaks** resource packs.
- The full server lifecycle around them: create, run, console, config, Java auto-provisioning,
  backups, scheduling.

### Since the first version

**Quilt, Forge, NeoForge** and **Velocity proxies** have shipped, as have scheduled mod
auto-updates and the newer-version indicators.

**Design implication:** server types/editions and content sources are treated as **pluggable
providers** from day one (see [Extensibility](architecture.md#extensibility)). Fabric and Modrinth were
the first concrete implementations of those abstractions — not hard-coded assumptions.

Note on terminology: "mods" (Fabric, Quilt, NeoForge, Forge) and "plugins" (Paper, not
supported yet) are both sourced from Modrinth and behave the same way from the user's point of
view — install, enable/disable, update, remove — which is why one content pipeline serves them all.

## Functional requirements

### Server management

- **F-SM-1 — Create server.** A guided wizard collects, in order:
  1. **Server type / flavour** — Vanilla, Fabric, Quilt, NeoForge or Forge; a **Velocity** proxy is
     created from the same page. This is a first-class choice, not a fixed default.
  2. **Minecraft version** — the admin explicitly picks the game version from the list Lectern
     fetches live for that type (Mojang's release list for Vanilla, Fabric's own list for Fabric).
     All supported
     versions are offered, newest first; older releases remain selectable. (Snapshots may be
     included behind a toggle later.)
  3. **Loader/build version** (only when the type needs one) — e.g. the Fabric loader version.
     Lectern defaults to the recommended/latest but the admin can override.
  4. **Name, port, and allocated memory.**
  5. **Security** — an **Enable whitelist** option, **on by default** (secure by default): it seeds
     `white-list=true` into `server.properties`, so only whitelisted players can join. The wizard
     warns that the admin must then add players from the **Players** tab or nobody (including them)
     can connect.

  The **type + Minecraft version together drive everything downstream**: which loader builds are
  offered, which server jar is downloaded, and which Java runtime is auto-resolved (see
  [Java runtime management](#java-runtime-management)). On
  completion Lectern downloads the correct jar, prepares the directory, and the server appears in
  the list.
- **F-SM-1a — Version compatibility.** The wizard only offers combinations that exist: loader
  builds are filtered to the chosen Minecraft version, and content searches later are scoped to the
  server's type + version so incompatible items aren't shown.
- **F-SM-2 — List servers.** A dashboard shows all servers with name, type, MC version, and live
  status (installing / install failed / stopped / starting / running / stopping / crashed), plus quick
  start/stop controls.
- **F-SM-3 — Start / Stop / Restart / Kill.** The admin can control each server's process.
  Stop is graceful (sends the `stop` console command, waits a configurable timeout); Kill is a
  forced termination for hung processes.
- **F-SM-3a — Graceful shutdown with Lectern.** When Lectern stops (container stop, SIGTERM,
  Ctrl+C, a terminal hangup), every running server is stopped the way the Stop button does it
  (its own stop command and graceful-stop timeout, then terminate, then kill), all at the same
  time, so the world is saved. No server can be started once the shutdown has begun (auto-start,
  crash restart and the second half of a restart are refused). Lectern's log has one line per
  server saying how it ended. Servers that were running are not resumed on the next boot. The
  shipped compose file allows two minutes for this; a hard kill of Lectern is out of scope.
- **F-SM-4 — Live console.** The admin sees real-time console output streamed to the browser and
  can type commands that are sent to the running server. Recent history is shown on open.
- **F-SM-5 — Edit configuration.** The admin can view and edit `server.properties` through a
  form, and adjust Lectern-managed settings (memory, JVM args, port, auto-start on boot,
  auto-restart on crash, graceful-stop timeout). On 1.21.9+ Java servers the
  `management-server-*` keys belong to Lectern (F-SM-13) and show read-only. While a server runs
  with its management connection up, `motd`, `difficulty`, `max-players`, `view-distance`,
  `white-list`, `enforce-whitelist` and `gamemode` apply **immediately** through the protocol
  (the server rewrites `server.properties` itself); every other key, and a live key the server
  refuses or the call fails for, is written to the file and applies at the next start. Each
  edited or just-saved row says "applies now" or "applies at next start"; a live `gamemode`
  change sets the default for new players only, unless `force-gamemode` is on. Game rules are
  not edited here.
- **F-SM-6 — EULA.** On first start Lectern surfaces the Minecraft EULA and requires the admin to
  accept it; acceptance writes `eula=true`.
- **F-SM-7 — Delete server.** Removes the server and its files (with confirmation). The backup
  archives stay on disk, under `LECTERN_DATA/backups/{server_id}/`, but are no longer listed in the
  interface.
- **F-SM-8 — Live stats.** For a running server, show CPU and memory usage and current player
  count / max players.
- **F-PL-1 — Players.** A global **player registry** (the "friends" list) where the
  admin adds players by **username or UUID**, validated against Mojang (name↔UUID resolved and
  stored canonical). From a server's **Players** tab those registered players are added to / removed
  from the server's **whitelist**, **operators**, and **banned** lists — backed by the server's own
  `whitelist.json` / `ops.json` / `banned-players.json` (correct per-list shape). On a **running**
  server the change is applied **immediately**: through the management protocol while its
  connection is up (F-SM-13), else via the matching console command (`whitelist add/remove`,
  `op`/`deop`, `ban`/`pardon`) — either way the server rewrites its own files. If neither lands,
  or the server is stopped (or starting/stopping), the files are edited directly and apply at the
  next start. The lists are always read from the files, so they show for stopped servers too. A
  ban may carry a **reason** (up to 200 characters; Players tab and API) and an **expiry** (API
  only, must be in the future): the protocol honours both, the console `ban` only the reason, a
  direct file edit stores both. A new operator gets the server's `op-permission-level` (default
  4), as the console `op` grants. The add picker hides registry players already on a list, by
  UUID, or by name for an entry the server resolved itself (offline-mode or proxied backends
  record an offline UUID). The registry has a card view
  (skin-face avatar + username) and a
  list view; **avatars are rendered by Lectern itself** from the Mojang skin (no dependency on a
  flaky community service like Crafatar).
- **F-PL-2 — Online roster.** For a running server, an "Online now" list with a per-player
  **kick**. While the server's management connection is up (1.21.9+, F-SM-13) the list comes from
  the protocol: seeded from its player list on connect, then updated by its joined/left
  notifications. Otherwise (older versions, proxies, connection down) it is parsed from the
  console's own join/leave messages; console parsing always runs, and a player reported by both
  sources is one entry. **Artificial players** (Carpet's `/player` bots and similar) are
  first-class: they're detected by their `[local]` (non-network) console login, badged as bots,
  may lack a Mojang UUID/avatar, and are never required to be in the registry.
  Removing a bot sends Carpet's `player <name> kill` instead of `kick` — a bot has no real
  connection to sever, so `kick` wouldn't remove it. A real player is kicked through the protocol
  when it is connected and no reason is given, else with the console `kick` (which carries the
  reason).
  Both the classic join/leave lines and the Minecraft 26.3 `System chat:` broadcasts (which
  replaced them) are recognised; a login logged twice counts once.
- **F-EV-1 — Event timeline.** A persisted per-server event log in six categories — lifecycle
  (start/stop, crashes, auto-restart attempts and give-ups), backups, schedules (runs and failures),
  players (joins and leaves), changes made in Lectern (mods, properties, settings, file-manager
  writes, player lists, world import, version change, and so on) and console commands — so incidents
  that only flashed by in the live console (a 3am crash, a failed nightly backup) and edits made
  earlier are still reviewable later. Each server has a **Timeline** tab, filtered by category, with
  older pages on request; the Dashboard's "Recent events" panel shows ten incident kinds across
  servers. Each category is kept for a number of days (default 30) and at most 5,000 rows per server;
  players, changes, console and successful schedule runs can be switched off. Recording failures
  never break the action being recorded. See [Event timeline](timeline.md).
- **F-APP-1 — App settings.** A Settings page edits app-level tunables — the file-
  manager upload limit, the world-import upload limit, the backup upload limit, the restore disk
  reserve, the create-form default memory for servers and for proxies, and the timeline's days kept
  and record switches — that would otherwise be
  env vars / config file.
  Overrides persist server-side (the `Setting` table, layered over the env defaults) and take
  effect immediately. Deployment settings (data dir, host, port) stay env-only by design.
- **F-SM-12 — Live status.** Status changes (stop from the UI or the console, a scheduled stop, a
  crash, an auto-restart) are reflected within a second on the dashboard, the sidebar and an open
  server page, without navigating or reloading; features gated on a stopped server (Clone,
  backup Restore) unlock immediately. On 1.21.9+ with a connected management client (F-SM-13),
  `running` and `stopping` also come from the protocol's `server/started` and `server/stopping`
  notifications; the console's ready line stays the fallback, and a start is reported once
  whichever source sees it first.
- **F-SM-13 — Server Management Protocol.** On Java servers (not proxies) at Minecraft 1.21.9 or
  later, Lectern turns on Mojang's built-in management protocol at every start — bound to
  localhost, on a port Lectern picks, with a secret it generates once and keeps — and holds one
  connection to it while the server runs. It is the primary source for the online roster
  (F-PL-2), the running/stopping transitions (F-SM-12) and kicks, and the channel for
  whitelist/ops/ban changes (F-PL-1), the world flush before a running-server backup (F-B-1) and
  live `server.properties` settings (F-SM-5); the console (and, for lists and settings, direct
  file edits) stays the fallback for older versions, proxies and whenever the connection is
  down, so nothing depends on it. The server page shows a "management protocol" chip while
  connected (schema version on hover) and a "connecting…" chip while it is not.
- **F-SM-11 — File manager.** Browse and edit a server's files from the UI — the escape
  hatch for config Lectern doesn't model (`config/`, `ops.json`, reading `logs/`). A table
  (Name · Type · Modified · Size · Permissions) with multi-select; navigate the tree, edit text
  files in a **modal editor**, upload (button or **drag-and-drop**, multiple at once) / download,
  **unzip an archive in place**, and create/rename/delete (incl. bulk delete of a selection).
  **Every path is confined to the server directory** (absolute paths, `..`, and symlinks pointing
  out are refused; unzip is zip-slip guarded + size-capped); Lectern's own `.lectern/` is hidden
  and read-only; binary or oversized files offer a download instead of a garbled editor. Edits
  apply at the next start (like Properties).
- **F-SM-10 — Import a world at creation.** When creating a server the admin
  can optionally start it on an **existing world** instead of a freshly-generated one — by
  uploading a world `.zip` or giving a download URL. Lectern locates the world folder inside the
  archive (`level.dat` at the root or one wrapper folder deep), extracts it into the new server's
  world directory (every path zip-slip guarded, swapped in atomically), so the server boots on the
  imported map. A **skip-files** field (glob patterns, default `*DistantHorizons*`) drops mod
  caches that bloat a world — Distant Horizons alone embeds gigabytes of LOD cache; clearing the
  field imports everything. Uploads show a **progress bar** (worlds run to several GB). Best when
  the world matches the server's Minecraft version. Creation-only for now (replacing a live
  server's world later is a backup-restore, not this flow).
- **F-SM-9 — Change Minecraft version.** The admin can move an existing
  (stopped) server to another Minecraft version: Lectern re-provisions the server jar / loader
  build and the matching Java runtime, re-resolves installed content against the new version
  (updating what has a compatible build, disabling and reporting what doesn't), and surfaces a
  migration report. The world itself is upgraded **by Minecraft, in place and one-way**, at the
  next start — so the flow prominently offers a pre-change backup. **Downgrades are not
  supported by Minecraft**: selecting an older version requires an explicit "I understand my
  world may be unusable" override; the supported path back is restoring the pre-upgrade backup.
  **Loader-only update:** keeping the current Minecraft version and picking a different loader
  build (Fabric/Quilt/Forge/NeoForge) re-provisions just the loader — the fix when a mod starts
  requiring a newer loader than the one installed. Installed mods are left untouched, the card
  flags when a newer loader build exists, and the picker defaults to the installed build so
  nothing is changed by accident.

### Mods and plugins (content)

- **F-C-1 — Browse & search.** Search Modrinth for content compatible with the selected server
  (results filtered by the server's loader and Minecraft version automatically).
- **F-C-2 — Install.** Install a chosen item; its file is downloaded, verified by checksum, and
  placed in the correct location (`mods/` for mods, `resourcepacks/` for resource packs,
  the world's `datapacks/` for datapacks).
- **F-C-3 — List installed.** Show all installed content for a server with name, version, and
  whether an update is available.
- **F-C-4 — Enable / disable.** Toggle an item on/off without deleting it (e.g. disabled files
  are suffixed so the server ignores them).
- **F-C-5 — Update.** Detect when a newer compatible version exists and let the admin update to
  it, one item at a time, all at once with **Update all**, or regularly through an
  **Update mods** schedule.
- **F-C-6 — Remove.** Uninstall an item and clean up its file and metadata.
- **F-C-7 — Dependencies.** Required dependencies are installed along with the content; optional
  ones only when the admin ticks **Also install optional dependencies**.
- **F-C-8 — Project details.** Clicking a Modrinth item (installed, or a search result) opens its
  details in a **side panel next to the list** (above it on phones), not a popup, so the list
  stays usable: icon, summary, stats, categories, the **full description** (rendered markdown),
  and links to its **Modrinth page, source repository, issues, wiki and Discord**, each opening
  in a new tab.
- **F-C-9 — Version picker, rollback and pinning.** The details view lists every build compatible
  with the server's loader and Minecraft version. An installed item can be **switched to any of
  them, newer or older** (rollback); a not-yet-installed project can be installed at a chosen
  build. Choosing a build **pins** the item: update checks and the update-mods schedule skip it
  until it is unpinned (or a plain Update moves it to the newest and unpins). Pinned items are
  badged in the list.
- **F-C-10 — Search keeps its text.** In the content browser the search query survives switching
  content type or provider; no retyping on every filter change.

### Modpacks

- **F-MP-1 — Import `.mrpack`.** The admin can import a Modrinth modpack file onto an existing
  **Fabric or Quilt** server of the pack's Minecraft version; any other server is refused with the
  reason. Lectern reads the pack's manifest, switches to its loader build, downloads and verifies every
  listed mod (client-only ones are skipped), and applies bundled config overrides — producing a
  ready-to-run server.

### Resource packs

- **F-RP-1 — Upload / install packs.** The admin can add resource packs (from Modrinth or by
  upload); Lectern reads each pack's metadata (`pack.mcmeta`) for name/format.
- **F-RP-2 — Vanilla Tweaks.** The admin can browse Vanilla Tweaks resource-pack categories for
  the server's Minecraft version, select the tweaks they want, and have Lectern generate the
  combined pack and install it. (This is the capability Prism lacks.) The same picker serves
  datapacks and crafting tweaks. Because generating **replaces** the server's set of that type,
  the picker **starts from the installed selection** and only offers Generate once the selection
  differs — adding one tweak never silently drops the others.
- **F-RP-3 — Serve to clients (optional).** Lectern can set the server's `resource-pack` /
  `resource-pack-sha1` properties so players are prompted to download the pack.

### Java runtime management

- **F-J-1 — Auto-provision Java.** Lectern automatically determines the Java version each
  Minecraft version requires and downloads the matching Temurin (Adoptium) JRE if not already
  present. Runtimes are shared across servers that need the same version. The admin never has to
  install Java manually.

### Backups

- **F-B-1 — Create backup.** On demand, Lectern creates a compressed archive of a server's data,
  stored outside the server directory. A running server is either stopped and restarted around
  the archive (the per-server *Stop server for backup* setting) or kept up: saving is paused
  (`save-off`), the world is flushed to disk (the management protocol's `server/save` when its
  connection is up, else the console `save-all flush`), the archive is written, and `save-on`
  always follows, even when the archive fails. An operator's own `save-off` (seen through the
  protocol) is left alone, and two backups of one server take turns. The `backup_created` event
  says how the world was flushed ("flushed via management protocol", "flushed via console" or
  "not flushed").
- **F-B-2 — List backups.** Show existing backups per server with timestamp and size.
- **F-B-3 — Restore.** Restore a chosen backup. The server must be stopped first; the archive is
  validated (including that it fits on the disk once unpacked while leaving a free-space margin,
  the *Restore disk reserve* app setting, default 1024 MB), and the data is replaced.
- **F-B-4 — Retention.** Old backups are pruned automatically: each server keeps its newest N
  (default 10).
- **F-B-5 — Upload backup.** Upload a whole-server zip on the Backups tab and it joins the list
  as an `uploaded` backup, restorable like any other. The use case is offline editing: download
  a backup, change it (e.g. prune region files so chunks regenerate with new biomes/features),
  and upload it back. The archive must be a whole server, not just a world folder: an archive
  without `server.properties`, `eula.txt`, `velocity.toml` or `.lectern/` at its root (or inside
  a single wrapping folder) is refused, since restoring it would replace the whole server. Zipping
  the unpacked backup folder, as desktop tools do, is fine: the wrapping folder is stripped on
  upload so the stored backup looks like any other. It is also validated with the same rules as
  restore (real zip, CRC check, no absolute or `..` entries) plus at least one file; whether it
  fits on the disk once unpacked is checked when it is restored, not when it is uploaded. It
  counts toward retention and is capped by the *Backup upload limit* app setting (default
  16384 MB).
- **F-B-6 — Skip unchanged scheduled backups.** A per-server option, off by default (Properties
  tab, *Skip scheduled backups when nothing changed*), lets a recurring backup schedule of a game
  server write no archive when nothing counted as a change since the server's newest backup began.
  The skip is recorded as a `schedule_ran` event, `Backup skipped: nothing changed since <filename>`,
  and prunes nothing and stops nothing. Changes that count are those Lectern recorded in the
  [timeline](timeline.md) after that backup began, any console command or command schedule, a
  player joining or leaving, and someone online now or when that backup began. Back up when in
  doubt: a missing, unreadable or unknown signal, a record switch that is or was off, or a restart of
  Lectern means the run archives. A backup is also made once the newest is older than the
  *Back up at least every* app setting (7 days by default), for changes Lectern cannot see. A manual
  backup, the backup before a version change, a one-time schedule and any backup of a proxy are never
  skipped. See [Backups](backups.md#skipping-unchanged-scheduled-backups).

### Scheduling

- **F-SC-1 — Scheduled actions.** The admin can schedule actions per server — **start**, **stop**,
  **restart**, **backup**, **update mods**, or **run a console command** — using a cron-style schedule,
  and enable or disable each schedule. A schedule can also be **one-time**: it deletes itself after it
  has run. A recurring backup schedule can skip a run when nothing changed (F-B-6).

### Request origin check

- **F-RG-1 — Host rule.** Lectern answers an HTTP request or WebSocket handshake only when its
  `Host` header is an IP address, `localhost`, a single-word name, a name ending in `.local`,
  `.lan`, `.home.arpa` or `.internal`, or a name listed in `LECTERN_ALLOWED_HOSTS`
  (comma-separated, exact names or IP addresses). A missing, repeated or malformed `Host` is
  refused. This stops DNS rebinding.
- **F-RG-2 — Origin rule.** When a request carries `Origin`, its host must equal the request's
  `Host` name, be a loopback, private (10/8, 172.16/12, 192.168/16, fc00::/7) or link-local IP
  address, be LAN-safe as in F-RG-1, or be listed. A public IP address is refused unless listed;
  `Origin: null`, a non-http(s) scheme and a repeated or malformed `Origin` are refused. A request
  with no `Origin` (a script, `curl`) passes the Origin rule. Ports are ignored. This stops
  cross-site WebSockets and cross-site form or `fetch` requests.
- **F-RG-3 — Refusal.** A refused HTTP request gets `403` and a `detail` message naming
  `LECTERN_ALLOWED_HOSTS`; a refused WebSocket handshake is closed with code `1008` before it is
  accepted. Nothing is created, changed or sent to a console.
- **F-RG-4 — Reverse proxy.** Behind a reverse proxy the public name must be listed even when
  the proxy rewrites `Host`, because the browser's `Origin` still carries it.
- **F-RG-5 — Off switch.** `LECTERN_ALLOWED_HOSTS=*` switches both checks off and logs a warning
  at startup. A list entry that is not a host name or IP address is ignored, with a startup
  warning.
- **Limit.** A cross-site simple `GET` (an image, a script, a followed link) carries no `Origin`
  and faces only the Host rule, so `GET` routes must have no side effects.

## Acceptance criteria (first-version definition of done)

- Can create, start, stop, restart, and delete **Vanilla** and **Fabric** servers from the
  browser, with Java provisioned automatically.
- Live console streaming and command input work for a running server.
- Can search, install, enable/disable, update, and remove **Modrinth** mods and resource packs.
- Can import a `.mrpack` and get a runnable server.
- Can generate and install a **Vanilla Tweaks** resource pack.
- Can create, list, and restore backups, and schedule restarts/backups.
- A request or WebSocket handshake with a foreign `Host` or `Origin` is refused ([request origin
  check](#request-origin-check)).
- Runs on a LAN host via a single documented command (`docker compose up -d`).
- Provider abstractions (server type, content source) are in place so new ones can be added
  without reworking the core, as Quilt, NeoForge, Forge and Velocity since were.
