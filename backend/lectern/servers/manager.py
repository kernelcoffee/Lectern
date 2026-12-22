"""Server process registry + lifecycle.

Owns the ``{server_id: ServerProcess}`` map and the single ``ConsoleHub``, and is
the one place that drives ``Server.status`` as processes come and go. Every
status write goes through ``servers/status.set_status``, which also publishes
the transition to ``StatusHub`` (and so to the ``/ws/status`` feed). Endpoints
call ``start``/``stop``/``restart``/``kill``/``send``; the process layer calls
back into ``_on_state`` when a server changes state or exits; a report from a
process that a restart has already replaced is ignored, so it can never evict
or overwrite its successor.

Stop and restart are scheduled (fire-and-forget) so the HTTP request returns
immediately — ``stopping`` is written synchronously first (so the action
response already carries it), the graceful-shutdown wait happens in the
background and the UI follows the status feed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from .. import events
from ..db import engine
from ..models import Server, ServerStatus
from ..servers.install import build_launch_command, eula_accepted
from ..servers.types import is_proxy_type
from ..ws import ConsoleHub
from . import msmp
from .process import ServerProcess, StopOutcome
from .roster import OnlinePlayer, RosterChange
from .status import set_status

log = logging.getLogger(__name__)

_RESTART_DELAY = 3  # seconds before a crash-restart
# Give up after this many consecutive crashes (counter resets when a start
# reaches `running`) so a boot-looping server doesn't restart forever.
_MAX_CRASH_RESTARTS = 3


class ManagerError(Exception):
    """Base for lifecycle errors; ``status_code`` maps to the HTTP response."""

    status_code = 400


class NotInstalled(ManagerError):
    status_code = 409


class EulaNotAccepted(ManagerError):
    status_code = 409


class AlreadyRunning(ManagerError):
    status_code = 409


class NotRunning(ManagerError):
    status_code = 409


class PortInUse(ManagerError):
    status_code = 409


class ShuttingDown(ManagerError):
    status_code = 409


class ServerManager:
    def __init__(self) -> None:
        self.hub = ConsoleHub()
        self._procs: dict[str, ServerProcess] = {}
        self._crash_counts: dict[str, int] = {}
        # Set by ``shutdown``, cleared by ``reconcile`` at the next startup:
        # while set, ``start`` refuses and a crash schedules no restart.
        self._shutting_down = False

    # --- queries -----------------------------------------------------------

    def is_running(self, server_id: str) -> bool:
        proc = self._procs.get(server_id)
        return bool(proc and proc.running)

    def get_process(self, server_id: str) -> ServerProcess | None:
        """The live process for a server, if any (used by the stats endpoint)."""
        proc = self._procs.get(server_id)
        return proc if proc is not None and proc.running else None

    def registered_process(self, server_id: str) -> ServerProcess | None:
        """The registered process for a server whatever its state, including
        one that has exited but whose pump has not reported it yet (and so is
        not deregistered). Backups compare it across a zip to notice a process
        that came, went or was replaced meanwhile."""
        return self._procs.get(server_id)

    def running_processes(self) -> list[tuple[str, ServerProcess]]:
        """(server_id, process) for every currently-running server — used by the
        stats sampler to record a resource snapshot per tick."""
        return [
            (server_id, proc)
            for server_id, proc in self._procs.items()
            if proc.running
        ]

    # --- status plumbing ---------------------------------------------------

    def _write_status(self, server_id: str, status: str) -> Server | None:
        with Session(engine) as session:
            server = session.get(Server, server_id)
            if server is not None:
                set_status(session, server, status)
                session.refresh(server)
            return server

    async def _on_state(
        self,
        server_id: str,
        status: str,
        detail: str = "",
        source: ServerProcess | None = None,
    ) -> None:
        # A report from a process that is no longer the registered one (a
        # restart already started its successor) must not evict or overwrite
        # the new run.
        if source is not None and self._procs.get(server_id) is not source:
            log.debug("ignoring %s from a superseded process of %s", status, server_id)
            return
        try:
            server = self._write_status(server_id, status)
        except SQLAlchemyError:
            # The status row is a report on the process, not part of its
            # lifecycle: a locked or full database must not stop a stop
            # command from being sent or a finished process from being
            # deregistered. Without the row there is no crash restart either.
            log.exception("could not record status %s for server %s", status, server_id)
            server = None
        if status == ServerStatus.running.value:
            self._crash_counts.pop(server_id, None)
            events.record(server_id, "started")
        if status in (ServerStatus.stopped.value, ServerStatus.crashed.value):
            self._procs.pop(server_id, None)
            if status == ServerStatus.stopped.value:
                events.record(server_id, "stopped")
            if status == ServerStatus.crashed.value:
                # The reason (exit code / signal) — so "why?" is answerable
                # from the timeline instead of archaeology in kernel logs.
                events.record(server_id, "crashed", detail)
            if (
                status == ServerStatus.crashed.value
                and server is not None
                and server.crash_restart
                and not self._shutting_down
            ):
                crashes = self._crash_counts.get(server_id, 0) + 1
                self._crash_counts[server_id] = crashes
                if crashes > _MAX_CRASH_RESTARTS:
                    events.record(
                        server_id,
                        "crash_gave_up",
                        f"crashed {crashes} times in a row",
                    )
                    self.hub.publish(
                        server_id,
                        f"[lectern] crashed {crashes} times in a row — giving up on auto-restart",
                    )
                    return
                events.record(
                    server_id,
                    "crash_restart",
                    f"attempt {crashes}/{_MAX_CRASH_RESTARTS}",
                )
                self.hub.publish(
                    server_id,
                    f"[lectern] crash detected — restarting… (attempt {crashes}/{_MAX_CRASH_RESTARTS})",
                )
                asyncio.create_task(self._delayed_restart(server_id))

    def _on_player(
        self,
        server_id: str,
        change: RosterChange,
        player: OnlinePlayer,
        *,
        source: ServerProcess,
    ) -> None:
        """Record a join or leave the roster of the registered process saw;
        one reported by a superseded process is dropped (as in ``_on_state``).
        Nothing is invented at a stop, a crash or a kill: only what the
        server itself reported."""
        if self._procs.get(server_id) is not source:
            return
        kind = "player_joined" if change == "joined" else "player_left"
        events.record(server_id, kind, f"{player.name} (bot)" if player.bot else player.name)

    def reset_crash_count(self, server_id: str) -> None:
        """Forget crash history — called on a user-initiated start so a server
        that exhausted its auto-restarts gets a fresh set of attempts."""
        self._crash_counts.pop(server_id, None)

    async def _delayed_restart(self, server_id: str) -> None:
        await asyncio.sleep(_RESTART_DELAY)
        with contextlib.suppress(ManagerError):
            await self.start(server_id)

    # --- lifecycle ---------------------------------------------------------

    async def start(self, server_id: str) -> None:
        # Checked before anything else; no await separates this check from
        # registering the process below, so every start that gets past it is
        # in ``_procs`` by the time ``shutdown`` can look.
        if self._shutting_down:
            raise ShuttingDown("Lectern is shutting down")
        if self.is_running(server_id):
            raise AlreadyRunning("Server is already running")

        with Session(engine) as session:
            server = session.get(Server, server_id)
            if server is None:
                raise NotRunning("Server not found")
            if not server.server_jar or not server.java_path or not server.path:
                raise NotInstalled("Server is not installed yet")
            # Proxies (Velocity) have no Minecraft EULA to accept.
            if not is_proxy_type(server.type) and not eula_accepted(Path(server.path)):
                raise EulaNotAccepted("The Minecraft EULA must be accepted first")
            # Never launch a java binary located *inside* the server directory —
            # a mod could drop one there and get it executed (ref: crafty-4).
            java = Path(server.java_path).resolve()
            server_dir = Path(server.path).resolve()
            if java == server_dir or server_dir in java.parents:
                raise NotInstalled(
                    "Refusing to launch: the Java binary is inside the server "
                    "directory (possible tampering)"
                )
            # Port guard: records aren't unique on port (see api/servers.py), so
            # reject launching onto a port a *running* server already binds —
            # otherwise the JVM just fails to bind with a cryptic log line.
            from .stats_sampler import effective_port

            my_port = effective_port(server)
            # Other servers' bound ports, by owner name: running servers' game
            # ports and every registered management port (a start in flight
            # owns its port before its JVM binds it).
            taken: dict[int, str] = {}
            for other_id, proc in self._procs.items():
                if other_id == server_id:
                    continue
                other = session.get(Server, other_id)
                owner = other.name if other is not None else other_id
                if proc.msmp is not None:
                    taken[proc.msmp.port] = owner
                if proc.running and other is not None:
                    taken[effective_port(other)] = owner
            if my_port in taken:
                raise PortInUse(f'Port {my_port} is already in use by "{taken[my_port]}"')
            proxy = is_proxy_type(server.type)
            # Server Management Protocol (Java 1.21.9+, never proxies): the
            # managed keys are rewritten every start; a failure only costs the
            # protocol, the console fallback still works.
            endpoint = None
            msmp_failure = None
            if msmp.manages(server.type, server.mc_version):
                try:
                    endpoint = msmp.enable(
                        server_dir,
                        game_port=my_port,
                        reserved=self._reserved_ports(session, server_id, set(taken)),
                    )
                except (OSError, RuntimeError) as exc:
                    msmp_failure = f"[lectern] management server not enabled — {exc}"
            argv = build_launch_command(
                server.java_path, server.memory_mb, server.server_jar, server.jvm_args,
                nogui=not proxy,
            )
            cwd = server.path
            # Drop rotated logs past the retention window before this run adds more.
            from . import logs as server_logs

            server_logs.prune_logs(Path(server.path), server.log_retention_days)
            set_status(session, server, ServerStatus.starting.value)

        self.hub.clear(server_id)
        # Proxies signal readiness differently (Velocity: "Listening on …").
        ready_marker = "Listening on" if proxy else "Done ("

        async def on_state(sid: str, status: str, detail: str = "") -> None:
            await self._on_state(sid, status, detail, source=proc)

        def on_player(sid: str, change: RosterChange, player: OnlinePlayer) -> None:
            self._on_player(sid, change, player, source=proc)

        proc = ServerProcess(
            server_id, argv, cwd, self.hub, on_state, ready_marker=ready_marker,
            msmp=(
                msmp.MsmpClient(server_id, endpoint.port, endpoint.secret)
                if endpoint is not None
                else None
            ),
            # A proxy's output is not a game server's: no player events.
            on_player=None if proxy else on_player,
        )
        if msmp_failure is not None:
            self.hub.publish(server_id, msmp_failure)
        if endpoint is not None:
            self.hub.publish(
                server_id, f"[lectern] management server on 127.0.0.1:{endpoint.port}"
            )
        self.hub.publish(server_id, f"[lectern] starting: {' '.join(argv)}")
        # Nothing between registering and ``proc.start()``: ``shutdown`` waits
        # for every registered process to settle its spawn, and only
        # ``proc.start()`` settles it (whether the spawn works or not).
        self._procs[server_id] = proc
        await proc.start()

    @staticmethod
    def _reserved_ports(session: Session, exclude_id: str, taken: set[int]) -> set[int]:
        """Ports a new management server must not take: every other server's
        recorded game port plus ``taken`` (running servers' effective game
        ports and registered management ports, computed by ``start``)."""
        return taken | {
            s.port for s in session.exec(select(Server)).all() if s.id != exclude_id
        }

    async def stop(self, server_id: str) -> None:
        proc = self._procs.get(server_id)
        if proc is None or not proc.running:
            raise NotRunning("Server is not running")
        stop_command, timeout = self._stop_params(server_id)
        # Report `stopping` before returning so the action response (and the
        # status feed) carry it; the process's own "stopping" callback then
        # dedupes to a no-op.
        self._write_status(server_id, ServerStatus.stopping.value)
        # Graceful shutdown can take up to `timeout`; don't block the request.
        asyncio.create_task(proc.stop(stop_command, timeout))

    async def restart(self, server_id: str) -> None:
        proc = self._procs.get(server_id)
        if proc is not None and proc.running:
            self._write_status(server_id, ServerStatus.stopping.value)
            asyncio.create_task(self._restart_flow(server_id, proc))
        else:
            await self.start(server_id)

    async def _restart_flow(self, server_id: str, proc: ServerProcess) -> None:
        stop_command, timeout = self._stop_params(server_id)
        await proc.stop(stop_command, timeout)
        with contextlib.suppress(ManagerError):
            await self.start(server_id)

    async def kill(self, server_id: str) -> None:
        proc = self._procs.get(server_id)
        if proc is None or not proc.running:
            raise NotRunning("Server is not running")
        await proc.kill()

    async def send(self, server_id: str, command: str) -> None:
        proc = self._procs.get(server_id)
        if proc is None or not proc.running:
            raise NotRunning("Server is not running")
        await proc.send(command)

    def _stop_params(self, server_id: str) -> tuple[str, int]:
        with Session(engine) as session:
            server = session.get(Server, server_id)
            if server is None:
                return "stop", 60
            return server.stop_command, server.shutdown_timeout

    # --- app lifecycle -----------------------------------------------------

    def reconcile(self) -> None:
        """At startup no processes exist; downgrade any stale live statuses so
        the UI doesn't show a phantom running server after a restart. Installs
        run in-process, so a record still `installing` after a restart can
        never finish — mark it failed rather than spinning forever. Also lifts
        the start refusal a previous ``shutdown`` left on this singleton."""
        self._shutting_down = False
        stale = (
            ServerStatus.starting.value,
            ServerStatus.running.value,
            ServerStatus.stopping.value,
        )
        with Session(engine) as session:
            rows = session.exec(select(Server).where(Server.status.in_(stale))).all()
            for server in rows:
                set_status(session, server, ServerStatus.stopped.value)
            installing = session.exec(
                select(Server).where(Server.status == ServerStatus.installing.value)
            ).all()
            for server in installing:
                set_status(session, server, ServerStatus.install_failed.value)

    def autostart(self) -> None:
        """Schedule a delayed start for every ``auto_start`` server (called from
        the app lifespan after ``reconcile``). Each waits its own
        ``auto_start_delay`` so a host with several auto-start servers doesn't
        launch every JVM at once. Runs only for installed, EULA-accepted
        servers; others are skipped with a console note rather than erroring."""
        with Session(engine) as session:
            rows = session.exec(
                select(Server).where(Server.auto_start == True)
            ).all()
            candidates = [(s.id, s.auto_start_delay) for s in rows]
        for server_id, delay in candidates:
            asyncio.create_task(self._delayed_autostart(server_id, delay))

    async def _delayed_autostart(self, server_id: str, delay: int) -> None:
        await asyncio.sleep(max(0, delay))
        self.reset_crash_count(server_id)
        try:
            await self.start(server_id)
        except EulaNotAccepted:
            self.hub.publish(
                server_id, "[lectern] auto-start skipped — EULA not accepted"
            )
        except ManagerError as exc:
            self.hub.publish(server_id, f"[lectern] auto-start skipped — {exc}")

    async def shutdown(self) -> None:
        """Stop every server Lectern owns the way the Stop button does (its own
        stop command and graceful-stop timeout, then terminate, then kill), all
        at once, and refuse any start from here on. A server already stopping
        is waited for, not sent a second command; one still being launched is
        waited for, then stopped. A server whose stop fails is logged, then
        terminated (and killed if that is not enough), so it is never left
        running behind Lectern. One line per server says how it ended."""
        self._shutting_down = True
        targets = list(self._procs.items())
        if not targets:
            return
        log.info("shutdown: stopping %d server(s)", len(targets))
        results = await asyncio.gather(
            *(self._shutdown_one(server_id, proc) for server_id, proc in targets),
            return_exceptions=True,
        )
        failed: list[tuple[str, ServerProcess]] = []
        for (server_id, proc), result in zip(targets, results, strict=True):
            if isinstance(result, BaseException):
                log.error(
                    "shutdown: server %s could not be stopped gracefully",
                    server_id,
                    exc_info=result,
                )
                failed.append((server_id, proc))
            else:
                _log_ending(server_id, result, "after its graceful-stop timeout")
        if failed:
            await self._force_stop_after_failure(failed)

    async def _shutdown_one(self, server_id: str, proc: ServerProcess) -> StopOutcome:
        await proc.wait_spawned()
        stop_command, timeout = self._stop_params(server_id)
        return await proc.stop(stop_command, timeout)

    async def _force_stop_after_failure(self, failed: list[tuple[str, ServerProcess]]) -> None:
        results = await asyncio.gather(
            *(proc.force_stop() for _, proc in failed), return_exceptions=True
        )
        for (server_id, _), result in zip(failed, results, strict=True):
            if isinstance(result, BaseException):
                log.error(
                    "shutdown: server %s could not be stopped at all", server_id, exc_info=result
                )
            else:
                _log_ending(server_id, result, "after its stop failed")


def _log_ending(server_id: str, outcome: StopOutcome, cause: str) -> None:
    """The one shutdown line per server; the louder the ending, the higher the
    level, since a terminate or kill may have cost the last save."""
    if outcome in (StopOutcome.exited, StopOutcome.not_running):
        log.info("shutdown: server %s %s", server_id, outcome)
    elif outcome in (StopOutcome.terminated, StopOutcome.killed):
        log.warning("shutdown: server %s %s %s", server_id, outcome, cause)
    else:
        log.error("shutdown: server %s %s", server_id, outcome)


# Process-wide singleton (matches the single-instance, LAN-scale deployment).
manager = ServerManager()
