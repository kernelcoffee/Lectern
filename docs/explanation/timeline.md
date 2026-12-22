# Event timeline

The live console shows what is happening; the timeline remembers what happened, so a 3 a.m. crash, a
failed nightly backup or an edit made last week is still reviewable. It is a persisted, per-server list
of events in six categories, shown in the server's **Timeline** tab (filtered by category) and, for ten
incident kinds, in the Dashboard's recent-events panel. The kinds, fields and endpoints are in the
[data model](../reference/data-model.md#serverevent) and the [API](../reference/api.md#events); the
settings are in the [configuration](../reference/configuration.md#timeline-settings).

## Categories

| Category | What it records | Can be switched off |
|---|---|---|
| `lifecycle` | starts, stops, crashes, auto-restarts and give-ups | no |
| `backups` | backup created, restored, failed | no |
| `schedules` | a schedule ran, or failed | successful runs only; a failed run is always recorded |
| `players` | joins and leaves | yes |
| `changes` | changes made in Lectern: mods, properties, settings, files, player lists, world import, version change, proxy links, and so on | yes |
| `console` | commands sent from Lectern's console | yes |

The category is stored on each row when it is written, looked up from the kind in `events.KINDS`, so a
category filter is an indexed comparison and not a list of kinds that every query must carry. A kind the
registry does not know is stored under `lifecycle` and logged; nothing is dropped. The kind itself stays an
open string, so the frontend shows an unknown kind under its category's label.

## Order and ids

The row `id` is the order of the timeline; `created_at` is for display only. Paging with `before_id` and
a client that polls both depend on ids never going backwards. SQLite hands out a deleted top id again, so
two rules keep them growing:

- no statement deletes the row holding the table's highest id (the sweep and a server's deletion leave it
  for the next sweep);
- a merged burst inserts its new row before it deletes the row it replaces.

Rows are never updated. The one exception is the startup backfill of `category` for rows an older build
wrote.

## Recording

`events.record(server_id, kind, message, touches_files=...)` writes one row in one short commit. The
timeline is best effort: a locked table, a missing engine or a failed commit is logged and dropped, never
raised, so recording can never break the action it records. The log line carries neither the message (a
console command may hold a password) nor SQL parameters. A message is stored whole up to 4,000
characters; a longer one is cut and ends with ` (+N more characters)`.

Changes are recorded only when something changed: a `PATCH` whose values equal the stored ones, a refused
request, and an install that fails before writing record nothing. Property and settings events name the
keys, never the old or new values, so a password never reaches the timeline. When a change request fails
after it already wrote in the server directory (an unzip that hit an unsafe member, a download whose
checksum failed after the old file was removed), `change_failed` records what was done.

`touches_files` is true on a change that wrote in the server directory, false when only Lectern's own
configuration changed, and null when unknown or not applicable: on every row that is not a change and on
every row written before the upgrade. The UI marks only `true`.

### File-manager bursts

Saving several files in the file manager would drown the timeline, so writes to one server within 60
seconds, with no other event of that server in between, merge into one `files_changed` row ("3 file
changes: Saved a.yml; Saved b.yml; ..."). Another event of the same server, a gap over 60 seconds or a
write on another server starts a new row. A client that polls must therefore drop a row that is no longer
in the newest page, as the merged row replaces it.

### Players

`Roster.on_change` reports a join or a leave, from the console line or from the management protocol,
whichever arrives first; the roster counts each once. A bot carries `(bot)` after its name. A leave is
recorded for a graceful stop (the server prints the lines) but not for a crash or a kill, and nothing is
recorded on a proxy.

### Typed list commands

`whitelist add|remove`, `op`, `deop`, `ban`, `pardon` and `kick` typed in the console, or sent by a
command schedule, are Changes (`playerlist_changed`, `player_kicked`) once the server rewrote the list
file within 10 seconds. Unconfirmed, they stay `console_command` or the `schedule_ran` message, so a
typed command never vanishes. `whitelist on|off`, `ban-ip` and `pardon-ip` stay console text.
`servers/typed_commands.py` does this reading.

A console command or a command schedule can therefore change a server's files or lists without being
recorded as a change; anything that reasons about "what changed since the last backup" must treat them
as possible changes.

## Retention

Nothing is pruned on write. `events.Sweeper` runs `events.sweep` at startup and then hourly, in a thread,
deleting in batches of 500 so a recording waiting for the database lock never waits long. It makes
three passes, in this order:

1. rows of servers that no longer exist;
2. rows older than their category's days (default 30, kept within 1 to 365 whatever the stored value);
3. rows beyond 5,000 per category and server, oldest ids first (a category passing the limit wakes the
   sweep early).

A failed sweep is logged and tried again an hour later. Deleting a server deletes its events at once
(`DELETE /api/servers/{id}` still answers 204 if that fails).

## Record-switch stamp and sweep cutoff

A switch that is off leaves no trace on the rows it hid, and a sweep deletes rows without leaving any.
Two rows of the `Setting` table, which are not [app settings](../reference/configuration.md#app-settings)
and are never listed or writable through `/api/settings`, let a reader of "what changed since X" know
when the timeline cannot be trusted. [Skipping unchanged backups](backups.md#skipping-unchanged-scheduled-backups)
reads both.

| Key | Holds | Written |
|---|---|---|
| `timeline_recording_off_at` | the last moment the timeline was known to be incomplete (ISO-8601 UTC) | after a settings change that names any record switch (whatever its value), leaves one off, or follows a failed event write; at every startup; at every hourly sweep while a switch is off |
| `timeline_swept_before` | the latest time before which the sweep may have deleted rows; never moves back | by each sweep, before it deletes; when the write fails the sweep deletes nothing |

Writing the stamp never raises: a failure is logged and remembered in memory (`events.stamp_lost`), and
a reader then trusts nothing until a stamp is written.

An event the timeline fails to write sets the same in-memory flag (`events.mark_incomplete`). The next
hourly sweep, settings change or startup writes it as the stamp.

## Dashboard feed

`GET /api/events` returns only ten incident kinds, picked kind by kind through the index
`ix_serverevent_kind_id`, so a server whose newest rows are joins and file changes does not push its
older crash out of the feed. That speed assumes SQLite holds no `ANALYZE` statistics; Lectern never runs
`ANALYZE`.
