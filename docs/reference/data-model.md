# Data model

SQLModel tables in `LECTERN_DATA/lectern.sqlite`, declared in `backend/lectern/models.py`.

**This page is partial.** The `ServerStat`, `ServerEvent` and `Player` tables and some columns are not
listed yet; `models.py` has them all.

| Table | Fields (summary) |
|-------|------------------|
| **Server** | `id` (uuid), `name`, `path`, `type` (vanilla\|fabric\|quilt\|neoforge\|forge\|velocity), `mc_version`, `loader_version`, `java_major`, `java_path`, `port`, `memory_mb`, `jvm_args`, `auto_start`, `crash_restart`, `stop_command` (default `stop`), `shutdown_timeout`, `status`, `created_at` |
| **ContentItem** | `id`, `server_id` (fk), `kind`, `source`, `project_id`, `version_id`, `slug`, `name`, `filename`, `sha512`, `channel` (release\|beta\|alpha — allowed release channel for updates), `enabled`, `installed_at` |
| **Backup** | `id`, `server_id` (fk), `filename`, `size_bytes`, `created_at`, `trigger` (manual\|scheduled\|uploaded) |
| **Schedule** | `id`, `server_id` (fk), `action` (start\|stop\|restart\|backup\|command\|update_mods), `cron`, `enabled` |
| **Setting** | `key`, `value`: overrides of the [app settings](configuration.md#app-settings) |

`Server.status` is one of `installing`, `install_failed`, `stopped`, `starting`, `running`,
`stopping` or `crashed`, and is reconciled at startup.
