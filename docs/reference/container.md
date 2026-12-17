# Container

The production image is `ghcr.io/kernelcoffee/lectern`: one container that serves the API and the
built web UI on one port. `docker-compose.yml` at the repository root runs it.

## Image tags

Selected with `LECTERN_TAG` in the shipped compose file.

| Tag | Tracks |
|---|---|
| `latest` / `stable` | The newest tagged release (default). |
| `master` | Every push to the `main` branch that passes CI — bleeding edge. |
| `1.2.3` / `1.2` | An exact release / its patch line. |

## Ports and volume

| In the image or compose file | Value |
|---|---|
| Web UI and API | `8000` |
| Minecraft | `25565` |
| Simple Voice Chat | `24454/udp` (published by the compose file) |
| Volume | `/data`, named `lectern_data` in the compose file: database, JREs, caches, backups, server files |
| Stop grace period | `stop_grace_period: 2m` in the compose file |

## User and capabilities

| Item | Value |
|---|---|
| User | `lectern`, uid 1000, gid 1000 (fixed), shell `nologin`, home created |
| Runs as that user | Lectern, every Minecraft server and every mod |
| Image `USER` line | none: the container starts as root to check `/data`, then drops root. `docker exec` without `-u` opens a root shell |
| Process 1 | `uvicorn lectern.main:app --host 0.0.0.0 --port 8000 --timeout-graceful-shutdown 15` |
| Capabilities to drop root | `SETUID`, `SETGID`, `SETPCAP`, at every start |
| Capability to hand over `/data` | `CHOWN`, only for a start that changes ownership |

With `user:` in compose or `docker run --user`, Lectern runs as that id and no ownership is changed.

## Startup messages

The entrypoint, `scripts/docker-entrypoint.sh`, logs to the container log.

| Message | Meaning |
|---|---|
| `handing the data folder ... over`, then `... now belongs to user lectern` | `/data` or one of its direct children was not owned by 1000:1000, so the owner of everything in it was changed, once |
| `docker-entrypoint: <reason and fix>`, then `Lectern was not started.` | Startup failed and the container exited with code 1: a missing capability, an unreadable folder, a handover that did not take, or a folder the user cannot write |

## Shutdown messages

One header line, `shutdown: stopping N server(s)`, then one line per server,
`shutdown: server <id> <outcome>`:

| Outcome | Level | Meaning |
|---|---|---|
| `exited`, `not_running` | INFO | stopped by its own stop command, or already over |
| `terminated`, `killed` | WARNING | ignored the stop, so it was ended by force |
| `survived_kill` | ERROR | still running after the kill |
| `could not be stopped gracefully` | ERROR | the stop itself failed (traceback in the log), so it was force-stopped |
| `could not be stopped at all` | ERROR | the forced stop failed too |

## Health check

| Setting | Value |
|---|---|
| Command | `scripts/docker-healthcheck.sh`, run as `lectern` |
| Request | `curl -q --noproxy '*' -fsS --max-time 4 http://127.0.0.1:8000/api/health` |
| Interval, timeout | 30 s, 5 s |
| Start period, retries | 60 s, 3 |

`docker ps` shows `healthy` or `unhealthy`. `http_proxy`, `ALL_PROXY` and any `.curlrc` are ignored,
so proxy settings for Lectern's downloads never affect the probe. Podman drops `HEALTHCHECK` unless
the image is built in Docker format (`BUILDAH_FORMAT=docker`).

The reasons behind the user, the handover and the probe are in
[Container startup](../explanation/container-startup.md).
