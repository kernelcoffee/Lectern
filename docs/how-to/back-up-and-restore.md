# Back up and restore a server

Keep a copy of a whole server, and go back to it when something breaks.

## Create a backup

1. Open the server and its **Backups** tab.
2. Click **Create backup**. It appears at the top of the list with its date and size.

This works while the server runs. The **Properties** tab has the options, under Lectern
settings: **Stop server for backup**, **Backup exclusions** and **Backups to keep**. Beyond that number
(10 by default) the oldest backup is deleted.

To do it every night, add a **Back up server** schedule on the **Schedule** tab.

## Restore a backup

1. Stop the server. **Restore** stays disabled while it runs.
2. On the **Backups** tab, click **Restore** next to the backup and confirm. Everything in the server
   directory is replaced.
3. "Backup restored" confirms it. Start the server.

If Lectern refuses because the backup would not fit, free some disk space or lower the
[restore disk reserve](../reference/configuration.md#app-settings).

## Edit a backup offline

For example, to prune region files so that chunks regenerate.

1. Click **Download** next to the backup and unpack it.
2. Make your changes, then zip the result. Zipping the unpacked folder itself is fine.
3. Click **Upload backup** and choose the zip. It joins the list, marked `uploaded`.
4. Restore it as above.

The zip must hold a whole server, not just a world folder: Lectern refuses one without
`server.properties`, `eula.txt`, `velocity.toml` or `.lectern/`. The size limit is the
[backup upload limit](../reference/configuration.md#app-settings).

How a backup of a running server stays consistent is explained in [Backups](../explanation/backups.md).
