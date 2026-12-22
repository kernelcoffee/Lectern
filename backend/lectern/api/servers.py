"""Server CRUD + lifecycle endpoints.

Creation kicks off the M3 install pipeline (download jar, provision Java, write
config) as a background task. M4 adds process control (start/stop/restart/kill),
EULA acceptance, and the live console WebSocket, all driven by the process
``manager``.

Requests that change a server record one event on its timeline once they
succeeded (``lectern.events``): names of the keys and fields changed, never
their values. The console socket records each non-empty command the running
server accepted.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import tempfile
import time
import uuid
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import anyio
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from sqlmodel import Session, select

from .. import app_settings, backup_skip, events
from ..config import get_settings
from ..content import manager as content_manager
from ..db import get_session
from ..models import (
    InstallProgressRead,
    MigrationReportRead,
    MsmpRead,
    PingRead,
    PropertiesRead,
    Server,
    ServerCloneRequest,
    ServerCreate,
    ServerDetailRead,
    ServerRead,
    ServerSettingsUpdate,
    ServerSizeRead,
    ServerStat,
    ServerStatsRead,
    ServerStatus,
    ServerSuggestRead,
    StatSampleRead,
    VersionChangeRead,
    VersionChangeRequest,
    WorldImportRead,
)
from ..providers.base import download_file
from ..servers import msmp, typed_commands, velocity, world_import
from ..servers import properties as props
from ..servers import stats as stats_mod
from ..servers import version_change as version_change_mod
from ..servers.install import eula_accepted, get_progress, install_server, set_eula
from ..servers.manager import ManagerError, manager
from ..servers.stats_sampler import stats_sampler
from ..servers.types import is_proxy_type
from ..ws import progress_hub, status_hub

router = APIRouter(prefix="/api/servers", tags=["servers"])
log = logging.getLogger(__name__)

# WebSocket console lives outside the /api prefix (see docs/reference/api.md),
# and Vite proxies /ws separately.
console_router = APIRouter(tags=["console"])

_ACTIONS = {"start", "stop", "restart", "kill"}
# A live ``serversettings/*/set`` normally answers at once; past this the set
# is read back (``_SETTING_READ_BACK_TIMEOUT``, a lagging server) before the
# file is touched.
_SET_TIMEOUT = 5.0
_SETTING_READ_BACK_TIMEOUT = 30.0


def _detail(server: Server) -> ServerDetailRead:
    data = ServerRead.model_validate(server, from_attributes=True).model_dump()
    return ServerDetailRead(
        **data,
        jvm_args=server.jvm_args,
        auto_start=server.auto_start,
        auto_start_delay=server.auto_start_delay,
        crash_restart=server.crash_restart,
        stop_command=server.stop_command,
        shutdown_timeout=server.shutdown_timeout,
        log_retention_days=server.log_retention_days,
        backup_excluded=server.backup_excluded,
        backup_max=server.backup_max,
        backup_compress=server.backup_compress,
        backup_stop_server=server.backup_stop_server,
        backup_skip_unchanged=server.backup_skip_unchanged,
        eula_accepted=(
            True
            if is_proxy_type(server.type)
            else (eula_accepted(Path(server.path)) if server.path else False)
        ),
        running=manager.is_running(server.id),
        msmp=_msmp_read(server.id),
    )


def _msmp_read(server_id: str) -> MsmpRead | None:
    """Management-protocol connection state; None without a client (stopped,
    proxy, or a Minecraft version older than 1.21.9)."""
    proc = manager.get_process(server_id)
    if proc is None or proc.msmp is None:
        return None
    return MsmpRead(connected=proc.msmp.connected, schema_version=proc.msmp.schema_version)


@router.get("", response_model=list[ServerRead])
def list_servers(session: Session = Depends(get_session)) -> list[Server]:
    return list(session.exec(select(Server).order_by(Server.created_at)).all())


# The port players actually reach (docker-compose publishes exactly this one).
PUBLIC_PORT = 25565
# Suggested range for game servers once a proxy exists: clearly internal —
# backends behind a proxy are reached via 127.0.0.1, not the LAN.
BACKEND_PORT_BASE = 25600


# NB: declared before GET /{server_id} so "suggest" isn't read as an id.
@router.get("/suggest", response_model=ServerSuggestRead)
def suggest_defaults(
    kind: str = "game", session: Session = Depends(get_session)
) -> ServerSuggestRead:
    """First free name/port for the create form (mirrors _check_conflicts:
    names compared case/whitespace-insensitively).

    Port policy assumes a proxy sits in FRONT of game servers:
    - proxies claim the public port (25565 up), ignoring game servers that
      may be configured on it — linking moves those backends off it;
    - game servers never get a proxy's port suggested, and once any proxy
      exists they're suggested clearly-internal ports (25600 up)."""
    servers = session.exec(select(Server)).all()
    taken_names = {s.name.strip().lower() for s in servers}
    base = "New proxy" if kind == "proxy" else "New server"
    name, n = base, 2
    while name.lower() in taken_names:
        name = f"{base} {n}"
        n += 1
    proxy_ports = {s.port for s in servers if is_proxy_type(s.type)}
    if kind == "proxy":
        taken_ports = proxy_ports
        port = PUBLIC_PORT
    else:
        taken_ports = {s.port for s in servers}
        port = BACKEND_PORT_BASE if proxy_ports else PUBLIC_PORT
    while port in taken_ports:
        port += 1
    memory_key = (
        "default_proxy_memory_mb" if kind == "proxy" else "default_memory_mb"
    )
    return ServerSuggestRead(
        name=name,
        port=port,
        memory_mb=app_settings.get_int(session, memory_key),
    )


def _check_conflicts(
    session: Session, *, name: str | None, exclude_id: str | None = None
) -> None:
    """409 when another server already uses this name (case-insensitive).

    Ports are deliberately *not* checked: several servers may be configured on
    the same port as long as they don't run at once. The collision that matters
    — two *running* servers on one port — is caught by the start guard in
    ``servers/manager.py``. ``_free_port`` still suggests an unused one."""
    if name is None:
        return
    for other in session.exec(select(Server)).all():
        if other.id == exclude_id:
            continue
        if other.name.strip().lower() == name.strip().lower():
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f'A server named "{other.name}" already exists',
            )


@router.post("", response_model=ServerRead, status_code=status.HTTP_201_CREATED)
def create_server(
    payload: ServerCreate,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
) -> Server:
    _check_conflicts(session, name=payload.name)
    server = Server(
        name=payload.name,
        type=payload.type.value,
        mc_version=payload.mc_version,
        loader_version=payload.loader_version,
        port=payload.port,
        memory_mb=payload.memory_mb,
        seed=payload.seed,
        whitelist=payload.whitelist,
        status=ServerStatus.installing.value,
    )
    if is_proxy_type(server.type):
        server.stop_command = "shutdown"  # Velocity's console command
    session.add(server)
    session.commit()
    session.refresh(server)
    # Download jar + provision Java after the response is sent; the client polls
    # the progress endpoint / re-reads the record for status.
    background_tasks.add_task(install_server, server.id)
    return server


def _free_name(session: Session, base: str) -> str:
    taken = {s.name.strip().lower() for s in session.exec(select(Server)).all()}
    if base.strip().lower() not in taken:
        return base
    n = 2
    while f"{base} {n}".lower() in taken:
        n += 1
    return f"{base} {n}"


def _free_port(session: Session) -> int:
    taken = {s.port for s in session.exec(select(Server)).all()}
    port = 25565
    while port in taken:
        port += 1
    return port


def _copy_server_tree(
    src: Path, dst: Path, *, include_world: bool, level_name: str
) -> None:
    """Copy a server directory to a new one. Backups live outside the server
    dir, so nothing to exclude there; the world is skipped when
    ``include_world`` is false (a fresh world generates on first start)."""

    def ignore(dirpath: str, names: list[str]) -> set[str]:
        skip: set[str] = set()
        if not include_world and Path(dirpath) == src and level_name in names:
            skip.add(level_name)
        return skip

    shutil.copytree(src, dst, ignore=ignore)


@router.post("/{server_id}/clone", response_model=ServerRead, status_code=status.HTTP_201_CREATED)
async def clone_server(
    server_id: str,
    payload: ServerCloneRequest,
    session: Session = Depends(get_session),
) -> Server:
    """Duplicate a (stopped, installed) server — its jar, mods, config and
    optionally its world — into a new server with a fresh name/port. The Java
    runtime is shared, so only the server directory is copied."""
    source = session.get(Server, server_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    if not source.path:
        raise HTTPException(status.HTTP_409_CONFLICT, "Server is not installed yet")
    if manager.is_running(server_id):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Stop the server before cloning it"
        )
    source_name = source.name

    name = (payload.name or "").strip() or _free_name(session, f"{source.name} copy")
    port = payload.port or _free_port(session)
    _check_conflicts(session, name=name)

    level_name = props.read_properties(Path(source.path)).get("level-name") or "world"
    clone = Server(
        name=name,
        type=source.type,
        mc_version=source.mc_version,
        loader_version=source.loader_version,
        java_major=source.java_major,
        java_path=source.java_path,
        server_jar=source.server_jar,
        port=port,
        memory_mb=source.memory_mb,
        jvm_args=source.jvm_args,
        crash_restart=source.crash_restart,
        stop_command=source.stop_command,
        shutdown_timeout=source.shutdown_timeout,
        backup_excluded=source.backup_excluded,
        backup_max=source.backup_max,
        backup_compress=source.backup_compress,
        backup_stop_server=source.backup_stop_server,
        backup_skip_unchanged=source.backup_skip_unchanged,
        # A clone never inherits auto-start — avoids a surprise double-launch.
        auto_start=False,
        status=ServerStatus.stopped.value,
    )
    dst = (get_settings().servers_dir / clone.id).resolve()
    await asyncio.to_thread(
        _copy_server_tree,
        Path(source.path), dst, include_world=payload.include_world, level_name=level_name,
    )
    clone.path = str(dst)

    # New port must be what the process actually binds.
    file_props = props.read_properties(dst)
    file_props["server-port"] = str(port)
    # The management secret and port are per server: the clone's first start
    # generates its own instead of sharing the source's credential.
    file_props.pop("management-server-secret", None)
    file_props.pop("management-server-port", None)
    props.write_properties(dst, file_props)

    session.add(clone)
    session.commit()
    session.refresh(clone)

    # Give the clone independent content rows: regenerate manifest item ids
    # (they're the ContentItem primary keys — reusing the source's would collide)
    # then mirror them for the new server.
    items = content_manager.read_manifest(dst)
    if items:
        for item in items:
            item["id"] = uuid.uuid4().hex
        content_manager.write_manifest(dst, items)
        content_manager._sync_rows(session, clone.id, items)

    # The clone's timeline starts with its origin; the source records nothing.
    events.record(clone.id, "server_cloned", f"Cloned from {source_name}", touches_files=True)
    return clone


@router.get("/{server_id}", response_model=ServerDetailRead)
def get_server(
    server_id: str, session: Session = Depends(get_session)
) -> ServerDetailRead:
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    return _detail(server)


@router.post("/{server_id}/action/{action}", response_model=ServerDetailRead)
async def server_action(
    server_id: str, action: str, session: Session = Depends(get_session)
) -> ServerDetailRead:
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    if action not in _ACTIONS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown action: {action}")
    try:
        if action == "start":
            # A user-initiated start wipes crash history so a server that
            # exhausted its auto-restart attempts gets a fresh set.
            manager.reset_crash_count(server_id)
        await getattr(manager, action)(server_id)
    except ManagerError as exc:
        raise HTTPException(exc.status_code, str(exc))
    session.refresh(server)
    return _detail(server)


@router.post("/{server_id}/eula", response_model=ServerDetailRead)
def accept_eula(
    server_id: str, session: Session = Depends(get_session)
) -> ServerDetailRead:
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    if not server.path:
        raise HTTPException(status.HTTP_409_CONFLICT, "Server is not installed yet")
    already = eula_accepted(Path(server.path))
    set_eula(Path(server.path), True)
    if not already:
        events.record(server_id, "eula_accepted", "EULA accepted", touches_files=True)
    return _detail(server)


@router.get("/{server_id}/progress", response_model=InstallProgressRead)
def server_progress(
    server_id: str, session: Session = Depends(get_session)
) -> InstallProgressRead:
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    progress = get_progress(server_id)
    if progress is not None:
        return InstallProgressRead(**progress.__dict__)
    # No in-memory progress (e.g. after a restart): derive from the record.
    done = server.status != ServerStatus.installing.value
    failed = server.status == ServerStatus.install_failed.value
    return InstallProgressRead(
        server_id=server_id,
        step=server.status,
        message="Install failed" if failed else ("Ready" if done else "Installing…"),
        done=done,
        error="Install failed" if failed else None,
    )


# Names of the settings fields as the timeline shows them (never the values).
_SETTING_LABELS = {
    "name": "name",
    "port": "port",
    "memory_mb": "memory",
    "jvm_args": "JVM arguments",
    "auto_start": "auto-start",
    "auto_start_delay": "auto-start delay",
    "crash_restart": "crash restart",
    "stop_command": "stop command",
    "shutdown_timeout": "shutdown timeout",
    "log_retention_days": "log retention",
    "backup_excluded": "backup exclusions",
    "backup_max": "backups kept",
    "backup_compress": "backup compression",
    "backup_stop_server": "stop for backup",
    "backup_skip_unchanged": "skip unchanged backups",
}


@router.patch("/{server_id}", response_model=ServerDetailRead)
async def update_server_settings(
    server_id: str,
    payload: ServerSettingsUpdate,
    session: Session = Depends(get_session),
) -> ServerDetailRead:
    """Update Lectern-owned settings (JSON-merge semantics: only fields present
    in the request are applied). Memory/JVM changes take effect at the next
    start; a port change is also written into ``server.properties`` because
    that file — not the DB column — is what the Minecraft process reads. That
    write waits its turn behind a properties PATCH of the same server (see
    ``properties.edit_lock``)."""
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")

    updates = payload.model_dump(exclude_unset=True)
    _check_conflicts(session, name=updates.get("name"), exclude_id=server_id)
    # Before anything is applied: the fields whose value really changes.
    changed = [key for key, value in updates.items() if getattr(server, key) != value]
    installed = bool(server.path)

    if "port" in updates and server.path:
        server_dir = Path(server.path)
        if is_proxy_type(server.type):
            with contextlib.suppress(velocity.VelocityConfigError):
                velocity.set_bind_port(server_dir, updates["port"])
        else:
            # The lock may wait on a properties PATCH's live calls: do not pin
            # a pooled connection meanwhile.
            session.close()
            await props.edit_properties(server_dir, {"server-port": str(updates["port"])})

    for key, value in updates.items():
        setattr(server, key, value)
    session.add(server)
    session.commit()
    session.refresh(server)
    if changed:
        labels = ", ".join(_SETTING_LABELS.get(key, key) for key in changed)
        events.record(
            server_id,
            "settings_changed",
            f"{backup_skip.SETTINGS_PREFIX}{labels}",
            # Only the port reaches the server directory (server.properties
            # or velocity.toml); every other field lives on Lectern's record.
            touches_files="port" in changed and installed,
        )
    return _detail(server)


@router.get("/{server_id}/version/preview", response_model=MigrationReportRead)
async def preview_version_change(
    server_id: str,
    mc_version: str,
    session: Session = Depends(get_session),
) -> MigrationReportRead:
    """Dry-run compatibility check for a version change: classify every
    installed item against ``mc_version`` (compatible build exists / would be
    disabled / regenerated / kept) without changing anything. The UI calls
    this as soon as a target version is selected."""
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    try:
        report = await version_change_mod.preview_migration(server, mc_version)
    except version_change_mod.VersionChangeError as exc:
        raise HTTPException(exc.status_code, str(exc))
    return MigrationReportRead(**report.__dict__)


@router.post("/{server_id}/version", response_model=VersionChangeRead)
async def change_server_version(
    server_id: str,
    payload: VersionChangeRequest,
    session: Session = Depends(get_session),
) -> VersionChangeRead:
    """Re-provision a (stopped) server onto a new Minecraft version and migrate
    its content. Optionally backs up first; refuses a downgrade without the
    explicit override. Returns the updated server + a migration report."""
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    old_mc, old_loader = server.mc_version, server.loader_version
    probe = events.WriteProbe()
    try:
        with events.partial_failure(
            server_id, "Version change", probe,
            shown=(version_change_mod.VersionChangeError, ValueError),
        ):
            report = await version_change_mod.change_version(
                session,
                server,
                mc_version=payload.mc_version,
                loader_version=payload.loader_version,
                allow_downgrade=payload.allow_downgrade,
                backup_first=payload.backup_first,
                probe=probe,
            )
    except version_change_mod.VersionChangeError as exc:
        raise HTTPException(exc.status_code, str(exc))
    except ValueError as exc:  # jar/loader resolution failed
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))
    session.refresh(server)
    if server.mc_version == old_mc:
        message = (
            f"Loader updated on {old_mc}: {old_loader or 'none'} → "
            f"{server.loader_version or 'none'}"
        )
    else:
        message = f"Version changed: {old_mc} → {server.mc_version}"
    events.record(server_id, "version_changed", message, touches_files=True)
    return VersionChangeRead(
        server=_detail(server),
        report=MigrationReportRead(**report.__dict__),
    )


@router.post("/{server_id}/world", response_model=WorldImportRead)
async def import_world(
    server_id: str,
    file: UploadFile | None = File(default=None),
    url: str | None = Form(default=None),
    exclude: str | None = Form(default=None),
    session: Session = Depends(get_session),
) -> WorldImportRead:
    """Import an existing world into a (stopped, installed) server from an
    uploaded ``.zip`` or a download URL — used by the create wizard so a new
    server can start on an existing map. Replaces the server's current world.

    ``exclude`` is a comma-separated list of glob patterns matched against each
    world-relative path; matching files are skipped. Absent/empty means import
    everything — the create wizard supplies the Distant-Horizons default itself,
    so clearing its field genuinely imports the whole archive (an empty
    multipart field is indistinguishable from an absent one at this layer)."""
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    if not server.path:
        raise HTTPException(status.HTTP_409_CONFLICT, "Server is still installing")
    if manager.is_running(server_id):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Stop the server before importing a world"
        )
    if file is None and not (url or "").strip():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Provide a world .zip file or a URL"
        )

    # Always an explicit list (never None): absent/empty → import everything.
    # The DH default is applied client-side, so a cleared field means "all".
    patterns = [p.strip() for p in (exclude or "").split(",") if p.strip()]
    level_name = props.read_properties(Path(server.path)).get("level-name") or "world"
    max_mb = app_settings.get_int(session, "max_world_upload_mb")
    max_bytes = max_mb * 1024**2
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tf:
        tmp = Path(tf.name)
    try:
        if file is not None:
            received = 0
            # Async file I/O: a multi-hundred-MB upload written with blocking
            # writes would stall the event loop (console WebSockets included)
            # on every chunk.
            async with await anyio.open_file(tmp, "wb") as out:
                while chunk := await file.read(1 << 20):
                    received += len(chunk)
                    if received > max_bytes:
                        raise HTTPException(
                            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            f"World archive exceeds the {max_mb} MB limit",
                        )
                    await out.write(chunk)
        else:
            await download_file(url, tmp)  # type: ignore[arg-type]
        written, skipped = await asyncio.to_thread(
            world_import.extract_world,
            tmp, Path(server.path), level_name=level_name, exclude=patterns,
        )
    except world_import.WorldImportError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    finally:
        tmp.unlink(missing_ok=True)
    events.record(
        server_id,
        "world_imported",
        f"World imported ({written} files, {skipped} skipped)",
        touches_files=True,
    )
    return WorldImportRead(server=_detail(server), written=written, skipped=skipped)


@router.get("/{server_id}/properties", response_model=PropertiesRead)
def get_properties(
    server_id: str, session: Session = Depends(get_session)
) -> PropertiesRead:
    """Current ``server.properties`` plus the typed definitions map the UI
    renders widgets from. 409 until the install pipeline has created the
    server directory."""
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    if not server.path:
        raise HTTPException(status.HTTP_409_CONFLICT, "Server is not installed yet")
    return PropertiesRead(
        properties=props.read_properties(Path(server.path)),
        definitions=props.definitions_payload(
            include_managed=msmp.manages(server.type, server.mc_version)
        ),
    )


class _LiveOutcome(NamedTuple):
    """What ``_apply_live_settings`` did: the keys the server confirmed, and
    the one whose set timed out without a read-back confirming it (the loop
    stops there, so later live keys go to the file)."""

    applied: list[str]
    unconfirmed: str | None


async def _apply_live_settings(server: Server, normalized: dict[str, str | None]) -> _LiveOutcome:
    """Apply the live keys of a validated update through the running server's
    management client, in request order. A key counts only when the server
    answers with the value sent: a different answer (a hardcore world keeps
    ``hard``) means the server refused it, so the key is left to the file
    write like a failed call. No client, or a server not fully up: nothing is
    applied.

    A set that times out may still run on the server. The current value is
    then read back: the server handles management calls in order, so that
    answer comes after the set ran. Read back as sent, the key counts as
    applied; anything else (no answer, another value) leaves the outcome
    unknown: the key is returned as ``unconfirmed`` and no further set is
    tried on a server that slow."""
    if server.status != ServerStatus.running.value:
        return _LiveOutcome([], None)
    proc = manager.get_process(server.id)
    client = proc.msmp if proc is not None else None
    if client is None or not client.connected:
        return _LiveOutcome([], None)
    applied: list[str] = []
    for key, text in normalized.items():
        if text is None or key not in props.LIVE_SETTINGS:
            continue
        value = props.live_value(key, text)
        try:
            result = await client.call(msmp.setting_method(key), [value], timeout=_SET_TIMEOUT)
        except msmp.MsmpTimeout:
            if not await _read_back_setting(client, key, value):
                return _LiveOutcome(applied, key)
            result = value
        except msmp.MsmpError as exc:
            log.info("msmp set of %s failed (%s), writing the file", key, exc)
            continue
        if result != value:
            log.info(
                "msmp set of %s to %r: the server kept %r, writing the file", key, value, result
            )
            continue
        applied.append(key)
    return _LiveOutcome(applied, None)


async def _read_back_setting(client: msmp.MsmpClient, key: str, value: object) -> bool:
    """After a set timed out: whether the server's current value for ``key``,
    read once the set has run, is the value sent (see _apply_live_settings)."""
    try:
        current = await client.call(
            msmp.setting_get_method(key), [], timeout=_SETTING_READ_BACK_TIMEOUT
        )
    except msmp.MsmpError as exc:
        log.info("msmp read-back of %s failed (%s)", key, exc)
        return False
    if current != value:
        log.info("msmp read-back of %s: %r, not the %r sent", key, current, value)
        return False
    return True


def _unconfirmed_detail(key: str, applied: list[str], saved: list[str]) -> str:
    """The 504 for a live set nobody can confirm. The file has already been
    written with the rest; a late set would still make the server rewrite it
    from its startup copy, which Lectern cannot undo after answering."""
    parts = [f"The server did not confirm the {key} change in time and may still apply it."]
    if applied:
        parts.append(f"{', '.join(applied)} applied live.")
    if saved:
        parts.append(f"{', '.join(saved)} saved to server.properties for the next start.")
    parts.append(
        f"If the server applies {key} late, it rewrites server.properties from its startup "
        "copy, which can revert changes saved while it runs: reload and check before "
        "saving again."
    )
    return " ".join(parts)


_PROPERTIES_NAMED = 20


def _properties_message(keys: list[str]) -> str:
    named = ", ".join(keys[:_PROPERTIES_NAMED])
    rest = len(keys) - _PROPERTIES_NAMED
    return f"Properties changed: {named}" + (f" and {rest} more" if rest > 0 else "")


@router.patch("/{server_id}/properties", response_model=PropertiesRead)
async def patch_properties(
    server_id: str,
    updates: dict[str, str | int | bool | None],
    session: Session = Depends(get_session),
) -> PropertiesRead:
    """Merge ``updates`` into ``server.properties``.

    Values are validated against the typed definitions (bad enum/int/bool →
    422 listing every offending key, nothing applied); ``null`` removes a key;
    unknown keys are stored as free-form strings. ``server-port`` is mirrored
    to the record's ``port`` column so the UI shows the truth. On servers
    Lectern runs the management server for (1.21.9+, not proxies) the
    management-server keys are Lectern's own (written at every start) and
    answer 422; elsewhere they are ordinary keys.

    While the server is running with a connected management client, the keys
    in ``properties.LIVE_SETTINGS`` apply at once through
    ``minecraft:serversettings/<name>/set`` and come back in ``applied_live``;
    the server rewrites the file itself for those. Every other key (and a live
    key whose call fails, or that the server answers with another value) is
    written to the file and applies at next start. The server's rewrite comes
    from its startup copy of the file, so whatever Lectern wrote while it ran
    is written again on top of it. A set the server neither answers nor
    confirms on read-back answers 504 after that write, naming what applied
    and what was saved (see ``_apply_live_settings``)."""
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    if not server.path:
        raise HTTPException(status.HTTP_409_CONFLICT, "Server is not installed yet")

    server_dir = Path(server.path)
    managed = msmp.manages(server.type, server.mc_version)
    errors: list[str] = []
    normalized: dict[str, str | None] = {}
    for key, value in updates.items():
        if managed and key in props.MANAGED_KEYS:
            errors.append(f"{key} is managed by Lectern")
            continue
        if value is None:
            normalized[key] = None
            continue
        try:
            normalized[key] = props.normalize_value(key, value)
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "; ".join(errors))

    # Refuse a server.properties symlinked out of the server dir (400) before
    # anything is applied, live or not.
    props.properties_file(server_dir)
    # The lock and the live calls wait: do not pin a pooled connection.
    session.close()
    unconfirmed_error: HTTPException | None = None
    # Every server.properties writer takes this lock: the merge below is
    # built from a read made before the live calls.
    async with props.edit_lock(server_dir):
        before = props.read_properties(server_dir)
        applied_live, unconfirmed = await _apply_live_settings(server, normalized)
        # Keys the server has had a say in: their value is whatever it wrote.
        settled = [*applied_live, *([unconfirmed] if unconfirmed else [])]
        file_props = props.read_properties(server_dir) if settled else before

        # Start from the file as it was: a live set rewrites the file from the
        # server's startup copy, which would drop edits Lectern made since.
        # The settled keys are whatever the server wrote for them; Lectern
        # never writes a value of its own for those. This runs even when a set
        # went unconfirmed, so the sets that did apply cannot cost earlier edits.
        merged = dict(before)
        for key in settled:
            if key in file_props:
                merged[key] = file_props[key]
            else:
                merged.pop(key, None)
        saved: list[str] = []
        for key, text in normalized.items():
            if key in settled:
                continue
            saved.append(key)
            if text is None:
                merged.pop(key, None)
            else:
                merged[key] = text
        if not settled or merged != file_props:
            props.write_properties(server_dir, merged)
            file_props = merged
        if unconfirmed is not None:
            unconfirmed_error = HTTPException(
                status.HTTP_504_GATEWAY_TIMEOUT,
                _unconfirmed_detail(unconfirmed, applied_live, saved),
            )

    # Keep the record's port column in sync with the file (the file wins),
    # also before a 504: the file has been written by then.
    new_port = file_props.get("server-port")
    if new_port is not None and new_port.isdigit() and int(new_port) != server.port:
        server.port = int(new_port)
        session.add(server)
        session.commit()
    # Recorded before a 504 too: the file has been written by then. Keys
    # only: a value (rcon.password, the management secret) never enters it.
    changed = sorted(key for key in normalized if before.get(key) != file_props.get(key))
    if changed:
        events.record(
            server_id, "properties_changed", _properties_message(changed), touches_files=True
        )
    if unconfirmed_error is not None:
        raise unconfirmed_error

    return PropertiesRead(
        properties=file_props,
        definitions=props.definitions_payload(),
        applied_live=applied_live,
    )


@router.get("/{server_id}/stats", response_model=ServerStatsRead)
async def server_stats(
    server_id: str, session: Session = Depends(get_session)
) -> ServerStatsRead:
    """Point-in-time stats snapshot (frontend polls this; no background loop).

    Resource usage comes from psutil on the live process; player counts/MOTD
    from a Server List Ping to localhost on the *effective* port — read from
    ``server.properties``, not the DB column, since that's what the process
    actually bound (see docs/explanation/crafty-4.md)."""
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")

    proc = manager.get_process(server_id)
    if proc is None or proc.pid is None:
        return ServerStatsRead(running=False)

    usage = stats_mod.resource_usage(proc.pid)

    # Effective port: the file wins over the DB column.
    port = server.port
    if server.path:
        file_port = props.read_properties(Path(server.path)).get("server-port")
        if file_port is not None and file_port.isdigit():
            port = int(file_port)

    ping = await stats_mod.server_list_ping("127.0.0.1", port)

    return ServerStatsRead(
        running=True,
        pid=proc.pid,
        uptime_seconds=(
            int(time.time() - proc.started_at) if proc.started_at else None
        ),
        cpu_percent=usage.cpu_percent if usage else None,
        memory_mb=usage.memory_mb if usage else None,
        ping=PingRead(**ping.__dict__) if ping else None,
    )


@router.get("/{server_id}/stats/history", response_model=list[StatSampleRead])
def server_stats_history(
    server_id: str,
    minutes: int = 60,
    session: Session = Depends(get_session),
) -> list[ServerStat]:
    """Persisted resource samples over the last ``minutes`` (oldest→newest),
    for CPU/memory/player graphs. Sampled on a timer while the server runs."""
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    window = max(1, min(minutes, 1440))
    cutoff = datetime.now(UTC) - timedelta(minutes=window)
    return list(
        session.exec(
            select(ServerStat)
            .where(ServerStat.server_id == server_id, ServerStat.created_at >= cutoff)
            .order_by(ServerStat.created_at)
        ).all()
    )


@router.get("/{server_id}/size", response_model=ServerSizeRead)
def server_size(
    server_id: str, session: Session = Depends(get_session)
) -> ServerSizeRead:
    """On-disk world + server size (computed off-request by the sampler and
    cached). Empty fields until the first measurement lands."""
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    info = stats_sampler.size_of(server_id)
    if info is None:
        return ServerSizeRead()
    return ServerSizeRead(
        world_bytes=info.world_bytes,
        server_bytes=info.server_bytes,
        computed_at=info.computed_at,
    )


@router.delete("/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_server(
    server_id: str, session: Session = Depends(get_session)
) -> None:
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    # Stop a running process before removing its files.
    if manager.is_running(server_id):
        with contextlib.suppress(ManagerError):
            await manager.kill(server_id)
    # server.path is only set once install completes, so also remove the
    # canonical directory — covers deleting a server mid-install.
    if server.path:
        shutil.rmtree(Path(server.path), ignore_errors=True)
    shutil.rmtree(get_settings().servers_dir / server_id, ignore_errors=True)
    session.delete(server)
    session.commit()
    # Batched deletes and commits: off the event loop, like the sweep.
    await asyncio.to_thread(events.delete_for_server, server_id)


@console_router.websocket("/ws/servers/{server_id}/console")
async def console_ws(
    websocket: WebSocket, server_id: str, session: Session = Depends(get_session)
) -> None:
    """Replay console history, stream live output, and forward inbound text as
    console commands to the server's stdin. Once the running server accepted
    a message, its non-empty text is recorded as ``console_command``, except
    the whitelist, op, deop, ban, pardon and kick lines, which are Changes
    (``servers/typed_commands.py``)."""
    await websocket.accept()
    server = session.get(Server, server_id)
    # Lines are Changes only on an installed game server (a proxy has no
    # player lists and no player events, user decision 10).
    server_dir = (
        Path(server.path)
        if server is not None and server.path and not is_proxy_type(server.type)
        else None
    )
    # Idle sockets must not pin a pooled SQLite connection.
    session.close()
    hub = manager.hub
    for line in hub.history(server_id):
        await websocket.send_text(line)

    queue = hub.subscribe(server_id)

    async def forward() -> None:
        while True:
            await websocket.send_text(await queue.get())

    forward_task = asyncio.create_task(forward())
    # One per message with list commands, each ending within the apply timeout
    # (typed_commands.APPLY_TIMEOUT).
    watchers = typed_commands.ListWatchers()
    try:
        while True:
            command = await websocket.receive_text()
            # Never raises: a failure leaves all of the text plain console text.
            typed = typed_commands.inspect(server_id, server_dir, command)
            try:
                await manager.send(server_id, command)
            except ManagerError:
                continue  # not running (or unknown): nothing sent, nothing recorded
            # Recorded as received; the clamp only bounds the stored copy.
            if typed.console_text.strip():
                events.record(server_id, "console_command", typed.console_text)
            typed_commands.record_kicks(server_id, typed)
            if server_dir is not None:
                watchers.watch(server_id, server_dir, typed, console_fallback=True)
    except WebSocketDisconnect:
        # A list change typed just before the close is still recorded.
        await watchers.drain()
    finally:
        forward_task.cancel()
        watchers.cancel()
        hub.unsubscribe(server_id, queue)


@console_router.websocket("/ws/status")
async def status_ws(websocket: WebSocket, session: Session = Depends(get_session)) -> None:
    """App-wide status feed: a ``snapshot`` of every server's status, then a
    ``status`` message per transition (see ``servers/status.set_status``).
    The client sends nothing; reading is only how the close is noticed."""
    await websocket.accept()
    # Subscribe BEFORE reading the snapshot so no transition falls in between.
    queue = status_hub.subscribe()
    try:
        rows = session.exec(select(Server)).all()
        servers = [{"server_id": s.id, "status": s.status} for s in rows]
        # Idle sockets must not pin a pooled SQLite connection.
        session.close()
        await websocket.send_json({"type": "snapshot", "servers": servers})

        async def forward() -> None:
            while True:
                await websocket.send_json({"type": "status", **(await queue.get())})

        forward_task = asyncio.create_task(forward())
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            forward_task.cancel()
    finally:
        status_hub.unsubscribe(queue)


@console_router.websocket("/ws/servers/{server_id}/install")
async def install_progress_ws(websocket: WebSocket, server_id: str) -> None:
    """Stream install progress: current snapshot (if an install is tracked),
    then live updates. Closes itself after a terminal event so short-lived
    clients don't need their own teardown logic. The client sends nothing;
    reading is only how the close is noticed, so a socket closed by the client
    or by the server shutting down ends the handler even while no install
    event arrives (uvicorn waits for every handler before the lifespan
    shutdown that stops the servers)."""
    await websocket.accept()
    # Subscribe BEFORE reading the snapshot so no update can fall in between
    # (a duplicate of the snapshot is harmless; a gap would be a stuck bar).
    queue = progress_hub.subscribe(server_id)
    try:
        current = get_progress(server_id)
        if current is not None:
            await websocket.send_json(asdict(current))
            if current.done or current.error:
                return

        async def forward() -> None:
            while True:
                event = await queue.get()
                await websocket.send_json(event)
                if event.get("done") or event.get("error"):
                    return

        async def until_closed() -> None:
            while (await websocket.receive())["type"] != "websocket.disconnect":
                pass

        tasks = {asyncio.create_task(forward()), asyncio.create_task(until_closed())}
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks)
        for task in done:
            task.result()
    except WebSocketDisconnect:
        pass
    finally:
        progress_hub.unsubscribe(server_id, queue)
