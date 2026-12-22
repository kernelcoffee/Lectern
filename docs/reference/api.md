# API

The JSON endpoints the web UI uses, all under `/api` unless noted. A running Lectern also serves the
complete, generated description at `/docs` (OpenAPI).

**This page is partial.** It does not cover yet: the global player registry (`/players`),
proxy linking, server cloning, name and port suggestion, install progress, server settings
(`PATCH /servers/{id}`), world import, stats history, server size, content categories, content
upload, offering a resource pack in game, and the file manager beyond its upload.

## Catalog (feeds the New server page)
- `GET /catalog/server-types` — selectable types, each `{key, needs_loader}`: `vanilla`,
  `fabric`, `quilt`, `neoforge`, `forge`, `velocity`.
- `GET /catalog/minecraft-versions?type={type}` — the Minecraft versions available **for that
  type** (Vanilla → Mojang release list; Fabric → Fabric `/versions/game`; Velocity → its own
  release list), newest first.
- `GET /catalog/loaders/{type}/{mc_version}` — loader builds for a given Minecraft version, newest
  first; empty for a type without a loader.

## Servers
- `GET /servers` · `POST /servers` (create) · `GET /servers/{id}` · `DELETE /servers/{id}`
- `ServerDetailRead` (`GET /servers/{id}` and every endpoint returning a server's detail) carries
  `msmp: {connected, schema_version} | null` — null without a client (stopped, proxy, < 1.21.9)
- `PATCH /servers/{id}` accepts an optional `backup_skip_unchanged` (JSON boolean, published in the
  OpenAPI schema as an optional boolean with no default; false for
  every server, proxies included but without effect there; a clone copies it). Any other value,
  `null` included, answers 422 and stores nothing. A change records `settings_changed`
  (`Settings changed: skip unchanged backups`, `touches_files` false). `ServerDetailRead` returns it.
  What it does: [Backups](../explanation/backups.md#skipping-unchanged-scheduled-backups)
- `POST /servers/{id}/action/{start|stop|restart|kill}`
- `GET /servers/{id}/stats`
- `GET/PATCH /servers/{id}/properties` (server.properties) → `{properties, definitions, applied_live}`
  - `definitions[key].managed` marks the management-server keys on managed servers; PATCH answers 422
    for them.
  - `definitions[key].live` marks the keys a running server can apply at once
    ([live settings](../explanation/management-protocol.md#live-settings)).
  - `applied_live` lists, in request order, the PATCH keys it did apply that way (always `[]` on GET);
    the rest were written for the next start.
  - PATCH answers 422 listing every invalid key, with nothing applied, and 504 when a live set went
    unconfirmed (the other keys are saved by then).
  - Any endpoint that writes `server.properties` answers 400 when it is a symlink leading out of the
    server dir.
- `POST /servers/{id}/eula` (accept)
- `GET /servers/{id}/version/preview?mc_version=…` — dry-run content compatibility report
- `POST /servers/{id}/version` — `{mc_version, loader_version?, allow_downgrade?, backup_first?}`;
  re-provisions jar + Java and migrates content. Passing the **current** `mc_version` is a
  loader-only update: the loader build is re-provisioned and content is left untouched.

## Players
- `GET /servers/{id}/players/online` → `[{name, uuid, bot, joined_at}]` (`uuid` undashed or
  null; with MSMP a bot may carry its offline UUID); empty when not running
- `POST /servers/{id}/players/online/{name}/kick` — optional `{reason}` → the updated roster;
  404 not online, 409 not running; routing (Carpet / MSMP / console) in
  [Kick](../explanation/management-protocol.md#kick)
- `GET /servers/{id}/playerlists` → `{whitelist, ops, banned}`, each `[{uuid, name}]` (uuid
  undashed), read from the JSON files only
- `POST /servers/{id}/playerlists/{whitelist|ops|banned}` — `{uuid, reason?, expires?}` → the
  lists; `reason` (newlines become spaces, blank = none, max 200 characters) and `expires`
  (ISO-8601, naive = UTC, must be in the future) apply to `banned` only and are ignored
  elsewhere. 404 unknown server, list or unregistered player, 409 not installed, 422 bad
  `reason`/`expires`; no command or protocol call on any 4xx
- `DELETE /servers/{id}/playerlists/{kind}/{uuid}` → the lists; a uuid absent from the file is a
  no-op 200. Routing (MSMP / console / file) for both in
  [Player lists](../explanation/management-protocol.md#player-lists)

## Content (mods / plugins / resource packs)
- `GET /content/search?query=…&project_type=…&loader={server type}&mc_version=…&categories=…&index=…&limit=…&offset=…`
  — Modrinth search. `categories` is comma-separated, `limit` is at most 50; the web UI passes the
  server's type and version
- `GET /content/projects/{id}` — project details for the details view (title, summary, markdown
  `body`, source/issues/wiki/discord links, stats, `page_url`)
- `GET /content/projects/{id}/versions?loader=…&mc_version=…` — compatible builds, newest first
- `GET /servers/{id}/content` — installed list (+ update flags)
- `POST /servers/{id}/content` — install `{project_id, version_id}` (+ deps); an explicit
  `version_id` pins the requested project
- `PATCH /servers/{id}/content/{item_id}` — `{enabled?, channel?, pinned?}`
- `POST /servers/{id}/content/{item_id}/update` — newest allowed by channel (unpins), or
  `{version_id}` to switch to that exact build, newer or older, which pins the item
- `DELETE /servers/{id}/content/{item_id}`
- `GET /servers/{id}/content/updates` — skips pinned items
- `POST /servers/{id}/modpack` — import `.mrpack`

## Resource packs / Vanilla Tweaks
- `GET /servers/{id}/vanillatweaks/categories`
- `GET /servers/{id}/vanillatweaks/categories/{pack_type}` — catalog for one type plus
  `selected`, the selection behind the installed set of that type (the picker seeds from it)
- `POST /servers/{id}/vanillatweaks` — `{ packs: {category: [ids]}, pack_type }` → generate +
  install, replacing the server's previous set of that type

## Backups
- `GET /servers/{id}/backups` · `POST /servers/{id}/backups` (create); `BackupRead` is `id`,
  `server_id`, `filename`, `size_bytes`, `created_at`, `trigger`, and never the skip-decision columns.
  A manual backup is never skipped
- `POST /servers/{id}/backups/upload` — multipart `file`: adopt a whole-server zip as a backup
  (`trigger: "uploaded"`) → 201 `BackupRead`; 400 for an invalid archive or an uninstalled
  server, 404 unknown server, 413 over the `max_backup_upload_mb` tunable
- `GET /servers/{id}/backups/{backup_id}/download`
- `POST /servers/{id}/backups/{backup_id}/restore` → 204; 409 for an invalid archive or one that
  would not fit in free space minus the `restore_disk_reserve_mb` tunable
- `DELETE /servers/{id}/backups/{backup_id}`

## Files
- `POST /servers/{id}/files/upload` — multipart `file` + text field `path` (target directory,
  default the server root; may come before or after `file`) → 201 `{name, size}`; 400 for a bad
  `path`, a missing `file` part or a malformed body, 409 for an uninstalled server, 413 over the
  `max_file_upload_mb` tunable

## Events
How the [event timeline](../explanation/timeline.md) is read. Rows are ordered by `id`, newest first.

- `GET /servers/{id}/events?limit=&before_id=&category=` → `ServerEventRead[]`

  | Parameter | Meaning |
  |---|---|
  | `limit` | default 50, silently clamped to 1..300; a non-integer is 422 |
  | `before_id` | integer >= 1; only rows with a smaller `id`; anything else is 422 |
  | `category` | repeatable: `lifecycle`, `backups`, `schedules`, `players`, `changes`, `console`; any other value is 422; absent means all |

  A page shorter than `limit` means no older matching row exists; request the next page with
  `before_id` set to the smallest id received. 404 `Server not found` for an unknown server. A
  `files_changed` row can be replaced by a merged row with a greater id, so a client that polls drops
  a row no longer in the newest page.
- `GET /events?limit=` → `ServerEventRead[]` plus `server_name`, for the ten Dashboard kinds only
  (`started`, `stopped`, `crashed`, `crash_restart`, `crash_gave_up`, `backup_created`,
  `backup_restored`, `backup_failed`, `schedule_failed`, `mods_updated`) and servers that still exist.
  Same `limit`; no `before_id` or `category`.

`ServerEventRead`: `id`, `server_id`, `created_at` (UTC), `kind`, `message` (plain text, at most 4000
characters, then ` (+N more characters)`), `category` (never null), `touches_files` (`true`, `false`
or `null` for unknown). The kinds are listed in the [data model](data-model.md#serverevent).

## Settings
- `GET /settings` → `SettingRead[]` (key, label, help, unit, value, min, max, category, `type`);
  `type` is `int` or `bool` (a `bool` has `value` 0 or 1)
- `PATCH /settings` — `{key: integer}` → updated `SettingRead[]`; send 0 or 1 for a `bool`. 422 with a
  `detail` for an unknown key or an out-of-range value, 422 with the validation body for a
  non-integer (a JSON boolean, a float or a string included). Nothing is written when any value is
  invalid. `backup_skip_max_age_days` (category Backups, 1 to 365 days, default 7) is listed like
  any other; the internal rows `timeline_recording_off_at` and `timeline_swept_before` are never
  listed and answer 422 `Unknown setting`.

## Schedules
- `GET /servers/{id}/schedules` · `POST …` · `PATCH …/{sid}` · `DELETE …/{sid}`

## WebSockets

These are outside `/api`.

| Path | The server sends | The client sends |
|---|---|---|
| `/ws/servers/{id}/console` | the last 500 console lines, then each new line as text | console commands as text |
| `/ws/status` | `{"type": "snapshot", "servers": [{server_id, status}…]}` with every server, then `{"type": "status", server_id, status}` per change | nothing |
