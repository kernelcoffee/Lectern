# Run the container with your own options

Adapt the shipped `docker-compose.yml` to your host. Each section stands alone; the snippets go under the
`lectern` service. After any change, apply it and check that the container comes back:

```bash
docker compose up -d
docker ps                      # the status says "healthy" after a minute or so
```

If it does not stay up, `docker logs lectern` ends with the reason and the fix.

## Publish more Minecraft ports

The compose file publishes a single `25565`. To run several servers at once, or use custom per-server
ports, replace that line under `ports:` with a range:

```yaml
      - "25565-25575:25565-25575"
```

Apply it, then give each server a port in that range: **Server port** when you create it, or its settings
on the **Properties** tab afterwards.

## Keep the data in a host folder

Replace the named volume with a bind mount:

```yaml
    volumes:
      - /srv/lectern:/data
```

The host folder ends up owned by uid 1000, usually the host's first user. A volume or bind mount nested
inside `/data` keeps its owner, and symbolic links are never followed.

If the container stops with `Lectern was not started.`, read the line above it in `docker logs lectern`:

- **The filesystem ignores owners** (FAT, exFAT): mount it with `uid=1000,gid=1000`, move the data, or
  set `user:` as below.
- **uid 1000 owns the folder but cannot write to it:** fix its permissions.

## Run as another user

Set `user:` in compose, or `docker run --user`:

```yaml
    user: "1001:1001"
```

Lectern runs as that id and no ownership is changed. Make the folder writable by it first, or the
container stops with a message naming the id and the folder.

## Open a shell in the container

```bash
docker exec -u lectern -it lectern bash
```

With `-u lectern` the files you create have the right owner. Without it you get a root shell.

## Drop capabilities

With `cap_drop: [ALL]`, add back what the startup needs:

```yaml
    cap_drop: [ALL]
    cap_add: [SETUID, SETGID, SETPCAP, CHOWN]
```

`CHOWN` is only needed for a start that hands the data folder over; drop it after that start. Without the
other three the container stops with a message and never runs Lectern as root.

## Check that Lectern is healthy

```bash
docker ps
```

The status column shows `healthy` or `unhealthy`. With Podman, the check exists only if the image was
built in Docker format (`BUILDAH_FORMAT=docker`).

## Build the image from source

```bash
docker build -t lectern .
```

For a hot-reload stack instead, see [Develop Lectern](develop.md).

Every value the image sets is listed in [Container](../reference/container.md).
