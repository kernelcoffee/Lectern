"""Smoke tests for server CRUD — proves the harness works and gives later
milestones a place to extend. Not exhaustive (CRUD is thin framework glue)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from sqlmodel import Session, select

from lectern.models import ContentItem, Server


def test_health(client):
    assert client.get("/api/health").json()["status"] == "ok"


def test_create_get_list(client):
    assert client.get("/api/servers").json() == []

    resp = client.post(
        "/api/servers",
        json={"name": "Test", "type": "fabric", "mc_version": "1.20.1"},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "Test"
    assert body["type"] == "fabric"
    # Creation now kicks off the install pipeline; the record starts installing.
    assert body["status"] == "installing"
    assert body["port"] == 25565  # default

    server_id = body["id"]
    assert client.get(f"/api/servers/{server_id}").status_code == 200
    assert [s["name"] for s in client.get("/api/servers").json()] == ["Test"]


def test_delete(client):
    server_id = client.post(
        "/api/servers",
        json={"name": "Doomed", "type": "vanilla", "mc_version": "1.21"},
    ).json()["id"]

    assert client.delete(f"/api/servers/{server_id}").status_code == 204
    assert client.get(f"/api/servers/{server_id}").status_code == 404


def test_delete_missing_returns_404(client):
    assert client.delete("/api/servers/does-not-exist").status_code == 404


def test_progress_endpoint_shape(client):
    server_id = client.post(
        "/api/servers",
        json={"name": "P", "type": "vanilla", "mc_version": "1.21"},
    ).json()["id"]

    resp = client.get(f"/api/servers/{server_id}/progress")
    assert resp.status_code == 200
    body = resp.json()
    assert body["server_id"] == server_id
    assert set(body) == {"server_id", "step", "message", "done", "error"}


def test_progress_missing_returns_404(client):
    assert client.get("/api/servers/nope/progress").status_code == 404


def test_detail_includes_operational_fields(client):
    server_id = client.post(
        "/api/servers",
        json={"name": "D", "type": "vanilla", "mc_version": "1.21"},
    ).json()["id"]
    body = client.get(f"/api/servers/{server_id}").json()
    # M4 detail view exposes EULA + running state alongside the record.
    assert body["eula_accepted"] is False
    assert body["running"] is False
    assert body["stop_command"] == "stop"


def test_unknown_action_returns_404(client):
    server_id = client.post(
        "/api/servers",
        json={"name": "A", "type": "vanilla", "mc_version": "1.21"},
    ).json()["id"]
    assert client.post(f"/api/servers/{server_id}/action/fly").status_code == 404


def test_action_missing_server_returns_404(client):
    assert client.post("/api/servers/nope/action/start").status_code == 404


def test_eula_before_install_returns_409(client):
    # A freshly-created record has no on-disk path yet (install is a background
    # task that doesn't run against the test engine), so EULA accept 409s.
    server_id = client.post(
        "/api/servers",
        json={"name": "E", "type": "vanilla", "mc_version": "1.21"},
    ).json()["id"]
    assert client.post(f"/api/servers/{server_id}/eula").status_code == 409


def test_console_ws_replays_history(client):
    from lectern.servers.manager import manager

    manager.hub.clear("wsid")
    manager.hub.publish("wsid", "line one")
    manager.hub.publish("wsid", "line two")
    with client.websocket_connect("/ws/servers/wsid/console") as ws:
        assert ws.receive_text() == "line one"
        assert ws.receive_text() == "line two"
        manager.hub.publish("wsid", "live line")
        assert ws.receive_text() == "live line"


def test_install_progress_ws_snapshots_then_streams(client):
    from lectern.servers import install

    # Snapshot on connect comes from the registry…
    install._set("wspid", "download_jar", "Downloading server jar")
    with client.websocket_connect("/ws/servers/wspid/install") as ws:
        first = ws.receive_json()
        assert first["step"] == "download_jar"
        assert first["done"] is False
        # …then live updates stream through the hub; a terminal event ends
        # the stream (the server closes the socket, not the client).
        install._set("wspid", "done", "Ready", done=True)
        second = ws.receive_json()
        assert second["done"] is True
        assert second["message"] == "Ready"
    install._progress.pop("wspid", None)


def test_install_progress_ws_closes_on_already_done(client):
    from lectern.servers import install

    install._set("wspid2", "done", "Ready", done=True)
    with client.websocket_connect("/ws/servers/wspid2/install") as ws:
        snap = ws.receive_json()
        assert snap["done"] is True
    install._progress.pop("wspid2", None)


async def test_install_progress_ws_ends_when_the_socket_closes():
    """With no install event coming, a close (the browser leaving, or uvicorn
    closing every socket at shutdown) still ends the handler. uvicorn runs the
    lifespan shutdown, which stops the servers, only after every handler has
    returned, so one parked on the progress queue blocked it forever."""
    from lectern.main import app
    from lectern.ws import progress_hub

    inbox: asyncio.Queue[dict] = asyncio.Queue()
    inbox.put_nowait({"type": "websocket.connect"})
    sent: list[dict] = []

    async def receive() -> dict:
        return await inbox.get()

    async def send(message: dict) -> None:
        sent.append(message)
        if message["type"] == "websocket.accept":
            # uvicorn's close at shutdown: 1012, service restart.
            inbox.put_nowait({"type": "websocket.disconnect", "code": 1012})

    scope = {
        "type": "websocket", "asgi": {"version": "3.0"}, "scheme": "ws",
        "path": "/ws/servers/idle-install/install", "raw_path": b"", "root_path": "",
        # A real handshake carries Host; without one the request guard refuses it.
        "query_string": b"", "headers": [(b"host", b"testserver")], "subprotocols": [],
        "server": ("testserver", 80), "client": ("testclient", 50000),
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=5)
    assert [m["type"] for m in sent] == ["websocket.accept"]
    assert not progress_hub._subs.get("idle-install")


async def test_install_progress_ws_ignores_client_messages():
    """The client is not expected to send anything; a message it sends anyway
    is read and dropped, and the stream goes on until the socket closes."""
    from lectern.main import app
    from lectern.ws import progress_hub

    inbox: asyncio.Queue[dict] = asyncio.Queue()
    inbox.put_nowait({"type": "websocket.connect"})
    inbox.put_nowait({"type": "websocket.receive", "text": "ping"})
    reads = 0
    reading_past_the_message = asyncio.Event()
    forwarded = asyncio.Event()
    sent: list[dict] = []

    async def receive() -> dict:
        nonlocal reads
        reads += 1
        if reads == 3:  # the connect, the client's message, then the next read
            reading_past_the_message.set()
        return await inbox.get()

    async def send(message: dict) -> None:
        sent.append(message)
        if message["type"] == "websocket.send":
            forwarded.set()

    scope = {
        "type": "websocket", "asgi": {"version": "3.0"}, "scheme": "ws",
        "path": "/ws/servers/chatty-install/install", "raw_path": b"", "root_path": "",
        # A real handshake carries Host; without one the request guard refuses it.
        "query_string": b"", "headers": [(b"host", b"testserver")], "subprotocols": [],
        "server": ("testserver", 80), "client": ("testclient", 50000),
    }
    handler = asyncio.create_task(app(scope, receive, send))
    try:
        await asyncio.wait_for(reading_past_the_message.wait(), timeout=5)
        progress_hub.publish("chatty-install", {"step": "download_jar", "done": False})
        await asyncio.wait_for(forwarded.wait(), timeout=5)
        assert not handler.done()
        inbox.put_nowait({"type": "websocket.disconnect", "code": 1001})
        await asyncio.wait_for(handler, timeout=5)
    finally:
        handler.cancel()
    assert [m["type"] for m in sent] == ["websocket.accept", "websocket.send"]
    assert json.loads(sent[1]["text"]) == {"step": "download_jar", "done": False}
    assert not progress_hub._subs.get("chatty-install")


def test_create_validation_error(client):
    # Missing required mc_version.
    resp = client.post("/api/servers", json={"name": "x", "type": "fabric"})
    assert resp.status_code == 422


# --- name/port conflict validation ------------------------------------------


def _create(client, name, port=25565):
    return client.post(
        "/api/servers",
        json={"name": name, "type": "vanilla", "mc_version": "1.21", "port": port},
    )


def test_create_duplicate_name_409(client):
    assert _create(client, "Alpha", 25565).status_code == 201
    resp = _create(client, "alpha ", 25600)  # case/whitespace-insensitive
    assert resp.status_code == 409
    assert "already exists" in resp.json()["detail"]


def test_create_duplicate_port_allowed(client):
    # Ports need not be unique — two servers may share one as long as only one
    # runs at a time (the runtime collision is caught by the start guard).
    assert _create(client, "Alpha", 25565).status_code == 201
    assert _create(client, "Beta", 25565).status_code == 201


def test_create_distinct_name_and_port_ok(client):
    assert _create(client, "Alpha", 25565).status_code == 201
    assert _create(client, "Beta", 25566).status_code == 201


def test_settings_patch_conflicts_409(client):
    alpha = _create(client, "Alpha", 25565).json()["id"]
    _create(client, "Beta", 25566)

    # Name still conflicts…
    assert (
        client.patch(f"/api/servers/{alpha}", json={"name": "Beta"}).status_code
        == 409
    )
    # …but sharing a port no longer does (guarded at start instead).
    assert (
        client.patch(f"/api/servers/{alpha}", json={"port": 25566}).status_code
        == 200
    )
    # Re-saving its own values is not a conflict.
    resp = client.patch(f"/api/servers/{alpha}", json={"name": "Alpha", "port": 25565})
    assert resp.status_code == 200


# --- create-form default suggestions -----------------------------------------


def _suggest(client) -> dict:
    s = client.get("/api/servers/suggest").json()
    return {"name": s["name"], "port": s["port"]}  # memory_mb tested separately


def test_suggest_defaults_empty(client):
    assert _suggest(client) == {"name": "New server", "port": 25565}


def test_suggest_defaults_iterate(client):
    _create(client, "New server", 25565)
    assert _suggest(client) == {"name": "New server 2", "port": 25566}
    _create(client, "new server 2 ", 25566)  # case/whitespace still counts
    assert _suggest(client) == {"name": "New server 3", "port": 25567}


def test_suggest_defaults_fills_port_gap(client):
    _create(client, "Alpha", 25566)  # 25565 itself is free
    suggestion = client.get("/api/servers/suggest").json()
    assert suggestion["port"] == 25565


# --- clone ---------------------------------------------------------------------


def _installed_with_content(client, engine, tmp_path, name="Src", port=25565) -> str:
    """A stopped, installed fabric server with a jar, world, mods and a content
    manifest on disk — the shape ``clone`` copies."""
    sid = client.post(
        "/api/servers",
        json={"name": name, "type": "fabric", "mc_version": "1.20.1", "port": port},
    ).json()["id"]
    with Session(engine) as s:
        srv = s.get(Server, sid)
        srv.path = str(tmp_path)
        srv.server_jar = "fabric.jar"
        srv.java_path = "/opt/java/bin/java"
        srv.status = "stopped"
        s.add(srv)
        s.commit()
    (tmp_path / "fabric.jar").write_bytes(b"JAR")
    (tmp_path / "world").mkdir()
    (tmp_path / "world" / "level.dat").write_bytes(b"LEVEL")
    (tmp_path / "server.properties").write_text("server-port=25565\nmotd=hi\n")
    (tmp_path / "mods").mkdir()
    (tmp_path / "mods" / "sodium.jar").write_bytes(b"MOD")
    (tmp_path / ".lectern").mkdir()
    (tmp_path / ".lectern" / "manifest.json").write_text(
        json.dumps({"items": [{
            "id": "item-1", "kind": "mod", "source": "modrinth", "project_id": "P",
            "version_id": "V", "name": "Sodium", "filename": "sodium.jar", "enabled": True,
        }]})
    )
    return sid


def test_clone_copies_dir_record_and_content(client, engine, tmp_path):
    src = _installed_with_content(client, engine, tmp_path)
    resp = client.post(f"/api/servers/{src}/clone", json={})
    assert resp.status_code == 201, resp.text
    clone = resp.json()
    assert clone["name"] == "Src copy"
    assert clone["port"] != 25565 and clone["id"] != src

    with Session(engine) as s:
        row = s.get(Server, clone["id"])
        cdir = Path(row.path)
        assert row.status == "stopped"
        assert row.auto_start is False  # a clone never inherits auto-start
        assert (cdir / "fabric.jar").read_bytes() == b"JAR"
        assert (cdir / "world" / "level.dat").read_bytes() == b"LEVEL"
        assert (cdir / "mods" / "sodium.jar").read_bytes() == b"MOD"
        assert f"server-port={clone['port']}" in (cdir / "server.properties").read_text()
        items = s.exec(
            select(ContentItem).where(ContentItem.server_id == clone["id"])
        ).all()
        # Content mirrored with a FRESH id (the source's would collide on the PK).
        assert [i.name for i in items] == ["Sodium"]
        assert items[0].id != "item-1"


def test_clone_does_not_share_management_secret(client, engine, tmp_path):
    """The management secret is kept across starts; a verbatim copy would
    make it a credential shared by two servers, so clone drops it (and the
    management port) and the clone's first start generates its own."""
    from lectern.servers.properties import read_properties

    src = _installed_with_content(client, engine, tmp_path)
    (tmp_path / "server.properties").write_text(
        "server-port=25565\nmanagement-server-secret=" + "a" * 40 + "\n"
        "management-server-port=25585\n"
    )
    resp = client.post(f"/api/servers/{src}/clone", json={})
    assert resp.status_code == 201, resp.text
    with Session(engine) as s:
        props = read_properties(Path(s.get(Server, resp.json()["id"]).path))
    assert "management-server-secret" not in props
    assert "management-server-port" not in props


def test_clone_without_world(client, engine, tmp_path):
    src = _installed_with_content(client, engine, tmp_path, name="NoWorld", port=25570)
    resp = client.post(f"/api/servers/{src}/clone", json={"include_world": False})
    assert resp.status_code == 201, resp.text
    with Session(engine) as s:
        cdir = Path(s.get(Server, resp.json()["id"]).path)
    assert (cdir / "fabric.jar").exists()
    assert not (cdir / "world").exists()  # world skipped


def test_clone_custom_name_port_and_conflict(client, engine, tmp_path):
    src = _installed_with_content(client, engine, tmp_path, name="C", port=25580)
    resp = client.post(
        f"/api/servers/{src}/clone", json={"name": "My clone", "port": 25581}
    )
    assert resp.status_code == 201
    assert (resp.json()["name"], resp.json()["port"]) == ("My clone", 25581)
    # Duplicate name → 409.
    assert client.post(f"/api/servers/{src}/clone", json={"name": "My clone"}).status_code == 409


def test_clone_uninstalled_409(client):
    sid = client.post(
        "/api/servers", json={"name": "Inst", "type": "vanilla", "mc_version": "1.21"}
    ).json()["id"]
    assert client.post(f"/api/servers/{sid}/clone", json={}).status_code == 409


# --- skip unchanged scheduled backups (per-server option) ----------------------


def _settings_events(engine, sid: str) -> list[tuple[str, bool | None]]:
    from lectern.models import ServerEvent

    with Session(engine) as s:
        rows = s.exec(
            select(ServerEvent)
            .where(ServerEvent.server_id == sid, ServerEvent.kind == "settings_changed")
            .order_by(ServerEvent.id)
        ).all()
        return [(r.message, r.touches_files) for r in rows]


def test_skip_unchanged_defaults_to_false(client):
    sid = _create(client, "Fresh").json()["id"]
    assert client.get(f"/api/servers/{sid}").json()["backup_skip_unchanged"] is False


def test_skip_unchanged_on_a_proxy_is_present(client):
    sid = client.post(
        "/api/servers", json={"name": "P", "type": "velocity", "mc_version": "3.4.0"}
    ).json()["id"]
    assert client.get(f"/api/servers/{sid}").json()["backup_skip_unchanged"] is False


def test_skip_unchanged_round_trip_records_one_event(client, engine, timeline):
    sid = _create(client, "Opt").json()["id"]
    before = client.get(f"/api/servers/{sid}").json()

    resp = client.patch(f"/api/servers/{sid}", json={"backup_skip_unchanged": True})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["backup_skip_unchanged"] is True
    assert {k: v for k, v in body.items() if k != "backup_skip_unchanged"} == {
        k: v for k, v in before.items() if k != "backup_skip_unchanged"
    }
    assert client.get(f"/api/servers/{sid}").json()["backup_skip_unchanged"] is True
    with Session(engine) as s:
        assert s.get(Server, sid).backup_skip_unchanged is True
    assert _settings_events(engine, sid) == [("Settings changed: skip unchanged backups", False)]

    # The same value again: no change, no event.
    assert client.patch(f"/api/servers/{sid}", json={"backup_skip_unchanged": True}).json()[
        "backup_skip_unchanged"
    ] is True
    assert len(_settings_events(engine, sid)) == 1

    # Joined with the other labels as before.
    client.patch(f"/api/servers/{sid}", json={"backup_max": 3, "backup_skip_unchanged": False})
    assert _settings_events(engine, sid)[-1] == (
        "Settings changed: backups kept, skip unchanged backups",
        False,
    )


def test_skip_unchanged_omitted_keeps_the_stored_value(client, engine):
    sid = _create(client, "Keep").json()["id"]
    client.patch(f"/api/servers/{sid}", json={"backup_skip_unchanged": True})
    resp = client.patch(f"/api/servers/{sid}", json={"memory_mb": 1024})
    assert resp.status_code == 200
    assert resp.json()["backup_skip_unchanged"] is True


@pytest.mark.parametrize("value", ["true", 1, 0, "yes", None, {}, [], 1.0])
def test_skip_unchanged_rejects_anything_but_a_boolean(client, engine, timeline, value):
    sid = _create(client, "Strict").json()["id"]
    resp = client.patch(
        f"/api/servers/{sid}",
        json={"name": "Renamed", "memory_mb": 4096, "backup_skip_unchanged": value},
    )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert isinstance(detail, list)
    assert any(err["loc"][-1] == "backup_skip_unchanged" for err in detail)
    with Session(engine) as s:
        row = s.get(Server, sid)
        assert (row.name, row.memory_mb, row.backup_skip_unchanged) == ("Strict", 2048, False)
    assert _settings_events(engine, sid) == []


def test_skip_unchanged_schema_publishes_a_boolean_only(client):
    """The published schema says what the PATCH accepts: a boolean, optional,
    neither null nor a default (omitted keeps the stored value)."""
    schema = client.get("/openapi.json").json()["components"]["schemas"]
    update = schema["ServerSettingsUpdate"]
    field = update["properties"]["backup_skip_unchanged"]
    assert field == {"type": "boolean", "title": "Backup Skip Unchanged"}
    assert "backup_skip_unchanged" not in update.get("required", [])


def test_skip_unchanged_patch_of_a_missing_server_is_404(client):
    resp = client.patch("/api/servers/nope", json={"backup_skip_unchanged": True})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Server not found"


def test_clone_carries_skip_unchanged(client, engine, tmp_path):
    src = _installed_with_content(client, engine, tmp_path)
    client.patch(f"/api/servers/{src}", json={"backup_skip_unchanged": True})
    resp = client.post(f"/api/servers/{src}/clone", json={})
    assert resp.status_code == 201, resp.text
    clone = client.get(f"/api/servers/{resp.json()['id']}").json()
    assert clone["backup_skip_unchanged"] is True
