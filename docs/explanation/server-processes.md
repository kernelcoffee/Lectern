# Server processes

Each Minecraft server is an `asyncio` subprocess owned by Lectern, with one background task reading its
output. There is no thread per server: the event loop waits for output, exits and timeouts, so a crash
or a stop is noticed as it happens instead of by polling.

```mermaid
stateDiagram-v2
    [*] --> installing
    installing --> stopped: jar and Java ready
    installing --> install_failed
    stopped --> starting: start
    starting --> running: ready line or server/started
    starting --> stopping: stop
    running --> stopping: stop
    stopping --> stopped: process exited
    starting --> crashed: non-zero exit
    running --> crashed: non-zero exit
    running --> stopped: kill or clean exit
    crashed --> starting: start, or restart on crash
```

The values of `Server.status` and what moves a server between them. A process that exits with code 0,
such as after `stop` typed in the console, is `stopped`, not `crashed`. When Lectern starts, `reconcile`
sets any leftover `starting`, `running` or `stopping` to `stopped`, and `installing` to `install_failed`.

## Launch

`ServerProcess` launches the server via
`asyncio.create_subprocess_exec` with Java, the memory limits (`-Xmx`, `-Xms`), the JVM arguments, and
the jar or JVM arguments file. stdin and stdout are pipes; stderr joins stdout.

## Console output

A background task reads stdout **line by line**, appends to a bounded **ring buffer** (the last
500 lines), and pushes each line to the **`ConsoleHub`**, which fans it out to all WebSocket
subscribers for that server.

## Commands

What the UI sends is written to the process **stdin** (`proc.stdin.write(cmd + "\n")`).

## Graceful stop

Sends the configured `stop_command` (`stop`), waits up to `shutdown_timeout`,
then falls back to `terminate()`, and finally kills the process tree via `psutil` if needed.
After the exit, stop/kill wait (up to 5 s) for the stdout pump to report the final state, and
the manager ignores reports from a process a restart has already replaced, so an old run's
`stopped` never lands on its successor.

## Shutdown with Lectern

`ServerManager.shutdown` is called from the lifespan in `main.py`, after the scheduler and stats sampler
stop. It runs `ServerProcess.stop` on every registered process at once, each with its own `stop_command`
and `shutdown_timeout`, so the wait is the slowest server, not the sum. A server still being launched is
waited for, then stopped; one already `stopping` is waited for, not sent a second command.

Nothing can start meanwhile. A shutting-down flag makes `ServerManager.start` raise `ShuttingDown` (409)
and keeps a crash from scheduling a restart; `reconcile` clears the flag at the next startup. Servers are
not resumed at the next boot.

A failure never blocks the rest. A status write that fails is logged, and a server whose stop raised is
force-stopped. Each server's outcome goes to the log
([messages](../reference/container.md#shutdown-messages)), not to the event timeline; the lifespan
attaches a stderr handler so that these lines reach `docker logs`.

- **Time budget:** the image runs `uvicorn ... --timeout-graceful-shutdown 15`, so open
  requests delay the stops by at most 15 s. `docker-compose.yml` sets `stop_grace_period: 2m`
  (`docker run --stop-timeout 120`), enough for a graceful-stop timeout up to about 75 s: 15 s
  for requests, the timeout, 10 s for the terminate step (`_TERMINATE_GRACE`), a margin.
- **Outside Docker:** servers are spawned with `start_new_session=True`, so a terminal Ctrl+C
  reaches only Lectern. The lifespan turns SIGHUP into SIGTERM (`_hangup_shuts_down`) so a
  closed terminal gets the same graceful shutdown, unless SIGHUP is ignored (`nohup`), not the
  default, or the lifespan is off the main thread. On Linux each server also gets a
  parent-death SIGTERM (`PR_SET_PDEATHSIG` in `_end_with_parent`), so a SIGKILLed or crashed
  Lectern still makes the JVM save and exit. It does nothing when Lectern is PID 1 of the
  container, where the kernel kills the servers first. On a forced quit (a second Ctrl+C) the
  event loop cancels each server's output pump, which sends the server SIGTERM and waits for it
  to exit with no deadline and no kill.
- **Not covered:** a hard kill of Lectern in the container, and a server that outlives Lectern
  is not detected by `reconcile` (no PID is stored).

## Crash detection

An unexpected process exit sets status `crashed`; if `crash_restart` is on,
the server is restarted — **capped** (3 consecutive attempts, counter reset once the server
reaches `running`) so a boot-looping server doesn't restart forever (Crafty's lesson).

## Console WebSocket

A client that connects to `/ws/servers/{id}/console` first gets the ring buffer's history, then live
lines. The text it sends is treated as console commands.

## Status feed

Every change of an existing server's status goes through `servers/status.set_status`, which commits and
then publishes to `StatusHub`. It is a no-op when the status is unchanged, so double writes never
duplicate an event. `/ws/status` sends a snapshot of all servers, then one message per transition
([format](../reference/api.md#websockets)). Stop and restart write `stopping` before scheduling the
shutdown, so the action response already carries it.

## Stats

Two readers share the same primitives: `psutil` on the process for CPU and memory, and a Minecraft
**Server List Ping** to `127.0.0.1:{port}` for online and maximum players and the MOTD.

- **Live:** computed on `GET /servers/{id}/stats`, driven by frontend polling, so nothing is measured
  for a page nobody is watching.
- **History:** `servers/stats_sampler.py` runs one loop for the whole app. Every 30 s it stores a
  `ServerStat` row per running server and drops samples older than 24 hours; about every 5 minutes it
  measures the size of each server directory and world, which is too slow to do inside a request.

The ping uses the port read from `server.properties` (the DB column can drift), and the parser handles
all MOTD `description` variants (plain string, `translate`, `extra[]`) with the favicon optional (see
[Crafty Controller 4](crafty-4.md)).
