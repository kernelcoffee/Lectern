# Update mods

Bring a server's Modrinth mods to their newest compatible version.

1. Back the server up, so that you can [go back](back-up-and-restore.md).
2. Open the server's **Mods** tab and click **Check updates**. "Everything is up to date." means there is
   nothing to do.
3. Click **Update all**, or **Update** on single mods. Lectern downloads and verifies the new versions
   and swaps them in.
4. Restart the server: mod changes take effect at the next start.

If the server no longer starts, open the **Details** of the mod you suspect and install its previous
build, or restore the backup.

**To update regularly,** add a schedule on the **Schedule** tab with **Update mods**
as the action.

**To accept beta or alpha builds of one mod,** change the release type shown on its row. By default only
releases are offered.

**To keep a mod on a version,** open its **Details** and click **Pin current version**, or install another
build from the same list, which pins it too. Update checks and the schedule skip pinned mods.
