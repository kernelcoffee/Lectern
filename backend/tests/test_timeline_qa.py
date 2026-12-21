"""QA tests for the event timeline: cases of the expected-failure matrix the
dev and challenger suites leave open.

Rows are read back through the ``timeline`` fixture (``lectern.events``
writes to the test's in-memory engine); fakes stand at the process, provider
and protocol boundaries, never in place of the code under test.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import insert
from sqlmodel import Session, SQLModel, create_engine, select

from lectern import events
from lectern.models import Backup, Schedule, Server, ServerEvent, Setting
from lectern.servers import install
from lectern.servers import msmp as msmp_mod
from lectern.servers.manager import ServerManager, manager
from lectern.servers.properties import read_properties, write_properties
from tests import test_msmp as msmp_tests
from tests import test_timeline_hooks as hooks

PREFIX = hooks.PREFIX
_events = hooks._events
_installed = hooks._installed
_switch = hooks._switch

# Fixtures shared with the hooks and protocol suites (registered here by name).
clock = hooks.clock
modrinth_fake = hooks.modrinth_fake
provision_fake = hooks.provision_fake
fake_msmp = msmp_tests.fake_msmp


# --- switches: flipped through the API, no restart ---------------------------------


def test_switch_flipped_through_the_settings_api_applies_to_the_next_action(
    client, timeline, tmp_path, clock, monkeypatch
):
    """PATCH /api/settings changes what the very next action records; rows
    stored before the change stay."""
    sid = _installed(client, timeline, tmp_path / "srv")
    files = f"/api/servers/{sid}/files/content"
    sent: list[str] = []

    async def send(server_id, command):
        sent.append(command)

    monkeypatch.setattr(manager, "send", send)

    assert client.put(f"{files}?path=a.txt", json={"content": "a"}).status_code == 204
    clock.now += 61
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("list")

    off = {"timeline_record_changes": 0, "timeline_record_console": 0}
    assert client.patch("/api/settings", json=off).status_code == 200
    assert client.put(f"{files}?path=b.txt", json={"content": "b"}).status_code == 204
    clock.now += 61
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("say quiet")
    assert (tmp_path / "srv" / "b.txt").read_text() == "b"  # the action still happened
    assert _events(timeline, sid) == [
        ("files_changed", "Saved a.txt", True),
        ("console_command", "list", None),
    ]

    on = {"timeline_record_changes": 1, "timeline_record_console": 1}
    assert client.patch("/api/settings", json=on).status_code == 200
    assert client.put(f"{files}?path=c.txt", json={"content": "c"}).status_code == 204
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("say loud")
    assert sent == ["list", "say quiet", "say loud"]
    assert _events(timeline, sid) == [
        ("files_changed", "Saved a.txt", True),
        ("console_command", "list", None),
        ("files_changed", "Saved c.txt", True),
        ("console_command", "say loud", None),
    ]


def test_changes_switch_off_silences_install_clone_eula_schedules_and_backups(
    client, timeline, tmp_path, modrinth_fake
):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv, type_="fabric", mc="1.20.1", name="Origin")
    (srv / "server.properties").write_text("server-port=25565\n")
    with Session(timeline) as s:
        backup = Backup(server_id=sid, filename="srv-2026.zip")
        s.add(backup)
        s.commit()
        backup_id = backup.id
    _switch(timeline, "timeline_record_changes", 0)

    assert client.post(f"/api/servers/{sid}/content", json={"project_id": "SOD"}) \
        .status_code == 201
    clone = client.post(f"/api/servers/{sid}/clone", json={"name": "Copy"})
    assert clone.status_code == 201, clone.text
    assert client.post(f"/api/servers/{sid}/eula").status_code == 200
    assert client.post(f"/api/servers/{sid}/schedules",
                       json={"action": "restart", "cron": "0 4 * * *"}).status_code == 201
    assert client.delete(f"/api/servers/{sid}/backups/{backup_id}").status_code == 204

    assert (srv / "eula.txt").exists()  # every action took effect
    assert _events(timeline) == []


def test_changes_switch_off_silences_server_created(timeline, tmp_path, monkeypatch):
    from lectern.db import engine as app_engine
    from lectern.db import init_db

    init_db()
    _switch(timeline, "timeline_record_changes", 0)
    with Session(app_engine) as s:
        server = Server(name="quiet-create", type="vanilla", mc_version="1.21.4")
        s.add(server)
        s.commit()
        sid = server.id

    async def provision(server, *, mc_version, loader_version, emit=None):
        d = tmp_path / server.id
        d.mkdir(parents=True, exist_ok=True)
        server.path, server.server_jar, server.java_path = str(d), "server.jar", "/j"
        return d

    monkeypatch.setattr(install, "provision", provision)
    try:
        asyncio.run(install.install_server(sid))
        with Session(app_engine) as s:
            assert s.get(Server, sid).path  # the install finished
        assert _events(timeline, sid) == []
    finally:
        with Session(app_engine) as s:
            row = s.get(Server, sid)
            if row is not None:
                s.delete(row)
                s.commit()


def test_server_deleted_during_install_records_no_server_created(
    timeline, tmp_path, monkeypatch
):
    from lectern.db import engine as app_engine
    from lectern.db import init_db

    init_db()
    with Session(app_engine) as s:
        server = Server(name="gone-mid-install", type="vanilla", mc_version="1.21.4")
        s.add(server)
        s.commit()
        sid = server.id

    async def provision(server, *, mc_version, loader_version, emit=None):
        with Session(app_engine) as s:  # the user deletes the server meanwhile
            s.delete(s.get(Server, server.id))
            s.commit()
        d = tmp_path / server.id
        d.mkdir(parents=True, exist_ok=True)
        server.path, server.server_jar, server.java_path = str(d), "server.jar", "/j"
        return d

    monkeypatch.setattr(install, "provision", provision)
    asyncio.run(install.install_server(sid))
    assert [k for k, _, _ in _events(timeline, sid)] == []


# --- refused requests record nothing -------------------------------------------------


def test_world_import_on_a_running_server_records_nothing(
    client, timeline, tmp_path, monkeypatch
):
    sid = _installed(client, timeline, tmp_path / "srv")
    monkeypatch.setattr(manager, "is_running", lambda server_id: True)
    good = hooks._zip({"Map/level.dat": b"L"})
    resp = client.post(f"/api/servers/{sid}/world",
                       files={"file": ("w.zip", good, "application/zip")})
    assert resp.status_code == 409
    assert _events(timeline, sid) == []


def test_unzip_of_an_archive_too_large_records_nothing(client, timeline, tmp_path, monkeypatch):
    from lectern.servers import files as server_files

    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "big.zip").write_bytes(hooks._zip({"a.txt": b"a" * 100}))
    monkeypatch.setattr(server_files, "UNZIP_MAX", 10)
    resp = client.post(f"/api/servers/{sid}/files/unzip", json={"path": "big.zip"})
    assert resp.status_code == 413
    assert not (srv / "a.txt").exists()
    assert _events(timeline, sid) == []


def test_install_of_an_unknown_project_records_nothing(
    client, timeline, tmp_path, modrinth_fake
):
    sid = _installed(client, timeline, tmp_path / "srv", type_="fabric", mc="1.20.1")
    resp = client.post(f"/api/servers/{sid}/content", json={"project_id": "NO-SUCH"})
    assert resp.status_code == 400
    assert _events(timeline, sid) == []


# --- proxy links -------------------------------------------------------------------------


def test_proxy_link_adding_a_backend_records_nothing_on_the_one_already_linked(
    client, timeline, tmp_path
):
    proxy, world = hooks._velocity_pair(client, timeline, tmp_path)
    other_dir = tmp_path / "other"
    other = _installed(client, timeline, other_dir, name="Other", port=25602)
    (other_dir / "server.properties").write_text("online-mode=true\nserver-port=25602\n")
    url = f"/api/servers/{proxy}/proxy"

    assert client.put(url, json={"server_ids": [world]}).status_code == 200
    assert client.put(url, json={"server_ids": [world, other]}).status_code == 200
    assert client.put(url, json={"server_ids": [world, other]}).status_code == 200  # again

    assert _events(timeline, proxy) == [
        ("proxy_linked", "Proxy links: World", True),
        ("proxy_linked", "Proxy links: World, Other", True),
    ]
    assert _events(timeline, world) == [("proxy_linked", "Linked to proxy Gate", True)]
    assert _events(timeline, other) == [("proxy_linked", "Linked to proxy Gate", True)]


def test_proxy_reordering_its_backends_records_only_on_the_proxy(client, timeline, tmp_path):
    proxy, world = hooks._velocity_pair(client, timeline, tmp_path)
    other_dir = tmp_path / "other"
    other = _installed(client, timeline, other_dir, name="Other", port=25602)
    (other_dir / "server.properties").write_text("online-mode=true\nserver-port=25602\n")
    url = f"/api/servers/{proxy}/proxy"
    assert client.put(url, json={"server_ids": [world, other]}).status_code == 200
    assert client.put(url, json={"server_ids": [other, world]}).status_code == 200
    assert [m for _, m, _ in _events(timeline, proxy)] == [
        "Proxy links: World, Other",
        "Proxy links: Other, World",
    ]
    assert len(_events(timeline, world)) == 1
    assert len(_events(timeline, other)) == 1


# --- version change with a backup first ------------------------------------------------


def test_version_change_with_backup_first_records_the_backup_and_one_version_change(
    client, timeline, tmp_path, provision_fake
):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv, type_="fabric", mc="1.20.1")
    (srv / "world").mkdir()
    (srv / "world" / "level.dat").write_bytes(b"x")
    resp = client.post(f"/api/servers/{sid}/version",
                       json={"mc_version": "1.21", "backup_first": True})
    assert resp.status_code == 200, resp.text
    with Session(timeline) as s:
        rows = s.exec(
            select(ServerEvent).where(ServerEvent.server_id == sid).order_by(ServerEvent.id)
        ).all()
        got = [(r.kind, r.category) for r in rows]
        version_rows = [(r.message, r.touches_files) for r in rows if r.kind == "version_changed"]
    assert got == [("backup_created", "backups"), ("version_changed", "changes")]
    assert version_rows == [("Version changed: 1.20.1 → 1.21", True)]


# --- properties: 504 after the file write --------------------------------------------


async def test_properties_504_after_the_file_write_records_the_keys_written(
    fake_msmp, timeline, tmp_path, monkeypatch
):
    """The live set of motd is never confirmed (504), but pvp was saved to
    server.properties before the 504: the change of pvp is recorded, the
    unconfirmed motd (still the old value on disk) is not, and no value."""
    from lectern.api import servers as api

    write_properties(tmp_path, {"motd": "old-motd-value", "pvp": "true"})
    sid, proc, _sent = await msmp_tests._running_env(fake_msmp, timeline, tmp_path, monkeypatch)
    fake_msmp.props = read_properties(tmp_path)
    try:
        fake_msmp.delays[msmp_mod.setting_method("motd")] = 0.4
        monkeypatch.setattr(api, "_SET_TIMEOUT", 0.05)
        monkeypatch.setattr(api, "_SETTING_READ_BACK_TIMEOUT", 0.1)
        with Session(timeline) as session, pytest.raises(HTTPException) as refused:
            await api.patch_properties(sid, {"motd": "new-motd-value", "pvp": False}, session)
        assert refused.value.status_code == 504
        assert read_properties(tmp_path)["pvp"] == "false"
        assert _events(timeline, sid) == [
            ("properties_changed", "Properties changed: pvp", True)
        ]
        stored = hooks._all_columns(timeline)
        assert "old-motd-value" not in stored and "new-motd-value" not in stored
        assert await msmp_tests._wait_for(
            lambda: fake_msmp.settings.get("motd") == "new-motd-value"
        )
    finally:
        await proc.msmp.close()


# --- player lists through the management protocol --------------------------------------


async def test_list_changes_through_the_protocol_record_one_change_each(
    fake_msmp, timeline, tmp_path, monkeypatch
):
    from lectern.api.players import add_to_list
    from lectern.models import PlayerListAddRequest

    sid, proc, sent = await msmp_tests._running_env(fake_msmp, timeline, tmp_path, monkeypatch)
    try:
        with Session(timeline) as session:
            await add_to_list(
                sid, "whitelist", PlayerListAddRequest(uuid=msmp_tests.NOTCH), session
            )
        with Session(timeline) as session:
            await add_to_list(
                sid, "banned",
                PlayerListAddRequest(uuid=msmp_tests.JEB, reason=" griefing\nspawn "),
                session,
            )
        with Session(timeline) as session:  # already whitelisted: nothing changes
            await add_to_list(
                sid, "whitelist", PlayerListAddRequest(uuid=msmp_tests.NOTCH), session
            )
        assert sent == []  # the protocol carried them, not the console
        assert _events(timeline, sid) == [
            ("playerlist_changed", "Whitelisted Notch", True),
            ("playerlist_changed", "Banned jeb_: griefing spawn", True),
        ]
    finally:
        await proc.msmp.close()


# --- schedule runs ------------------------------------------------------------------------


def test_successful_backup_run_records_schedule_ran_and_the_backup(timeline, monkeypatch):
    from lectern import backups
    from lectern.scheduler import scheduler_service

    sid, schedule_id = hooks._schedule_row(action="backup")

    async def create_backup(session, server, *, trigger="manual", **kwargs):
        events.record(server.id, "backup_created", "srv.zip")

    monkeypatch.setattr(backups, "create_backup", create_backup)
    try:
        asyncio.run(scheduler_service._fire(schedule_id))
    finally:
        hooks._drop_schedule_rows(sid)
    assert _events(timeline, sid) == [
        ("backup_created", "srv.zip", None),
        ("schedule_ran", "Backup", None),
    ]


def test_disabled_or_deleted_schedule_firing_records_nothing(timeline, monkeypatch):
    from lectern.db import engine as app_engine
    from lectern.scheduler import scheduler_service

    sid, schedule_id = hooks._schedule_row(action="command", command="say hi", enabled=False)
    sent: list[str] = []

    async def send(server_id, command):
        sent.append(command)

    monkeypatch.setattr(manager, "send", send)
    try:
        asyncio.run(scheduler_service._fire(schedule_id))  # disabled
        with Session(app_engine) as s:
            s.delete(s.get(Schedule, schedule_id))
            s.commit()
        asyncio.run(scheduler_service._fire(schedule_id))  # deleted
    finally:
        hooks._drop_schedule_rows(sid)
    assert sent == []
    assert _events(timeline, sid) == []


# --- players: stop, crash, superseded --------------------------------------------------


async def _two_players_online(sid: str) -> tuple[ServerManager, object]:
    m = ServerManager()
    proc = hooks._player_proc(sid, m)
    m._procs[sid] = proc
    for name in ("Steve", "Alex"):
        await proc._handle_line(
            f"{PREFIX}{name}[/192.0.2.7:1] logged in with entity id 1 at (0, 0, 0)"
        )
        await proc._handle_line(f"{PREFIX}{name} joined the game")
    return m, proc


async def test_graceful_stop_records_both_leaves_then_stopped(timeline):
    m, proc = await _two_players_online("gs1")
    await proc._handle_line(f"{PREFIX}Steve lost connection: Server closed")
    await proc._handle_line(f"{PREFIX}Steve left the game")
    await proc._handle_line(f"{PREFIX}Alex lost connection: Server closed")
    await proc._handle_line(f"{PREFIX}Alex left the game")
    await m._on_state("gs1", "stopped", source=proc)
    assert [(k, msg) for k, msg, _ in _events(timeline, "gs1")] == [
        ("player_joined", "Steve"),
        ("player_joined", "Alex"),
        ("player_left", "Steve"),
        ("player_left", "Alex"),
        ("stopped", ""),
    ]


async def test_crash_with_players_online_records_no_player_left(timeline):
    m, proc = await _two_players_online("cr1")
    await m._on_state("cr1", "crashed", "exit code 137", source=proc)
    # A line the dead run's pump still delivers after the crash was handled.
    await proc._handle_line(f"{PREFIX}Steve left the game")
    assert [(k, msg) for k, msg, _ in _events(timeline, "cr1")] == [
        ("player_joined", "Steve"),
        ("player_joined", "Alex"),
        ("crashed", "exit code 137"),
    ]


async def test_management_resync_dropping_a_name_records_one_player_left(timeline):
    _m, proc = await _two_players_online("rs1")
    proc.roster.sync([{"id": None, "name": "Steve"}])
    proc.roster.sync([{"id": None, "name": "Steve"}])  # the same snapshot again
    assert [(k, msg) for k, msg, _ in _events(timeline, "rs1")] == [
        ("player_joined", "Steve"),
        ("player_joined", "Alex"),
        ("player_left", "Alex"),
    ]


async def test_chat_lines_that_look_like_joins_record_nothing(timeline):
    m = ServerManager()
    proc = hooks._player_proc("ch1", m)
    m._procs["ch1"] = proc
    await proc._handle_line(f"{PREFIX}<Griefer> Steve joined the game")
    await proc._handle_line(f"{PREFIX}[Server] Herobrine joined the game")
    await proc._handle_line(f"{PREFIX}System chat: [Server] bob joined the game")
    assert _events(timeline, "ch1") == []
    assert proc.roster.online() == []


# --- what Lectern sends itself is not a console command --------------------------------


async def test_commands_lectern_sends_itself_record_no_console_command(timeline):
    """The backup save bracket and the stop command go through
    ``ServerManager.send``; only the console socket records a command."""

    class _Running:
        running = True

        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, command: str) -> None:
            self.sent.append(command)

    m = ServerManager()
    proc = _Running()
    m._procs["ls1"] = proc
    for command in ("save-off", "save-all flush", "save-on", "stop"):
        await m.send("ls1", command)
    assert proc.sent == ["save-off", "save-all flush", "save-on", "stop"]
    assert _events(timeline, "ls1") == []


# --- robustness ----------------------------------------------------------------------------


def test_delete_server_answers_204_when_its_events_cannot_be_deleted(
    client, timeline, monkeypatch
):
    sid = client.post(
        "/api/servers", json={"name": "Gone", "type": "vanilla", "mc_version": "1.21"}
    ).json()["id"]
    events.record(sid, "started")
    monkeypatch.setattr(events, "engine", None)  # the event store is unusable
    assert client.delete(f"/api/servers/{sid}").status_code == 204
    with Session(timeline) as s:
        assert s.get(Server, sid) is None
    assert client.get(f"/api/servers/{sid}/events").status_code == 404


def _file_engine(path: Path, *, timeout: float):
    engine = create_engine(
        f"sqlite:///{path}", connect_args={"check_same_thread": False, "timeout": timeout},
        hide_parameters=True,
    )
    SQLModel.metadata.create_all(engine)
    return engine


def test_record_on_a_locked_table_is_swallowed_with_one_log_line(tmp_path, monkeypatch, caplog):
    engine = _file_engine(tmp_path / "locked.db", timeout=0.1)
    marker = "say not-a-real-password-123"
    monkeypatch.setattr(events, "engine", engine)
    monkeypatch.setattr(events, "_inserts", {})
    holder = engine.raw_connection()
    try:
        holder.execute("BEGIN EXCLUSIVE")
        with caplog.at_level(logging.WARNING, logger="lectern.events"):
            events.record("s1", "console_command", marker)
        holder.rollback()
    finally:
        holder.close()
    records = [r for r in caplog.records if r.name == "lectern.events"]
    assert len(records) == 1
    assert "locked" in caplog.text
    assert marker not in caplog.text
    with Session(engine) as s:
        assert s.exec(select(ServerEvent)).all() == []
    engine.dispose()


def test_record_while_a_sweep_runs_in_another_thread(tmp_path, monkeypatch):
    """A sweep deleting thousands of expired rows (in its worker thread)
    never makes a record() on the event loop fail or wait long."""
    engine = _file_engine(tmp_path / "sweep.db", timeout=5)
    monkeypatch.setattr(events, "engine", engine)
    monkeypatch.setattr(events, "_inserts", {})
    # Small batches: many short transactions, so records interleave with them.
    monkeypatch.setattr(events, "SWEEP_BATCH", 50)
    old = datetime.now(UTC) - timedelta(days=10)
    with Session(engine) as s:
        s.add(Server(id="s1", name="s1", mc_version="1.21"))
        s.add(Setting(key="timeline_lifecycle_days", value="1"))
        s.commit()
    with engine.begin() as conn:
        conn.execute(
            insert(ServerEvent),
            [{"server_id": "s1", "created_at": old, "kind": "started", "message": "",
              "category": "lifecycle"}] * 6000,
        )
    events.record("s1", "stopped")  # a fresh row holds the table's highest id

    done = threading.Event()

    def sweep() -> None:
        events.sweep()
        done.set()

    worker = threading.Thread(target=sweep)
    worker.start()
    slowest = 0.0
    recorded = 0
    while (not done.is_set() or recorded < 20) and recorded < 500:
        started = time.monotonic()
        events.record("s1", "player_joined", f"p{recorded}")
        slowest = max(slowest, time.monotonic() - started)
        recorded += 1
    worker.join(timeout=30)
    assert not worker.is_alive()
    with Session(engine) as s:
        joins = s.exec(select(ServerEvent).where(ServerEvent.kind == "player_joined")).all()
        expired = s.exec(select(ServerEvent).where(ServerEvent.kind == "started")).all()
    assert len(joins) == recorded  # every record landed
    assert expired == []  # and the sweep did its work
    assert slowest < 2.0
    engine.dispose()


def test_burst_state_of_a_deleted_server_does_not_merge_into_a_reused_burst(
    client, timeline, tmp_path, clock
):
    """Deleting a server drops its open burst: writes on a server created
    afterwards are counted from one, never as a continuation."""
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    assert client.put(f"/api/servers/{sid}/files/content?path=a.txt",
                      json={"content": "a"}).status_code == 204
    assert client.delete(f"/api/servers/{sid}").status_code == 204
    assert sid not in events._bursts
    other = _installed(client, timeline, tmp_path / "other", name="Other")
    assert client.put(f"/api/servers/{other}/files/content?path=b.txt",
                      json={"content": "b"}).status_code == 204
    assert _events(timeline, other) == [("files_changed", "Saved b.txt", True)]


# --- read: a server row survives only as the table's newest id -------------------------


def test_top_id_row_kept_after_deleting_its_server_is_never_served(client, timeline):
    sid = client.post(
        "/api/servers", json={"name": "Top", "type": "vanilla", "mc_version": "1.21"}
    ).json()["id"]
    events.record(sid, "crashed", "boom")  # the table's highest id
    assert client.delete(f"/api/servers/{sid}").status_code == 204
    assert client.get(f"/api/servers/{sid}/events").status_code == 404
    assert all(e["server_id"] != sid for e in client.get("/api/events").json())


# --- console text is stored as received ---------------------------------------------------


def test_console_text_is_stored_as_received(client, timeline, tmp_path, monkeypatch):
    sid = _installed(client, timeline, tmp_path / "srv")

    async def send(server_id, command):
        return None

    monkeypatch.setattr(manager, "send", send)
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("  say padded  ")
        ws.send_text("<b>not html</b>")
    assert [m for _, m, _ in _events(timeline, sid)] == ["  say padded  ", "<b>not html</b>"]
    body = client.get(f"/api/servers/{sid}/events").json()
    assert body[0]["message"] == "<b>not html</b>"
    assert json.dumps(body)  # plain JSON strings
