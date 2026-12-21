# Upgrade or stop Lectern safely

Move to another version of Lectern, or stop it, without losing what players built since the last
autosave.

## Upgrade

```bash
docker compose pull && docker compose up -d
```

Running Minecraft servers are stopped gracefully first. Afterwards, start the ones you want again: only
servers with auto-start on come back by themselves. The sidebar shows the version Lectern now runs. If the
page does not load, `docker logs lectern` says why.

To choose a version instead of the newest release, set `LECTERN_TAG` ([all tags](../reference/container.md#image-tags)):

```bash
LECTERN_TAG=1.2.3 docker compose up -d          # pin a version
LECTERN_TAG=master docker compose up -d         # ride the main branch
```

The first start on a version with the [event timeline](../explanation/timeline.md) deletes events older
than 30 days (the default for each category; change it under **Timeline** on the Settings page).

Upgrading an install that still ran as root hands the data folder to uid 1000 on the first start. On a
large folder this can take a while; the log shows `handing the data folder ... over`, then
`... now belongs to user lectern`.

## Stop

```bash
docker compose stop
```

Lectern stops every running server the way the Stop button does: each gets its own stop command and
graceful-stop timeout, all at the same time, so worlds are saved. A server that ignores the stop is
terminated, then killed.

Check how each server ended. There is one line per server, and `exited` is a clean stop
([all outcomes](../reference/container.md#shutdown-messages)):

```bash
docker logs lectern 2>&1 | grep shutdown:
```

`docker compose down` stops the servers the same way but also removes the container, and its log with it.
The data volume stays.

## Give slow servers more time

The shipped `docker-compose.yml` sets `stop_grace_period: 2m`, because Docker's default of 10 s would
kill slower servers mid-save. Two minutes covers a per-server graceful-stop timeout up to about 75 s.

- If you raise a server's timeout above that, raise the grace period by the same amount.
- If you run your own compose file, add `stop_grace_period: 2m` yourself.
- With `docker run`, use the equivalent option:

  ```bash
  docker run --stop-timeout 120 ...
  ```

[Shutdown with Lectern](../explanation/server-processes.md#shutdown-with-lectern) breaks the two minutes
down.

## What is still lost

A hard kill of Lectern (`docker kill`, power loss, out-of-memory kill) loses what the last autosave did
not write.
