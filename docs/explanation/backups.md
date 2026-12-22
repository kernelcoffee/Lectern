# Backups

A backup is a zip of a whole server directory. The two hard parts are archiving a world that a running
server keeps writing to, and never letting an archive damage anything outside its server. The code is in
`backend/lectern/backups.py`.

## Create

Zip the server directory, excluding a configurable set of paths (by default `logs` and
`crash-reports`), writing to
`LECTERN_DATA/backups/{server_id}/{timestamp}.zip`.

## Running server

With `backup_stop_server` on, the server is stopped, zipped and started again. Otherwise it keeps
running, and the archive is bracketed so that the world on disk holds still:

1. **Pause saving.** The console command `save-off`. Skipped when
   `minecraft:serversettings/autosave` reports saving already off: that is an operator's own
   `save-off`, and it is left alone.
2. **Flush the world.** `minecraft:server/save [true]` through a connected management client, waiting
   up to 120 s. With no client, an error, or a reply other than `true`, the console `save-all flush`
   plus a fixed 2 s grace (`_CONSOLE_FLUSH_GRACE`).
3. **Write the zip.** Files can still change meanwhile, so `session.lock` and unreadable files are
   skipped rather than failing the backup.
4. **Resume saving.** `save-on`, in a `finally`, whenever `save-off` was sent.

A proxy has no world, so it is zipped as is. A `ManagerError` from any console send (the server stopped
meanwhile) is swallowed. Bracketed backups of one server take turns (a per-server `asyncio.Lock`), so
one's `save-on` never lands during another's zip.

The `backup_created` event reads `{filename} ({trigger}, <how>)`, where `<how>` is
`flushed via management protocol`, `flushed via console` or `not flushed`. For a stopped server or a
stop-for-backup it is just `{filename} ({trigger})`.

## Skipping unchanged scheduled backups

An idle server would otherwise fill its backup directory, and use up its retention slots, with
identical archives. With the per-server option `backup_skip_unchanged` on (Properties tab, off by
default), a recurring backup schedule asks `backend/lectern/backup_skip.py` whether the server's newest
backup still describes it, and writes nothing when it does. The rule is to back up when in doubt: a
wrong skip loses a backup, an extra archive costs disk space.

```mermaid
flowchart TD
    fire["scheduler._dispatch, action backup"] --> gate{"option on, recurring?"}
    gate -->|no| create["backups.create_backup"]
    gate -->|yes| decide["backup_skip.decide"]
    decide -->|"any doubt"| create
    decide -->|"nothing counted"| skip["schedule_ran: Backup skipped"]
    create --> row["Backup row: started_at,<br/>event_marker, excluded"]
```

A run that decides to archive looks like any backup; the reason goes to the application log only.

### What is stored

Every archive Lectern writes, whatever its trigger (an upload excepted), stores three nullable facts on
its `Backup` row, read before the server is stopped or flushed:

| Column | Holds |
|---|---|
| `started_at` | when the archive began; `created_at` is when it ended |
| `event_marker` | the timeline's highest event id at that moment; events with a higher id came after |
| `excluded` | the server's `backup_excluded` at that moment |

The marker is left empty, so the next scheduled run archives, when the archive cannot vouch for the
world:

- someone was on the roster, or a record switch was off, or the switch stamp could not be written, or
  the timeline failed to write an event and no stamp has recorded the loss yet;
- a running world was `not flushed`, a file vanished or could not be read (other than `session.lock`
  and the exclusions), or the server started, stopped, crashed or was replaced during the zip. A
  stop-for-backup waits up to 10 seconds (`_STOP_REPORT_TIMEOUT`) for the stopped process to be
  reported before it zips, and carries on without a marker when it is not;
- the world was flushed through the console and a change that counts happened in the 10 minutes before
  it began (`CONSOLE_FLUSH_QUIET_S`). `save-all flush` is not confirmed, so the end of a session just
  before the backup may not be on disk. A stopped server, a stop-for-backup archive and a flush through
  the management protocol are not subject to this;
- reading the marker or the roster failed.

### The decision

The reference is the server's newest `Backup` row, whatever its trigger. The run archives when any of
these holds, and skips otherwise:

| Check | Archives when |
|---|---|
| Option and server | option off, server not installed, or a proxy (a proxy has no player signal) |
| Record switches | any of players, changes, console, schedules is off now, or was off since the reference began (see the stamp, below), or an event failed to write and the loss is not yet stamped |
| Reference row | there is none, or it has no marker or start time (an upload, or a row from before the upgrade), or its `excluded` differs from the server's |
| Reference file | the filename is not one Lectern generates, the file is missing, is a symbolic link, or its size differs from `size_bytes` |
| Age | the reference is older than `backup_skip_max_age_days` (default 7), is dated in the future, or is older than the shortest timeline retention minus 5 minutes |
| People | someone is on the roster now, a stats sample since the reference began shows a player online, or the stats sampler's in-memory record of the last ping that saw anyone (kept since Lectern started) is at or after the reference's start |
| Events | an event of this server above the marker counts as a change; there are 5,000 or more of them; or the marker is above the table's highest id |
| Sweep | the sweep may have deleted rows from after the reference began |
| Errors | any read of the timeline, settings, `Backup` rows or roster fails |

An event counts unless its kind is on a closed list: `started`, `stopped`, `crashed`, `crash_restart`,
`crash_gave_up`, `backup_created`, `backup_failed` (but not a failed restore), `schedule_failed`; a
`changes` event whose `touches_files` is false; and a `schedule_ran` for Start, Stop, Restart, Backup, a
skipped backup, or a mod update with nothing to update. Everything else counts: a change with
`touches_files` true or null, `change_failed`, `console_command`, a command schedule's `schedule_ran`,
`player_joined`, `player_left`, `backup_restored`, and a kind this build does not know. The
[timeline](timeline.md#typed-list-commands) explains why a command counts.

A skip sends the running server nothing (no `save-off`, no flush, no stop or start), prunes nothing and
adds no `Backup` row. The next skip names the same archive. A manual archive can be the reference. A
manual backup, the safety backup before a version change, a one-time backup schedule and a proxy's
backup are never skipped.

### What it cannot see

Skipping trusts the timeline, which records what happens through Lectern. Files edited on the host,
commands typed in game, a world that ticks with nobody online, and a player the roster did not recognise
are not seen; the maximum age (`backup_skip_max_age_days`) is the only answer, so each of them can go
unarchived for up to that long. A server with a daily command schedule, or a timeline retention of one
day with a daily backup, never skips: that follows from the rules and is not a fault.

Lectern also archives on the first run after it restarts, because nothing recorded the time it was not
running: the timeline gives the reason in [Record-switch stamp](timeline.md#record-switch-stamp-and-sweep-cutoff).

## Path-traversal guard

The backup destination must be **outside** the server directory. This is checked before a backup is
written or an upload adopted (borrowed from Crafty's approach), to avoid recursive or destructive
archives. Restore relies on its own check of the archive's entries.

## Restore

Refused while the server runs. The archive is validated first: name and format, no absolute or `..`
entries, and a zip-bomb guard. The guard requires the total uncompressed size to fit in the server
filesystem's free space minus the
[restore disk reserve](../reference/configuration.md#app-settings). Validation runs in a thread, off the
event loop. A refused archive returns 409 and records no event.

Then the server data is replaced, and the result is recorded as a `backup_restored` or `backup_failed`
event.

## Retention

After each backup or upload, the oldest beyond the per-server limit (default 10) are
deleted.

## Upload

The multipart body is parsed straight off the request stream by `api/upload.py`
(`receive_upload`, python-multipart, not `UploadFile`, which would first spool the whole file
to the system temp dir — the container's writable layer, not the data volume). The `file` part
is written once, to a `.part` temp file inside `LECTERN_DATA/backups/{server_id}/` (never the
server dir). The `max_backup_upload_mb` tunable (Settings → Uploads, default 16384 MB, env
`LECTERN_MAX_BACKUP_UPLOAD_MB`) is enforced twice: a `Content-Length` over the cap is refused
with 413 before anything is stored, and the streamed byte count aborts with 413 as well.

- The archive is then validated off the event loop with the same `_validate_archive` restore
  uses (zip, CRC, no absolute/`..` entries; the zip-bomb/disk-space guard runs only at restore,
  since upload never unpacks). Because restore replaces the entire server dir, upload also
  requires at least one file and a whole-server shape: `server.properties`, `eula.txt`,
  `velocity.toml` or `.lectern/` at the archive root, or inside exactly one top-level folder.
  In the wrapped case (what desktop zip tools produce from an unpacked backup; a macOS
  `__MACOSX/` tree is ignored) the archive is re-packed in a thread with the folder stripped
  and `__MACOSX/` dropped, using the server's `backup_compress` setting, so stored backups
  always have the server files at the root and restore needs no special case.
- A valid archive is renamed to the usual `{timestamp}.zip` (microsecond UTC timestamp, same as
  create), recorded with `trigger="uploaded"`, and retention is applied. Any failure deletes
  the temp file and records a `backup_failed` event; success records `backup_created`
  (`… (uploaded)`).
- An uploaded archive can carry any `.lectern/manifest.json`, so the content manager treats the
  manifest as untrusted: every path built from an item's `kind`, `filename` or `mrpack_path`
  goes through `content.manager.confine` (must resolve inside the server dir, symlinks
  followed). Entries that escape are refused for toggle/download and delete nothing on remove.
- The file-manager upload uses the same helper. The file is staged as a `.part` under the
  server's `.lectern/` (same filesystem as any destination, hidden and protected), because the
  `path` field may arrive after the file bytes; it is then renamed into place. Text fields are
  capped at 1 MiB each; a missing `file` part is a 400, an over-cap body a 413, and no `.part`
  survives a failure.
- Backups skip `.lectern/*.part`, and startup (`backups.sweep_stale_parts`, after reconcile)
  deletes `.part` files a killed process left in `.lectern/` or the backups dirs.
