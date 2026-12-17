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
