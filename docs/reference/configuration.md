# Configuration

Every setting is optional. Deployment settings are environment variables; app settings can also be
changed while Lectern runs.

## Deployment settings

Read from the environment, or from a `.env` file in the directory Lectern starts in.

| Variable | Default | Purpose |
|---|---|---|
| `LECTERN_DATA` | `/data` in the image, `./data` elsewhere | Directory for the DB, JREs, caches, backups, and server files. |
| `LECTERN_HOST` | `0.0.0.0` | Bind address when Lectern is started with `python -m lectern.main`. |
| `LECTERN_PORT` | `8000` | Port when Lectern is started with `python -m lectern.main`. |
| `LECTERN_STATIC_DIR` | `/app/static` in the image, unset elsewhere | Directory of the built web UI to serve. Unset, only the API is served. |
| `LECTERN_ALLOWED_HOSTS` | *(empty)* | Extra names or IP addresses Lectern may be reached by, comma-separated and exact (e.g. `mc.example.org,192.0.2.5`). `*` switches the [Host and Origin check](#host-and-origin-check) off. |

`LECTERN_HOST` and `LECTERN_PORT` have no effect in the production image, whose command passes
`--host 0.0.0.0 --port 8000` to uvicorn; change the published port instead. The same holds for
any other start through the `uvicorn` command line.

## App settings

Editable at runtime from the in-app **Settings** page and persisted in the database.
The environment variables only set their defaults (a value saved on the Settings page wins).

| Variable | Default (MB) | Allowed (MB) | Settings label | API key |
|---|---|---|---|---|
| `LECTERN_DEFAULT_MEMORY_MB` | `2048` | 256 to 65536 | Default server memory | `default_memory_mb` |
| `LECTERN_DEFAULT_PROXY_MEMORY_MB` | `512` | 256 to 8192 | Default proxy memory | `default_proxy_memory_mb` |
| `LECTERN_MAX_FILE_UPLOAD_MB` | `2048` | 1 to 102400 | File manager upload limit | `max_file_upload_mb` |
| `LECTERN_MAX_WORLD_UPLOAD_MB` | `20480` | 1 to 102400 | World import upload limit | `max_world_upload_mb` |
| `LECTERN_MAX_BACKUP_UPLOAD_MB` | `16384` | 1 to 1048576 | Backup upload limit | `max_backup_upload_mb` |
| `LECTERN_RESTORE_DISK_RESERVE_MB` | `1024` | 0 to 1048576 | Restore disk reserve | `restore_disk_reserve_mb` |

The restore disk reserve is the free space a restore must leave on the disk once the backup is
unpacked; `0` keeps only the check that the backup fits.

### Backup settings

On the Settings page under **Backups**. It limits the per-server option *Skip scheduled backups when
nothing changed* ([how it decides](../explanation/backups.md#skipping-unchanged-scheduled-backups)).

| Variable | Default | Allowed | Settings label | API key |
|---|---|---|---|---|
| `LECTERN_BACKUP_SKIP_MAX_AGE_DAYS` | `7` | 1 to 365 days | Back up at least every | `backup_skip_max_age_days` |

A server with the option on still gets a scheduled backup once its newest backup is this old. A value
outside the range in the environment is read as the nearest bound, so the limit cannot be switched off.
It also bounds what Lectern cannot see: files edited on the host, commands typed in game, a world running
with nobody online. A stored value applies to the next scheduled run.

### Timeline settings

The [event timeline](../explanation/timeline.md) keeps each category for a number of days, and four
categories can be switched off. Both are on the Settings page under **Timeline**. A switch applies to
the next action; a days value at the next sweep (at startup, then hourly). Lifecycle and backup events
have no switch, and a failed schedule run is recorded even with the schedule switch off.

| Variable | Default | Allowed | Settings label | API key |
|---|---|---|---|---|
| `LECTERN_TIMELINE_LIFECYCLE_DAYS` | `30` | 1 to 365 days | Keep lifecycle events | `timeline_lifecycle_days` |
| `LECTERN_TIMELINE_BACKUPS_DAYS` | `30` | 1 to 365 days | Keep backup events | `timeline_backups_days` |
| `LECTERN_TIMELINE_SCHEDULES_DAYS` | `30` | 1 to 365 days | Keep schedule events | `timeline_schedules_days` |
| `LECTERN_TIMELINE_PLAYERS_DAYS` | `30` | 1 to 365 days | Keep player events | `timeline_players_days` |
| `LECTERN_TIMELINE_CHANGES_DAYS` | `30` | 1 to 365 days | Keep change events | `timeline_changes_days` |
| `LECTERN_TIMELINE_CONSOLE_DAYS` | `30` | 1 to 365 days | Keep console commands | `timeline_console_days` |
| `LECTERN_TIMELINE_RECORD_PLAYERS` | on | 0 or 1 | Record player joins and leaves | `timeline_record_players` |
| `LECTERN_TIMELINE_RECORD_CHANGES` | on | 0 or 1 | Record changes made in Lectern | `timeline_record_changes` |
| `LECTERN_TIMELINE_RECORD_CONSOLE` | on | 0 or 1 | Record console commands | `timeline_record_console` |
| `LECTERN_TIMELINE_RECORD_SCHEDULES` | on | 0 or 1 | Record schedule runs | `timeline_record_schedules` |

While a timeline record switch is off, a server set to skip unchanged backups backs up on every
scheduled run.

## Host and Origin check

Lectern refuses, before any route runs, every request and WebSocket handshake whose `Host` or
`Origin` header breaks these rules. A normal LAN install needs no configuration.
[Request guard](../explanation/request-guard.md) explains why the check exists.

| Rule | Passes without configuration | Otherwise |
|---|---|---|
| Host | any IP address; `localhost`; a single-word name; a name ending in `.local`, `.lan`, `.home.arpa`, `.internal` | must be listed in `LECTERN_ALLOWED_HOSTS` |
| Origin (checked only when present) | the request's own Host name; a loopback, private (10/8, 172.16/12, 192.168/16, fc00::/7) or link-local IP address; a LAN-safe name | must be listed; a public IP address, `null`, a non-http(s) scheme are refused |

- `Host` is the address the request was sent to; `Origin` is the page making the request. `curl`
  and scripts send no `Origin`, so they pass that rule.
- Ports are ignored. `Origin: null` is always refused.
- Entries in `LECTERN_ALLOWED_HOSTS` are names or IP addresses, IPv6 with or without brackets. An
  entry that is neither is ignored, with a warning at startup.
- `LECTERN_ALLOWED_HOSTS=*` switches both checks off and logs a warning at startup.

A refused request gets `403` with JSON `{"detail": "Refused: Host 'x' is not allowed. ..."}`, naming
`LECTERN_ALLOWED_HOSTS`. A refused WebSocket handshake is closed with code `1008` before it is
accepted, which the server answers as a 403 handshake.

To put Lectern behind a public name, see [Run Lectern behind a reverse proxy](../how-to/reverse-proxy.md).
