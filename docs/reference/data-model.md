# Data model

SQLModel tables in `LECTERN_DATA/lectern.sqlite`, declared in `backend/lectern/models.py`.

**This page is partial.** The `ServerStat` and `Player` tables and some columns are not
listed yet; `models.py` has them all.

| Table | Fields (summary) |
|-------|------------------|
| **Server** | `id` (uuid), `name`, `path`, `type` (vanilla\|fabric\|quilt\|neoforge\|forge\|velocity), `mc_version`, `loader_version`, `java_major`, `java_path`, `port`, `memory_mb`, `jvm_args`, `auto_start`, `crash_restart`, `stop_command` (default `stop`), `shutdown_timeout`, `status`, `backup_skip_unchanged` (default false), `created_at` |
| **ContentItem** | `id`, `server_id` (fk), `kind`, `source`, `project_id`, `version_id`, `slug`, `name`, `filename`, `sha512`, `channel` (release\|beta\|alpha — allowed release channel for updates), `enabled`, `installed_at` |
| **Backup** | `id`, `server_id` (fk), `filename`, `size_bytes`, `created_at`, `trigger` (manual\|scheduled\|uploaded), `started_at`, `event_marker`, `excluded`: see [below](#backup) |
| **Schedule** | `id`, `server_id` (fk), `action` (start\|stop\|restart\|backup\|command\|update_mods), `cron`, `enabled` |
| **ServerEvent** | `id` (the order), `server_id` (fk), `created_at`, `kind`, `message`, `category`, `touches_files`: see [below](#serverevent) |
| **Setting** | `key`, `value`: overrides of the [app settings](configuration.md#app-settings), plus two internal rows: see [below](#setting) |

`Server.status` is one of `installing`, `install_failed`, `stopped`, `starting`, `running`,
`stopping` or `crashed`, and is reconciled at startup.

## Backup

`started_at`, `event_marker` and `excluded` are nullable columns added to existing databases at startup;
they are null on every row written before the upgrade and on uploads, and are never returned by the API.
They serve the [skip decision](../explanation/backups.md#skipping-unchanged-scheduled-backups).

| Column | Holds |
|---|---|
| `started_at` | when the archive began (`created_at` is when it ended) |
| `event_marker` | the highest `ServerEvent.id` when it began; null when the archive could not vouch for the world |
| `excluded` | the server's `backup_excluded` when it began |

## Setting

Two rows are not app settings and are never listed or writable through `/api/settings` (a PATCH naming
them answers 422 `Unknown setting`): `timeline_recording_off_at` and `timeline_swept_before`, both
ISO-8601 UTC times. See [Record-switch stamp and sweep cutoff](../explanation/timeline.md#record-switch-stamp-and-sweep-cutoff).

## ServerEvent

One row of a server's [event timeline](../explanation/timeline.md). `category` and `touches_files` are
nullable columns added to existing databases at startup; the first start backfills `category` from
`kind` and leaves `touches_files` null. The index `ix_serverevent_kind_id` on `(kind, id)` serves the
Dashboard feed and is also created on upgrade.

| Category | Kinds |
|---|---|
| `lifecycle` | `started`, `stopped`, `crashed` (message = exit reason), `crash_restart`, `crash_gave_up` |
| `backups` | `backup_created`, `backup_restored`, `backup_failed` |
| `schedules` | `schedule_ran`, `schedule_failed` |
| `players` | `player_joined`, `player_left` (message = name, then ` (bot)` for a bot) |
| `console` | `console_command` (message = the command text) |
| `changes` | `content_changed`, `mods_updated`, `properties_changed`, `settings_changed`, `files_changed`, `playerlist_changed`, `player_kicked`, `world_imported`, `version_changed`, `proxy_linked`, `eula_accepted`, `schedule_changed`, `backup_deleted`, `pack_offered`, `server_cloned`, `server_created`, `change_failed` |

`touches_files` is `true` or `false` on `changes` rows and null on every other row.
