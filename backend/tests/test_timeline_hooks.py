"""Timeline hooks: every request that changes a server records one event
(and a no-op records none), console commands, schedule runs, player joins and
leaves, the record switches, and that a failing event write never changes an
action's status or effect.

Requests go through the client (in-memory engine); the ``timeline`` fixture
points ``lectern.events`` at the same engine so the rows can be read back.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import shutil
import time
import zipfile
from pathlib import Path

import pytest
from sqlmodel import Session, select

from lectern import events
from lectern.content import manager as content
from lectern.models import Backup, Player, Server, ServerEvent, Setting
from lectern.servers import install
from lectern.servers.manager import manager

NOTCH = "069a79f444e94726a5befca90e38aaf5"
PREFIX = "[12:00:00] [Server thread/INFO]: "


# --- helpers -------------------------------------------------------------------


def _installed(
    client, engine, path: Path, *, name="T", type_="vanilla", mc="1.21", port=25565
) -> str:
    sid = client.post(
        "/api/servers", json={"name": name, "type": type_, "mc_version": mc, "port": port}
    ).json()["id"]
    path.mkdir(parents=True, exist_ok=True)
    with Session(engine) as s:
        server = s.get(Server, sid)
        server.path = str(path)
        server.status = "stopped"
        s.add(server)
        s.commit()
    return sid


def _events(engine, sid: str | None = None) -> list[tuple[str, str, bool | None]]:
    with Session(engine) as s:
        query = select(ServerEvent).order_by(ServerEvent.id)
        if sid is not None:
            query = query.where(ServerEvent.server_id == sid)
        return [(r.kind, r.message, r.touches_files) for r in s.exec(query).all()]


def _all_columns(engine) -> str:
    with Session(engine) as s:
        return " ".join(
            " ".join(str(v) for v in row.model_dump().values())
            for row in s.exec(select(ServerEvent)).all()
        )


def _switch(engine, key: str, value: int) -> None:
    with Session(engine) as s:
        s.merge(Setting(key=key, value=str(value)))
        s.commit()


class _Clock:
    """The burst window's clock, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(events, "_clock", fake)
    return fake


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


# --- file manager ----------------------------------------------------------------


def test_each_file_manager_write_records_its_path(client, timeline, tmp_path, clock):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "config").mkdir()
    base = f"/api/servers/{sid}/files"

    def step(resp, code):
        assert resp.status_code == code, resp.text
        clock.now += 61  # each write its own event

    step(client.put(f"{base}/content?path=config/a.yml", json={"content": "a: 1"}), 204)
    step(client.post(f"{base}/dir", json={"path": "plugins"}), 201)
    step(client.post(f"{base}/rename", json={"path": "config/a.yml", "to": "config/b.yml"}),
         204)
    step(client.delete(f"{base}?path=config/b.yml"), 204)
    step(
        client.post(
            f"{base}/upload", files={"file": ("up.txt", b"x")}, data={"path": "plugins"}
        ),
        201,
    )
    assert _events(timeline, sid) == [
        ("files_changed", "Saved config/a.yml", True),
        ("files_changed", "Created directory plugins", True),
        ("files_changed", "Renamed config/a.yml to config/b.yml", True),
        ("files_changed", "Deleted config/b.yml", True),
        ("files_changed", "Uploaded plugins/up.txt", True),
    ]


def test_saving_identical_content_records_nothing(client, timeline, tmp_path):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    target = srv / "same.txt"
    target.write_bytes("héllo\n".encode())
    before = target.stat().st_mtime_ns
    resp = client.put(f"/api/servers/{sid}/files/content?path=same.txt",
                      json={"content": "héllo\n"})
    assert resp.status_code == 204
    assert target.stat().st_mtime_ns == before  # not rewritten
    assert _events(timeline, sid) == []


def test_refused_file_writes_record_nothing(client, timeline, tmp_path):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "a.txt").write_text("a")
    (srv / "b.txt").write_text("b")
    base = f"/api/servers/{sid}/files"
    assert client.put(f"{base}/content?path=../out.txt", json={"content": "x"}).status_code \
        == 400
    assert client.put(f"{base}/content?path=.lectern/m.json", json={"content": "x"}) \
        .status_code == 403
    assert client.put(f"{base}/content?path=no/such/f.txt", json={"content": "x"}) \
        .status_code == 400
    assert client.post(f"{base}/rename", json={"path": "a.txt", "to": "b.txt"}).status_code \
        == 409
    assert client.delete(f"{base}?path=missing.txt").status_code == 404
    assert _events(timeline, sid) == []


def test_unzip_records_how_many_files(client, timeline, tmp_path):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "pack.zip").write_bytes(_zip({"a.txt": b"a", "d/b.txt": b"b", "d/c.txt": b"c"}))
    resp = client.post(f"/api/servers/{sid}/files/unzip", json={"path": "pack.zip"})
    assert resp.status_code == 201 and resp.json() == {"extracted": 3}
    assert _events(timeline, sid) == [("files_changed", "Unzipped pack.zip (3 files)", True)]


def test_unzip_failing_partway_records_change_failed(client, timeline, tmp_path):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "bad.zip").write_bytes(_zip({"ok.txt": b"ok", "../evil.txt": b"x"}))
    resp = client.post(f"/api/servers/{sid}/files/unzip", json={"path": "bad.zip"})
    assert resp.status_code == 400
    assert (srv / "ok.txt").exists()
    ((kind, message, touches),) = _events(timeline, sid)
    assert (kind, touches) == ("change_failed", True)
    assert message.startswith("Unzip of bad.zip failed partway after writing 1 file:")
    assert "Unsafe path in archive" in message
    assert str(tmp_path) not in message


def test_unzip_failing_after_creating_a_directory_records_change_failed(
    client, timeline, tmp_path
):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "bad.zip").write_bytes(_zip({"newdir/": b"", "../evil.txt": b"x"}))
    resp = client.post(f"/api/servers/{sid}/files/unzip", json={"path": "bad.zip"})
    assert resp.status_code == 400
    assert (srv / "newdir").is_dir()
    ((kind, message, touches),) = _events(timeline, sid)
    assert (kind, touches) == ("change_failed", True)
    assert message.startswith("Unzip of bad.zip failed partway: Unsafe path in archive")


def test_unzip_refused_before_writing_records_nothing(client, timeline, tmp_path):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "notzip.zip").write_text("plain")
    resp = client.post(f"/api/servers/{sid}/files/unzip", json={"path": "notzip.zip"})
    assert resp.status_code == 400
    assert _events(timeline, sid) == []


def test_a_burst_of_writes_is_one_event(client, timeline, tmp_path, clock):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    base = f"/api/servers/{sid}/files/content"
    for name in ("a.yml", "b.yml", "c.yml"):
        assert client.put(f"{base}?path={name}", json={"content": name}).status_code == 204
        clock.now += 10
    assert _events(timeline, sid) == [
        ("files_changed", "3 file changes: Saved a.yml; Saved b.yml; Saved c.yml", True)
    ]


def test_long_paths_are_cut_in_the_message(client, timeline, tmp_path):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    deep = "/".join(["d" * 50] * 5)
    (srv / deep).mkdir(parents=True)
    resp = client.put(f"/api/servers/{sid}/files/content?path={deep}/f.txt",
                      json={"content": "x"})
    assert resp.status_code == 204
    ((_, message, _),) = _events(timeline, sid)
    assert message == f"Saved {f'{deep}/f.txt'[:200]}…"


# --- content -----------------------------------------------------------------------


def _mod_version(vid: str, pid: str, number: str, deps: tuple[str, ...] = ()) -> dict:
    return {
        "id": vid, "project_id": pid, "version_number": number, "version_type": "release",
        "files": [{
            "url": f"http://fake/{vid}.jar", "filename": f"{pid}-{number}.jar",
            "primary": True, "hashes": {"sha512": f"hash-{vid}"},
        }],
        "dependencies": [{"project_id": d, "dependency_type": "required"} for d in deps],
    }


@pytest.fixture
def modrinth_fake(monkeypatch):
    from lectern.providers import base, modrinth

    projects = {
        pid: {"id": pid, "slug": pid.lower(), "title": title, "project_type": "mod",
              "client_side": "optional", "server_side": "optional"}
        for pid, title in (("SOD", "Sodium"), ("DA", "Dep A"), ("DB", "Dep B"))
    }
    versions = {
        "SOD": [_mod_version("SOD1", "SOD", "1.0", ("DA", "DB"))],
        "DA": [_mod_version("DA1", "DA", "1.0")],
        "DB": [_mod_version("DB1", "DB", "1.0")],
    }
    state = {"corrupt": False}

    async def get_project(ref):
        project = projects.get(ref) or next(
            (p for p in projects.values() if p["slug"] == ref), None
        )
        if project is None:
            raise content.ContentError(f"unknown project {ref}")
        return project

    async def get_projects(ids):
        return [projects[i] for i in ids if i in projects]

    async def list_versions(pid, *, loader=None, mc_version=None):
        return versions.get(pid, [])

    async def download(url, dest: Path, *, expected_hash=None, hash_algo="sha512"):
        if state["corrupt"]:
            raise base.ChecksumMismatch(f"{dest.name}: sha512 mismatch")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(url.encode())
        return dest

    monkeypatch.setattr(modrinth, "get_project", get_project)
    monkeypatch.setattr(modrinth, "get_projects", get_projects)
    monkeypatch.setattr(modrinth, "list_versions", list_versions)
    monkeypatch.setattr(content, "download_file", download)
    return {"versions": versions, "state": state}


def _manifest_id(path: Path, project_id: str) -> str:
    items = json.loads((path / ".lectern/manifest.json").read_text())["items"]
    return next(i["id"] for i in items if i["project_id"] == project_id)


def _fabric(client, timeline, tmp_path) -> tuple[str, Path]:
    srv = tmp_path / "srv"
    return _installed(client, timeline, srv, type_="fabric", mc="1.20.1"), srv


def test_install_names_the_project_and_counts_dependencies(
    client, timeline, tmp_path, modrinth_fake
):
    sid, _ = _fabric(client, timeline, tmp_path)
    resp = client.post(f"/api/servers/{sid}/content", json={"project_id": "SOD"})
    assert resp.status_code == 201, resp.text
    assert _events(timeline, sid) == [
        ("content_changed", "Installed Sodium and 2 dependencies", True)
    ]


def test_refused_installs_record_nothing(client, timeline, tmp_path, modrinth_fake):
    sid, _ = _fabric(client, timeline, tmp_path)
    assert client.post(
        f"/api/servers/{sid}/content", json={"project_id": "SOD", "version_id": "nope"}
    ).status_code == 400
    modrinth_fake["versions"]["SOD"] = []
    assert client.post(f"/api/servers/{sid}/content", json={"project_id": "SOD"}) \
        .status_code == 400
    assert _events(timeline, sid) == []


def test_update_pin_toggle_and_remove(client, timeline, tmp_path, modrinth_fake):
    sid, srv = _fabric(client, timeline, tmp_path)
    client.post(f"/api/servers/{sid}/content", json={"project_id": "SOD"})
    item = _manifest_id(srv, "SOD")
    base = f"/api/servers/{sid}/content/{item}"

    assert client.post(f"{base}/update").status_code == 400  # already up to date
    modrinth_fake["versions"]["SOD"].insert(0, _mod_version("SOD2", "SOD", "2.0"))
    assert client.post(f"{base}/update").status_code == 200
    # Picking the build already installed pins it; picking it again changes nothing.
    assert client.post(f"{base}/update", json={"version_id": "SOD2"}).status_code == 200
    assert client.post(f"{base}/update", json={"version_id": "SOD2"}).status_code == 200
    # Same values: nothing; then a real change of all three.
    assert client.patch(base, json={"enabled": True, "pinned": True}).status_code == 200
    assert client.patch(
        base, json={"enabled": False, "channel": "beta", "pinned": False}
    ).status_code == 200
    assert client.delete(base).status_code == 204

    assert [m for _, m, _ in _events(timeline, sid)] == [
        "Installed Sodium and 2 dependencies",
        "Updated Sodium 1.0 → 2.0",
        "Pinned Sodium",
        "Disabled Sodium; Sodium: update channel set to beta; Unpinned Sodium",
        "Removed Sodium",
    ]


def test_update_failing_after_removing_the_old_file(client, timeline, tmp_path, modrinth_fake):
    sid, srv = _fabric(client, timeline, tmp_path)
    client.post(f"/api/servers/{sid}/content", json={"project_id": "SOD"})
    item = _manifest_id(srv, "SOD")
    modrinth_fake["versions"]["SOD"].insert(0, _mod_version("SOD2", "SOD", "2.0"))
    modrinth_fake["state"]["corrupt"] = True
    resp = client.post(f"/api/servers/{sid}/content/{item}/update")
    assert resp.status_code == 502
    kind, message, touches = _events(timeline, sid)[-1]
    assert (kind, touches) == ("change_failed", True)
    assert message.startswith("Update of Sodium failed partway: ")


def _pack(description: str) -> bytes:
    return _zip({"pack.mcmeta": json.dumps({"pack": {"description": description}}).encode()})


def test_pack_upload_and_offer(client, timeline, tmp_path):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "server.properties").write_text("motd=x\n")
    item = client.post(
        f"/api/servers/{sid}/content/upload",
        files={"file": ("Nice.zip", _pack("Nice pack"), "application/zip")},
    ).json()
    # Same name again, and a zip without pack.mcmeta: refused, nothing recorded.
    assert client.post(
        f"/api/servers/{sid}/content/upload",
        files={"file": ("Nice.zip", _pack("Nice pack"), "application/zip")},
    ).status_code == 400
    assert client.post(
        f"/api/servers/{sid}/content/upload",
        files={"file": ("Bare.zip", _zip({"x": b"y"}), "application/zip")},
    ).status_code == 400
    serve = f"/api/servers/{sid}/content/{item['id']}/serve"
    assert client.post(serve, json={"enabled": True}).status_code == 200
    assert client.post(serve, json={"enabled": True}).status_code == 200  # already offered
    assert client.post(serve, json={"enabled": False}).status_code == 200
    assert client.post(serve, json={"enabled": False}).status_code == 200  # none offered
    assert _events(timeline, sid) == [
        ("content_changed", "Uploaded resource pack Nice pack", True),
        ("pack_offered", "Resource pack offered: Nice pack", True),
        ("pack_offered", "Resource pack offer cleared", True),
    ]


def test_vanilla_tweaks_unchanged_selection_records_nothing(
    client, timeline, tmp_path, monkeypatch
):
    from lectern.content import resourcepacks as rp
    from lectern.providers import vanillatweaks as vt

    async def generate(packs, mc_version, pack_type="resourcepacks"):
        return "http://fake-vt/pack.zip"

    async def download(url, dest: Path, **kw):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_pack("VT"))
        return dest

    monkeypatch.setattr(vt, "generate", generate)
    monkeypatch.setattr(rp, "download_file", download)
    sid = _installed(client, timeline, tmp_path / "srv")
    selection = {"packs": {"aesthetic": ["fancy-leaves"]}}
    assert client.post(f"/api/servers/{sid}/vanillatweaks", json=selection).status_code == 201
    assert client.post(f"/api/servers/{sid}/vanillatweaks", json=selection).status_code == 201
    assert _events(timeline, sid) == [
        ("content_changed", "Installed Vanilla Tweaks resourcepacks (1 item)", True)
    ]


def test_modpack_import_counts_items(client, timeline, tmp_path, monkeypatch):
    from lectern.content import mrpack
    from lectern.servers.types import FabricType, JarSpec

    async def download(url, dest: Path, *, expected_hash=None, hash_algo="sha512"):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x")
        return dest

    async def resolve_jar(self, mc_version, loader_version=None):
        return JarSpec(url="http://fake/l.jar", jar_name="l.jar", loader_version=loader_version)

    monkeypatch.setattr(mrpack, "download_file", download)
    monkeypatch.setattr(FabricType, "resolve_jar", resolve_jar)
    sid, _ = _fabric(client, timeline, tmp_path)
    index = {
        "game": "minecraft", "name": "Pack", "versionId": "2.1",
        "dependencies": {"minecraft": "1.20.1", "fabric-loader": "0.15.0"},
        "files": [
            {"path": f"mods/{n}.jar", "hashes": {"sha512": n}, "downloads": [f"http://f/{n}"]}
            for n in ("a", "b")
        ],
    }
    data = _zip({"modrinth.index.json": json.dumps(index).encode()})
    resp = client.post(f"/api/servers/{sid}/modpack",
                       files={"file": ("p.mrpack", data, "application/zip")})
    assert resp.status_code == 200, resp.text
    assert _events(timeline, sid) == [
        ("content_changed", "Imported modpack Pack 2.1: 2 items", True)
    ]


# --- properties and settings ----------------------------------------------------------


def test_properties_change_names_keys_never_values(client, timeline, tmp_path):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "server.properties").write_text("motd=OLD-MOTD-VALUE\nview-distance=10\n")
    resp = client.patch(
        f"/api/servers/{sid}/properties",
        json={"view-distance": 12, "motd": "NEW-MOTD-VALUE",
              "rcon.password": "not-a-real-password-123"},
    )
    assert resp.status_code == 200, resp.text
    assert _events(timeline, sid) == [
        ("properties_changed", "Properties changed: motd, rcon.password, view-distance",
         True)
    ]
    stored = _all_columns(timeline)
    for value in ("OLD-MOTD-VALUE", "NEW-MOTD-VALUE", "not-a-real-password-123"):
        assert value not in stored


def test_properties_no_op_and_refused_record_nothing(client, timeline, tmp_path):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "server.properties").write_text("motd=same\n")
    assert client.patch(f"/api/servers/{sid}/properties", json={"motd": "same"}) \
        .status_code == 200
    assert client.patch(f"/api/servers/{sid}/properties", json={"view-distance": "far"}) \
        .status_code == 422
    assert _events(timeline, sid) == []


def test_settings_change_names_fields_and_touches_files_only_for_the_port(
    client, timeline, tmp_path
):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "server.properties").write_text("server-port=25565\n")
    other = _installed(client, timeline, tmp_path / "other", name="Taken")
    base = f"/api/servers/{sid}"
    assert client.patch(base, json={"name": "Renamed", "memory_mb": 4096}).status_code == 200
    assert client.patch(base, json={"port": 25570, "jvm_args": "-Dx=secret-flag"}) \
        .status_code == 200
    assert client.patch(base, json={"name": "Renamed", "memory_mb": 4096}).status_code == 200
    assert client.patch(base, json={"name": "Taken"}).status_code == 409
    assert client.patch(base, json={"memory_mb": 1}).status_code == 422
    assert _events(timeline, sid) == [
        ("settings_changed", "Settings changed: name, memory", False),
        ("settings_changed", "Settings changed: port, JVM arguments", True),
    ]
    assert "secret-flag" not in _all_columns(timeline)
    assert _events(timeline, other) == []


def test_eula_recorded_once(client, timeline, tmp_path):
    sid = _installed(client, timeline, tmp_path / "srv")
    assert client.post(f"/api/servers/{sid}/eula").status_code == 200
    assert client.post(f"/api/servers/{sid}/eula").status_code == 200
    assert _events(timeline, sid) == [("eula_accepted", "EULA accepted", True)]


def test_world_import_recorded_and_refused_import_not(client, timeline, tmp_path):
    sid = _installed(client, timeline, tmp_path / "srv")
    bad = _zip({"readme.txt": b"no world"})
    assert client.post(f"/api/servers/{sid}/world",
                       files={"file": ("w.zip", bad, "application/zip")}).status_code == 400
    good = _zip({"Map/level.dat": b"L", "Map/region/r.mca": b"R"})
    assert client.post(f"/api/servers/{sid}/world",
                       files={"file": ("w.zip", good, "application/zip")}).status_code == 200
    assert _events(timeline, sid) == [
        ("world_imported", "World imported (2 files, 0 skipped)", True)
    ]


# --- version change, clone, creation -------------------------------------------------


@pytest.fixture
def provision_fake(monkeypatch):
    from lectern.servers import version_change as vc

    # "fail": None, or the provision step that raises ("resolving" fails
    # before any write, install.STEP_DOWNLOADING_JAR after the jar started).
    state: dict[str, str | None] = {"fail": None}

    async def provision(server, *, mc_version, loader_version, emit=None):
        for step in ("resolving", install.STEP_DOWNLOADING_JAR):
            if emit is not None:
                emit(step, "…")
            if state["fail"] == step:
                raise ValueError(f"failed while {step}")
        server.mc_version = mc_version
        if loader_version is not None:
            server.loader_version = loader_version
        return Path(server.path)

    async def releases():
        return ["1.21", "1.20.1"]

    monkeypatch.setattr(install, "provision", provision)
    monkeypatch.setattr(vc.mojang, "list_release_versions", releases)
    return state


def test_provision_reports_the_jar_step_before_its_first_write(monkeypatch, tmp_path):
    """The version change marks its probe on ``install.STEP_DOWNLOADING_JAR``
    (servers/version_change.py); the real provision must report that step
    before it writes in the server directory, or a failed download would
    record no change_failed."""
    from lectern.providers import adoptium, mojang

    steps: list[str] = []
    seen_at_write: list[list[str]] = []

    async def jar_url(version):
        return "https://example.invalid/server.jar"

    async def jar_sha1(version):
        return "abc123"

    async def java_major(version):
        return 21

    async def ensure_java(major, java_dir):
        return tmp_path / "java"

    async def download_file(url, dest, *, expected_hash=None, hash_algo="sha1"):
        seen_at_write.append(list(steps))
        dest.write_bytes(b"jar")

    monkeypatch.setattr(mojang, "get_server_jar_url", jar_url)
    monkeypatch.setattr(mojang, "get_server_jar_sha1", jar_sha1)
    monkeypatch.setattr(mojang, "get_java_major", java_major)
    monkeypatch.setattr(adoptium, "ensure_java", ensure_java)
    monkeypatch.setattr(install, "download_file", download_file)
    server = Server(name="prov", type="vanilla", mc_version="1.20.1", port=25990)
    server_dir = asyncio.run(
        install.provision(
            server, mc_version="1.21", loader_version=None,
            emit=lambda step, _message: steps.append(step),
        )
    )
    try:
        assert seen_at_write == [["resolving", "installing-java", install.STEP_DOWNLOADING_JAR]]
        assert (server_dir / "server.jar").read_bytes() == b"jar"
        assert server.mc_version == "1.21"
    finally:
        shutil.rmtree(server_dir, ignore_errors=True)


def test_version_change_and_loader_update(client, timeline, tmp_path, provision_fake):
    sid, _ = _fabric(client, timeline, tmp_path)
    with Session(timeline) as s:
        server = s.get(Server, sid)
        server.loader_version = "0.15.0"
        s.add(server)
        s.commit()
    url = f"/api/servers/{sid}/version"
    assert client.post(url, json={"mc_version": "1.20.1", "loader_version": "0.16.0",
                                  "backup_first": False}).status_code == 200
    assert client.post(url, json={"mc_version": "1.21", "backup_first": False}) \
        .status_code == 200
    assert client.post(url, json={"mc_version": "1.20.1", "backup_first": False}) \
        .status_code == 400  # a downgrade: refused before anything
    assert _events(timeline, sid) == [
        ("version_changed", "Loader updated on 1.20.1: 0.15.0 → 0.16.0", True),
        ("version_changed", "Version changed: 1.20.1 → 1.21", True),
    ]


def test_version_change_failing_during_provision(client, timeline, tmp_path, provision_fake):
    sid, _ = _fabric(client, timeline, tmp_path)
    url = f"/api/servers/{sid}/version"
    # A loader build or version that does not resolve: refused before any write.
    provision_fake["fail"] = "resolving"
    assert client.post(url, json={"mc_version": "1.21", "backup_first": False}) \
        .status_code == 502
    assert _events(timeline, sid) == []
    # The jar download (the first write in the server directory) fails.
    provision_fake["fail"] = install.STEP_DOWNLOADING_JAR
    assert client.post(url, json={"mc_version": "1.21", "backup_first": False}) \
        .status_code == 502
    assert _events(timeline, sid) == [
        ("change_failed", "Version change failed partway: failed while downloading-jar", True)
    ]


def test_running_server_version_change_records_nothing(
    client, timeline, tmp_path, provision_fake, monkeypatch
):
    sid, _ = _fabric(client, timeline, tmp_path)
    monkeypatch.setattr(manager, "is_running", lambda server_id: True)
    resp = client.post(f"/api/servers/{sid}/version",
                       json={"mc_version": "1.21", "backup_first": False})
    assert resp.status_code == 409
    assert _events(timeline, sid) == []


def test_clone_records_its_origin_on_the_clone_only(client, timeline, tmp_path):
    srv = tmp_path / "src"
    sid = _installed(client, timeline, srv, name="Origin")
    (srv / "server.properties").write_text("server-port=25565\n")
    resp = client.post(f"/api/servers/{sid}/clone", json={"name": "Copy"})
    assert resp.status_code == 201, resp.text
    clone_id = resp.json()["id"]
    assert _events(timeline, clone_id) == [("server_cloned", "Cloned from Origin", True)]
    assert _events(timeline, sid) == []


def test_finished_install_records_server_created(timeline, tmp_path, monkeypatch):
    from lectern.db import engine as app_engine
    from lectern.db import init_db

    init_db()
    with Session(app_engine) as s:
        server = Server(name="fresh", type="vanilla", mc_version="1.21.4")
        s.add(server)
        s.commit()
        sid = server.id

    async def provision(server, *, mc_version, loader_version, emit=None):
        d = tmp_path / server.id
        d.mkdir(parents=True, exist_ok=True)
        server.path, server.server_jar, server.java_path = str(d), "server.jar", "/j"
        return d

    async def failing(server, *, mc_version, loader_version, emit=None):
        raise RuntimeError("download failed")

    try:
        monkeypatch.setattr(install, "provision", failing)
        asyncio.run(install.install_server(sid))
        assert _events(timeline, sid) == []
        monkeypatch.setattr(install, "provision", provision)
        asyncio.run(install.install_server(sid))
        assert _events(timeline, sid) == [
            ("server_created", "Created (vanilla, 1.21.4)", True)
        ]
    finally:
        with Session(app_engine) as s:
            row = s.get(Server, sid)
            if row is not None:
                s.delete(row)
                s.commit()


# --- player lists and kicks -------------------------------------------------------------


def _register(timeline) -> None:
    with Session(timeline) as s:
        s.add(Player(uuid=NOTCH, name="Notch"))
        s.commit()


def test_list_changes_by_file_edit(client, timeline, tmp_path):
    sid = _installed(client, timeline, tmp_path / "srv")
    base = f"/api/servers/{sid}/playerlists"
    assert client.post(f"{base}/whitelist", json={"uuid": NOTCH}).status_code == 404
    _register(timeline)
    assert client.post(f"{base}/whitelist", json={"uuid": NOTCH}).status_code == 200
    assert client.post(f"{base}/whitelist", json={"uuid": NOTCH}).status_code == 200  # no-op
    assert client.post(f"{base}/ops", json={"uuid": NOTCH}).status_code == 200
    assert client.post(f"{base}/banned", json={"uuid": NOTCH, "reason": "griefing\nhard"}) \
        .status_code == 200
    assert client.delete(f"{base}/whitelist/{NOTCH}").status_code == 200
    assert client.delete(f"{base}/whitelist/{NOTCH}").status_code == 200  # absent: no-op
    assert client.delete(f"{base}/ops/{NOTCH}").status_code == 200
    assert client.delete(f"{base}/banned/{NOTCH}").status_code == 200
    assert client.post(f"{base}/nonsense", json={"uuid": NOTCH}).status_code == 404
    assert _events(timeline, sid) == [
        ("playerlist_changed", "Whitelisted Notch", True),
        ("playerlist_changed", "Opped Notch", True),
        ("playerlist_changed", "Banned Notch: griefing hard", True),
        ("playerlist_changed", "Removed Notch from the whitelist", True),
        ("playerlist_changed", "De-opped Notch", True),
        ("playerlist_changed", "Pardoned Notch", True),
    ]


def test_list_change_through_the_console_is_not_a_console_command(
    client, timeline, tmp_path, monkeypatch
):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    with Session(timeline) as s:
        server = s.get(Server, sid)
        server.status = "running"
        s.add(server)
        s.commit()
    _register(timeline)
    sent: list[str] = []

    async def send(server_id, command):
        sent.append(command)
        (srv / "whitelist.json").write_text(json.dumps([{"uuid": NOTCH, "name": "Notch"}]))

    monkeypatch.setattr(manager, "is_running", lambda server_id: True)
    monkeypatch.setattr(manager, "send", send)
    resp = client.post(f"/api/servers/{sid}/playerlists/whitelist", json={"uuid": NOTCH})
    assert resp.status_code == 200
    assert sent == ["whitelist add Notch"]
    assert _events(timeline, sid) == [("playerlist_changed", "Whitelisted Notch", True)]


class _Proc:
    def __init__(self) -> None:
        from lectern.servers.roster import Roster

        self.roster = Roster()
        self.msmp = None
        for name, conn in (("Notch", "/192.0.2.7:1"), ("bot_farm", "local")):
            self.roster.feed(f"{PREFIX}{name}[{conn}] logged in with entity id 1 at (0, 0, 0)")
            self.roster.feed(f"{PREFIX}{name} joined the game")


def _kick_setup(client, timeline, tmp_path, monkeypatch) -> tuple[str, list[str]]:
    sid = _installed(client, timeline, tmp_path / "srv")
    proc = _Proc()
    monkeypatch.setattr(manager, "get_process", lambda server_id: proc)
    sent: list[str] = []

    async def send(server_id, command):
        sent.append(command)
        proc.roster.feed(f"{PREFIX}{command.split()[1]} left the game")

    monkeypatch.setattr(manager, "send", send)
    return sid, sent


def test_kick_records_name_and_reason(client, timeline, tmp_path, monkeypatch):
    sid, sent = _kick_setup(client, timeline, tmp_path, monkeypatch)
    base = f"/api/servers/{sid}/players/online"
    assert client.post(f"{base}/Ghost/kick", json={}).status_code == 404
    assert client.post(f"{base}/bot_farm/kick", json={}).status_code == 200
    long_reason = "r" * 5000
    assert client.post(f"{base}/Notch/kick", json={"reason": long_reason}).status_code == 200
    assert sent == ["player bot_farm kill", f"kick Notch {long_reason}"]  # sent whole
    rows = _events(timeline, sid)
    assert rows[0] == ("player_kicked", "Kicked bot_farm (bot)", False)
    kind, message, touches = rows[1]
    assert (kind, touches) == ("player_kicked", False)
    expected = f"Kicked Notch: {long_reason}"
    assert message == expected[:4000] + f" (+{len(expected) - 4000} more characters)"
    assert len(rows) == 2


def test_kick_of_a_stopped_server_records_nothing(client, timeline, tmp_path):
    sid = _installed(client, timeline, tmp_path / "srv")
    resp = client.post(f"/api/servers/{sid}/players/online/Notch/kick", json={})
    assert resp.status_code == 409
    assert _events(timeline, sid) == []


# --- proxy links -----------------------------------------------------------------------


def _velocity_pair(client, timeline, tmp_path, backend_port=25601) -> tuple[str, str]:
    from lectern.servers import velocity

    proxy = _installed(client, timeline, tmp_path / "proxy", name="Gate", type_="velocity",
                       mc="3.4.0", port=25565)
    velocity.write_initial_config(tmp_path / "proxy", port=25565)
    backend = _installed(client, timeline, tmp_path / "world", name="World", port=backend_port)
    (tmp_path / "world" / "server.properties").write_text(
        f"online-mode=true\nserver-port={backend_port}\n"
    )
    return proxy, backend


def test_proxy_link_records_on_every_server_it_changes(client, timeline, tmp_path):
    proxy, backend = _velocity_pair(client, timeline, tmp_path)
    url = f"/api/servers/{proxy}/proxy"
    assert client.put(url, json={"server_ids": [backend]}).status_code == 200
    assert client.put(url, json={"server_ids": [backend]}).status_code == 200  # same again
    assert client.put(url, json={"server_ids": []}).status_code == 200
    assert _events(timeline, proxy) == [
        ("proxy_linked", "Proxy links: World", True),
        ("proxy_linked", "Proxy links: none", True),
    ]
    assert _events(timeline, backend) == [
        ("proxy_linked", "Linked to proxy Gate", True),
        ("proxy_linked", "Unlinked from proxy Gate", True),
    ]


def test_proxy_link_failing_after_a_move_records_the_move(client, timeline, tmp_path):
    proxy, backend = _velocity_pair(client, timeline, tmp_path, backend_port=25565)
    resp = client.put(f"/api/servers/{proxy}/proxy",
                      json={"server_ids": [backend, "no-such-server"]})
    assert resp.status_code == 404
    assert _events(timeline, backend) == [
        ("proxy_linked", "Linked to proxy Gate (port moved 25565 → 25600)", True)
    ]
    assert _events(timeline, proxy) == []


def _refuse_properties_write(monkeypatch, key: str) -> None:
    """``edit_properties`` refuses (as for a server.properties symlinked out of
    the server directory) any edit setting ``key``; other edits go through."""
    from lectern.servers import properties as props

    real = props.edit_properties

    async def edit(server_dir, changes):
        if key in changes:
            raise props.PropertiesPathError("server.properties points outside")
        return await real(server_dir, changes)

    monkeypatch.setattr(props, "edit_properties", edit)


def test_proxy_link_whose_port_move_is_refused_records_nothing(
    client, timeline, tmp_path, monkeypatch
):
    proxy, backend = _velocity_pair(client, timeline, tmp_path, backend_port=25565)
    _refuse_properties_write(monkeypatch, "server-port")
    resp = client.put(f"/api/servers/{proxy}/proxy", json={"server_ids": [backend]})
    assert resp.status_code == 400
    assert "server-port=25565" in (tmp_path / "world" / "server.properties").read_text()
    assert _events(timeline) == []


def test_proxy_link_whose_offline_mode_write_is_refused_records_only_the_move(
    client, timeline, tmp_path, monkeypatch
):
    proxy, backend = _velocity_pair(client, timeline, tmp_path, backend_port=25565)
    _refuse_properties_write(monkeypatch, "online-mode")
    resp = client.put(f"/api/servers/{proxy}/proxy", json={"server_ids": [backend]})
    assert resp.status_code == 400
    text = (tmp_path / "world" / "server.properties").read_text()
    assert "server-port=25600" in text and "online-mode=true" in text
    assert _events(timeline, backend) == [
        ("proxy_linked", "Port moved 25565 → 25600 for proxy Gate", True)
    ]
    assert _events(timeline, proxy) == []


def test_proxy_link_refused_at_its_first_write_records_nothing(
    client, timeline, tmp_path, monkeypatch
):
    proxy, backend = _velocity_pair(client, timeline, tmp_path)
    _refuse_properties_write(monkeypatch, "online-mode")
    resp = client.put(f"/api/servers/{proxy}/proxy", json={"server_ids": [backend]})
    assert resp.status_code == 400
    assert _events(timeline) == []


# --- schedules and backups ---------------------------------------------------------------


def test_schedule_crud_records_changes(client, timeline, tmp_path):
    sid = _installed(client, timeline, tmp_path / "srv")
    base = f"/api/servers/{sid}/schedules"
    assert client.post(base, json={"action": "restart", "cron": "nope"}).status_code == 422
    assert client.post(base, json={"action": "command", "cron": "0 4 * * *"}).status_code \
        == 422
    created = client.post(base, json={"action": "restart", "cron": "0 4 * * *"}).json()
    one = f"{base}/{created['id']}"
    assert client.patch(one, json={"cron": "0 4 * * *"}).status_code == 200  # unchanged
    assert client.patch(one, json={"cron": "0 5 * * *", "enabled": False}).status_code == 200
    assert client.delete(one).status_code == 204
    assert _events(timeline, sid) == [
        ("schedule_changed", "Schedule created: restart (0 4 * * *)", False),
        ("schedule_changed", "Schedule changed: restart (0 5 * * *): cron, enabled", False),
        ("schedule_changed", "Schedule deleted: restart (0 5 * * *)", False),
    ]


def test_backup_deletion_recorded(client, timeline, tmp_path):
    sid = _installed(client, timeline, tmp_path / "srv")
    with Session(timeline) as s:
        backup = Backup(server_id=sid, filename="srv-2026.zip")
        s.add(backup)
        s.commit()
        backup_id = backup.id
    assert client.delete(f"/api/servers/{sid}/backups/{backup_id}").status_code == 204
    assert _events(timeline, sid) == [("backup_deleted", "srv-2026.zip", False)]


# --- console -------------------------------------------------------------------------------


def test_console_records_commands_the_running_server_accepted(
    client, timeline, tmp_path, monkeypatch
):
    sid = _installed(client, timeline, tmp_path / "srv")
    sent: list[str] = []

    async def send(server_id, command):
        sent.append(command)

    monkeypatch.setattr(manager, "send", send)
    long = "say " + "x" * 9996
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        for text in ("list", "   ", "", long):
            ws.send_text(text)
    assert sent == ["list", "   ", "", long]  # all forwarded, whole
    rows = _events(timeline, sid)
    assert rows[0] == ("console_command", "list", None)
    assert rows[1][1] == long[:4000] + " (+6000 more characters)"
    assert len(rows) == 2


def test_console_for_a_stopped_or_unknown_server_records_nothing(client, timeline, tmp_path):
    sid = _installed(client, timeline, tmp_path / "srv")
    for target in (sid, "no-such-server"):
        with client.websocket_connect(f"/ws/servers/{target}/console") as ws:
            ws.send_text("op Steve")
            ws.send_text("list")
    assert _events(timeline) == []


def _console_server(client, timeline, tmp_path, monkeypatch, *, type_="vanilla", mc="1.21"):
    """An installed server whose fake process applies list commands the way
    Minecraft does: it rewrites the list file when it runs the command. The
    last item lists one entry per list watch that ended."""
    from lectern.servers import typed_commands

    monkeypatch.setattr(typed_commands, "POLL", 0.01)
    monkeypatch.setattr(typed_commands, "APPLY_TIMEOUT", 0.1)
    watched: list[None] = []
    real_watch = typed_commands.record_list_changes

    async def counted_watch(*args, **kwargs):
        await real_watch(*args, **kwargs)
        watched.append(None)

    monkeypatch.setattr(typed_commands, "record_list_changes", counted_watch)
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv, type_=type_, mc=mc)
    sent: list[str] = []
    applied = {
        "whitelist add Steve": ("whitelist", True),
        "op Steve": ("ops", True),
        "/deop Steve": ("ops", False),
        "ban Steve griefing again": ("banned", True),
        "pardon Steve": ("banned", False),
    }

    async def send(server_id, command):
        sent.append(command)
        for line in command.split("\n"):
            if line in applied:
                kind, adds = applied[line]
                (srv / _LIST_FILES[kind]).write_text(json.dumps([_STEVE] if adds else []))

    monkeypatch.setattr(manager, "send", send)
    return sid, srv, sent, watched


_LIST_FILES = {"whitelist": "whitelist.json", "ops": "ops.json", "banned": "banned-players.json"}
_STEVE = {"uuid": "8667ba71-b85a-4004-af54-457a9734eed7", "name": "Steve"}


def _wait_for_watches(watched: list[None], count: int) -> None:
    """Wait (bounded) until ``count`` list watches ended. The test client
    cancels the socket's handler as soon as the block exits, so a list change
    still being confirmed must be awaited inside the block. Nothing reads the
    database meanwhile: the in-memory engine's one connection is shared with
    the handler's thread, and a read there could roll back its insert."""
    deadline = time.monotonic() + 5
    while len(watched) < count and time.monotonic() < deadline:
        time.sleep(0.01)


def test_typed_list_commands_are_changes_not_console_commands(
    client, timeline, tmp_path, monkeypatch
):
    sid, srv, sent, watched = _console_server(client, timeline, tmp_path, monkeypatch)
    (srv / "ops.json").write_text("[]")
    typed = ["whitelist add Steve", "op Steve", "/deop Steve", "ban Steve griefing again",
             "pardon Steve"]
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        for number, text in enumerate(typed, start=1):
            ws.send_text(text)
            _wait_for_watches(watched, number)
    assert sent == typed  # every command still sent as typed
    assert _events(timeline, sid) == [
        ("playerlist_changed", "Whitelisted Steve", True),
        ("playerlist_changed", "Opped Steve", True),
        ("playerlist_changed", "De-opped Steve", True),
        ("playerlist_changed", "Banned Steve: griefing again", True),
        ("playerlist_changed", "Pardoned Steve", True),
    ]


def test_typed_list_command_the_server_did_not_confirm_stays_a_console_command(
    client, timeline, tmp_path, monkeypatch
):
    """A refused command, or one the server applies after the timeout, is
    kept as the console text it was: it never vanishes from the timeline."""
    sid, _, sent, watched = _console_server(client, timeline, tmp_path, monkeypatch)
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("say hi\nwhitelist add Nobody\nop Steve\nban Nobody")
        _wait_for_watches(watched, 1)
    assert sent == ["say hi\nwhitelist add Nobody\nop Steve\nban Nobody"]
    assert _events(timeline, sid) == [
        ("console_command", "say hi", None),
        ("playerlist_changed", "Opped Steve", True),
        # Whitelist and banned lists left alone by the server: both lines, in order.
        ("console_command", "whitelist add Nobody\nban Nobody", None),
    ]


def test_typed_list_command_applied_after_seconds_is_still_a_change(
    timeline, tmp_path, monkeypatch
):
    """A server that saves the list well after the 2 s of the Players tab's
    apply timeout (a slow Mojang lookup, a lagging server) is still seen."""
    from lectern.servers import typed_commands

    monkeypatch.setattr(typed_commands, "POLL", 0.01)
    monkeypatch.setattr(typed_commands, "APPLY_TIMEOUT", 1.0)
    typed = typed_commands.inspect("sid-slow", tmp_path, "whitelist add Steve")

    async def scenario() -> None:
        watch = asyncio.create_task(
            typed_commands.record_list_changes("sid-slow", tmp_path, typed, console_fallback=True)
        )
        await asyncio.sleep(0.3)  # thirty polls with nothing changed
        (tmp_path / "whitelist.json").write_text(json.dumps([_STEVE]))
        await watch

    asyncio.run(scenario())
    assert typed_commands.APPLY_TIMEOUT == 1.0
    assert _events(timeline, "sid-slow") == [("playerlist_changed", "Whitelisted Steve", True)]


def test_typed_list_commands_wait_longer_than_the_players_tab_by_default():
    from lectern.api import players as players_api
    from lectern.servers import typed_commands

    assert typed_commands.APPLY_TIMEOUT >= 5 * players_api._LIVE_APPLY_TIMEOUT


@pytest.fixture
def list_watchers(monkeypatch):
    from lectern.servers import typed_commands

    monkeypatch.setattr(typed_commands, "POLL", 0.01)
    monkeypatch.setattr(typed_commands, "APPLY_TIMEOUT", 1.0)
    return typed_commands


def test_list_watchers_drain_waits_for_the_running_watch(timeline, tmp_path, list_watchers):
    """A socket closed right after a list command still records the change
    (console_ws drains its watches on disconnect)."""
    typed = list_watchers.inspect("sid-drain", tmp_path, "whitelist add Steve")

    async def scenario() -> int:
        watchers = list_watchers.ListWatchers()
        watchers.watch("sid-drain", tmp_path, typed, console_fallback=True)
        running = len(watchers)
        (tmp_path / "whitelist.json").write_text(json.dumps([_STEVE]))  # the server applies it
        await watchers.drain()
        assert len(watchers) == 0
        return running

    assert asyncio.run(scenario()) == 1
    assert _events(timeline, "sid-drain") == [("playerlist_changed", "Whitelisted Steve", True)]


def test_list_watchers_cancel_drops_the_running_watch(timeline, tmp_path, list_watchers):
    """Teardown without a disconnect (app shutdown) cancels the watches: no
    change and no console fallback is recorded for them."""
    typed = list_watchers.inspect("sid-cancel", tmp_path, "op Steve")

    async def scenario() -> None:
        watchers = list_watchers.ListWatchers()
        watchers.watch("sid-cancel", tmp_path, typed, console_fallback=True)
        watchers.cancel()
        # Within the 1 s apply timeout: only a cancelled watch has ended by now.
        await asyncio.wait_for(watchers.drain(), 0.5)
        assert len(watchers) == 0

    asyncio.run(scenario())
    assert _events(timeline, "sid-cancel") == []


def test_a_failing_list_watch_never_raises_or_logs_the_text(
    timeline, tmp_path, list_watchers, monkeypatch, caplog
):
    marker = "not-a-real-password-123"
    typed = list_watchers.inspect("sid-fail", tmp_path, f"ban Steve {marker}")
    assert typed.lists  # a list line, watched

    async def broken(server_dir, typed):
        raise RuntimeError("settle failed")

    monkeypatch.setattr(list_watchers, "_settled_lists", broken)
    caplog.set_level(logging.DEBUG)
    asyncio.run(
        list_watchers.record_list_changes("sid-fail", tmp_path, typed, console_fallback=True)
    )
    assert "typed list change for server sid-fail not recorded" in caplog.text
    assert marker not in caplog.text
    assert _events(timeline, "sid-fail") == []


def test_a_typed_kick_for_a_server_without_a_process_stays_plain_text(tmp_path, list_watchers):
    typed = list_watchers.inspect("sid-no-proc", tmp_path, "kick Steve being rude")
    assert typed.kicks == []
    assert typed.console_text == "kick Steve being rude"


def test_list_watchers_start_nothing_for_text_touching_no_list(tmp_path, list_watchers):
    typed = list_watchers.inspect("sid-none", tmp_path, "say hi")

    async def scenario() -> int:
        watchers = list_watchers.ListWatchers()
        watchers.watch("sid-none", tmp_path, typed, console_fallback=True)
        count = len(watchers)
        await watchers.drain()
        return count

    assert asyncio.run(scenario()) == 0


@pytest.mark.parametrize("mid_write", ["", '[{"uuid": "1111'])
def test_a_list_file_read_mid_rewrite_is_not_taken_for_the_new_state(
    timeline, tmp_path, monkeypatch, mid_write
):
    """Minecraft truncates a list file, then writes it: a poll landing in
    between reads an empty (or partial) file. That read must not be recorded
    as everyone removed."""
    from lectern.servers import playerlists, typed_commands

    monkeypatch.setattr(typed_commands, "POLL", 0.01)
    monkeypatch.setattr(typed_commands, "APPLY_TIMEOUT", 0.5)
    alice = {"uuid": "11111111-1111-1111-1111-111111111111", "name": "Alice"}
    bob = {"uuid": "22222222-2222-2222-2222-222222222222", "name": "Bob"}
    carol = {"uuid": "33333333-3333-3333-3333-333333333333", "name": "Carol"}
    path = tmp_path / "whitelist.json"
    path.write_text(json.dumps([alice, bob]))
    typed = typed_commands.inspect("sid-mid", tmp_path, "whitelist add Carol")
    # The server's save, as one poll sees it (truncated, or half written),
    # then done.
    states = iter([mid_write, json.dumps([alice, bob, carol])])
    real_read = playerlists.read_list

    def read_during_save(server_dir, kind):
        state = next(states, None)
        if state is not None:
            path.write_text(state)
        return real_read(server_dir, kind)

    monkeypatch.setattr(playerlists, "read_list", read_during_save)
    asyncio.run(
        typed_commands.record_list_changes("sid-mid", tmp_path, typed, console_fallback=True)
    )
    assert _events(timeline, "sid-mid") == [("playerlist_changed", "Whitelisted Carol", True)]


def test_an_undecodable_list_file_never_stops_the_typed_command(
    client, timeline, tmp_path, monkeypatch
):
    """A list file that is not UTF-8, or one nested so deep that decoding it
    overflows the stack: the command is still sent and kept as console text."""
    from lectern.servers import playerlists

    sid, srv, sent, _ = _console_server(client, timeline, tmp_path, monkeypatch)
    (srv / "ops.json").write_bytes(b"\xff\xfe[]")
    (srv / "whitelist.json").write_text("[" * 100_000)
    real_load = playerlists._load

    def load(path: Path) -> list[dict]:
        # Whether 100,000 open brackets overflow the stack (RecursionError) or
        # only fail to parse depends on the stack the interpreter runs with,
        # so the overflow is pinned here. The other outcome is the next test.
        if path.name == "whitelist.json":
            raise RecursionError("Stack overflow while decoding a JSON array")
        return real_load(path)

    monkeypatch.setattr(playerlists, "_load", load)
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("op Alex")
        ws.send_text("whitelist add Alex")
        ws.send_text("list")
    assert sent == ["op Alex", "whitelist add Alex", "list"]  # the socket stayed open
    assert _events(timeline, sid) == [
        ("console_command", "op Alex", None),
        ("console_command", "whitelist add Alex", None),
        ("console_command", "list", None),
    ]


def test_an_unparseable_list_file_reads_as_empty_and_its_line_is_kept(
    client, timeline, tmp_path, monkeypatch
):
    """A list file that is not JSON reads as an empty list
    (``playerlists._load``), so its line is watched like any list line. The
    server confirming nothing, the line is kept as console text when the
    watch ends."""
    sid, srv, sent, watched = _console_server(client, timeline, tmp_path, monkeypatch)
    (srv / "whitelist.json").write_text("[[")
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("whitelist add Alex")
        _wait_for_watches(watched, 1)
    assert sent == ["whitelist add Alex"]
    assert _events(timeline, sid) == [("console_command", "whitelist add Alex", None)]


def test_a_list_file_turning_undecodable_never_breaks_the_watch(
    timeline, tmp_path, monkeypatch
):
    from lectern.servers import typed_commands

    monkeypatch.setattr(typed_commands, "POLL", 0.01)
    monkeypatch.setattr(typed_commands, "APPLY_TIMEOUT", 0.05)
    typed = typed_commands.inspect("sid-bad", tmp_path, "op Steve")
    (tmp_path / "ops.json").write_bytes(b"\xff\xfe")
    asyncio.run(
        typed_commands.record_list_changes("sid-bad", tmp_path, typed, console_fallback=True)
    )
    assert _events(timeline, "sid-bad") == [("console_command", "op Steve", None)]


def test_typed_list_command_follows_the_changes_switch_not_the_console_one(
    client, timeline, tmp_path, monkeypatch
):
    from lectern.servers import typed_commands

    sid, srv, _, watched = _console_server(client, timeline, tmp_path, monkeypatch)
    _switch(timeline, "timeline_record_console", 0)
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("list")
        ws.send_text("op Steve")
        _wait_for_watches(watched, 1)
    assert _events(timeline, sid) == [("playerlist_changed", "Opped Steve", True)]
    # Changes off: the typed de-op is applied, sent, and recorded nowhere.
    _switch(timeline, "timeline_record_console", 1)
    _switch(timeline, "timeline_record_changes", 0)
    typed = typed_commands.inspect(sid, srv, "/deop Steve")
    asyncio.run(manager.send(sid, "/deop Steve"))
    asyncio.run(typed_commands.record_list_changes(sid, srv, typed, console_fallback=True))
    assert json.loads((srv / "ops.json").read_text()) == []
    assert _events(timeline, sid) == [("playerlist_changed", "Opped Steve", True)]


def test_typed_message_mixing_lines_splits_console_text_from_changes(
    client, timeline, tmp_path, monkeypatch
):
    sid, _, sent, watched = _console_server(client, timeline, tmp_path, monkeypatch)
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("say hi\nop Steve\nlist")
        _wait_for_watches(watched, 1)
    assert sent == ["say hi\nop Steve\nlist"]
    assert _events(timeline, sid) == [
        ("console_command", "say hi\nlist", None),
        ("playerlist_changed", "Opped Steve", True),
    ]


@pytest.mark.parametrize("text", ["whitelist on", "BAN Steve", "whitelist", "op", "banlist"])
def test_typed_lines_that_change_no_list_stay_console_commands(
    client, timeline, tmp_path, monkeypatch, text
):
    sid, _, _, _ = _console_server(client, timeline, tmp_path, monkeypatch)
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text(text)
    assert _events(timeline, sid) == [("console_command", text, None)]


def test_typed_kick_of_an_online_player_is_player_kicked(
    client, timeline, tmp_path, monkeypatch
):
    """A kick naming a player online is a Change; any other kick (an offline
    name, a selector such as @a kicking everyone) stays console text."""
    sid, _, sent, _ = _console_server(client, timeline, tmp_path, monkeypatch)
    proc = _Proc()
    monkeypatch.setattr(manager, "get_process", lambda server_id: proc)
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        for text in ("kick notch  go away ", "kick bot_farm", "kick Nobody", "kick @a"):
            ws.send_text(text)
    assert len(sent) == 4
    assert _events(timeline, sid) == [
        ("player_kicked", "Kicked Notch: go away", False),
        ("player_kicked", "Kicked bot_farm (bot)", False),
        ("console_command", "kick Nobody", None),
        ("console_command", "kick @a", None),
    ]


def test_typed_list_command_on_a_proxy_stays_a_console_command(
    client, timeline, tmp_path, monkeypatch
):
    sid, _, _, _ = _console_server(
        client, timeline, tmp_path, monkeypatch, type_="velocity", mc="3.4.0"
    )
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("op Steve")
    assert _events(timeline, sid) == [("console_command", "op Steve", None)]


# --- schedule runs ---------------------------------------------------------------------------


def _schedule_row(**fields) -> tuple[str, str]:
    from lectern.db import engine as app_engine
    from lectern.db import init_db
    from lectern.models import Schedule

    init_db()
    with Session(app_engine) as s:
        server = Server(name="run-t", mc_version="1.21")
        s.add(server)
        s.commit()
        schedule = Schedule(server_id=server.id, cron="* * * * *", **fields)
        s.add(schedule)
        s.commit()
        return server.id, schedule.id


def _drop_schedule_rows(server_id: str) -> None:
    from lectern.db import engine as app_engine
    from lectern.models import Schedule

    with Session(app_engine) as s:
        for row in s.exec(select(Schedule).where(Schedule.server_id == server_id)).all():
            s.delete(row)
        server = s.get(Server, server_id)
        if server is not None:
            s.delete(server)
        s.commit()


@pytest.mark.parametrize(
    ("action", "method", "what"),
    [("start", "start", "Start"), ("stop", "stop", "Stop"), ("restart", "restart", "Restart")],
)
def test_each_successful_run_records_what_ran(timeline, monkeypatch, action, method, what):
    from lectern.scheduler import scheduler_service

    sid, schedule_id = _schedule_row(action=action)

    async def ok(server_id):
        events.record(server_id, "started" if method != "stop" else "stopped")

    monkeypatch.setattr(manager, method, ok)
    try:
        asyncio.run(scheduler_service._fire(schedule_id))
    finally:
        _drop_schedule_rows(sid)
    kinds = [(k, m) for k, m, _ in _events(timeline, sid)]
    assert kinds[-1] == ("schedule_ran", what)
    assert kinds[0][0] in ("started", "stopped")  # the action's own event stays


def test_command_run_records_the_command_and_no_console_command(timeline, monkeypatch):
    from lectern.scheduler import scheduler_service

    sid, schedule_id = _schedule_row(action="command", command="say nightly")
    sent: list[str] = []

    async def send(server_id, command):
        sent.append(command)

    monkeypatch.setattr(manager, "send", send)
    try:
        asyncio.run(scheduler_service._fire(schedule_id))
    finally:
        _drop_schedule_rows(sid)
    assert sent == ["say nightly"]
    assert _events(timeline, sid) == [("schedule_ran", "Command: say nightly", None)]


def _fire_and_watch(schedule_id: str) -> None:
    """Fire a schedule and wait for the list watches it started, in one loop."""
    from lectern.scheduler import scheduler_service

    async def run() -> None:
        await scheduler_service._fire(schedule_id)
        await scheduler_service._watchers.drain()

    asyncio.run(run())


def _installed_schedule(tmp_path: Path, command: str, *, type_: str = "vanilla"):
    from lectern.db import engine as app_engine

    sid, schedule_id = _schedule_row(action="command", command=command)
    with Session(app_engine) as s:
        server = s.get(Server, sid)
        server.path = str(tmp_path)
        server.type = type_
        s.add(server)
        s.commit()
    return sid, schedule_id


def test_command_run_with_list_and_kick_lines_records_changes(
    timeline, tmp_path, monkeypatch
):
    """A scheduled whitelist/ban/kick is a Change too (user decision 4,
    whichever channel carried it); the whole command stays in schedule_ran."""
    from lectern.servers import typed_commands

    monkeypatch.setattr(typed_commands, "POLL", 0.01)
    monkeypatch.setattr(typed_commands, "APPLY_TIMEOUT", 0.1)
    command = "whitelist add Steve\nban Griefer\nkick Notch nightly reset\nsay done"
    sid, schedule_id = _installed_schedule(tmp_path, command)
    proc = _Proc()
    monkeypatch.setattr(manager, "get_process", lambda server_id: proc)
    sent: list[str] = []

    async def send(server_id, text):
        sent.append(text)  # the server applies the whitelist line, refuses the ban
        (tmp_path / "whitelist.json").write_text(json.dumps([_STEVE]))

    monkeypatch.setattr(manager, "send", send)
    try:
        _fire_and_watch(schedule_id)
    finally:
        _drop_schedule_rows(sid)
    assert sent == [command]
    rows = _events(timeline, sid)
    assert sorted(rows, key=lambda r: r[0]) == [
        ("player_kicked", "Kicked Notch: nightly reset", False),
        ("playerlist_changed", "Whitelisted Steve", True),
        ("schedule_ran", f"Command: {command}", None),
    ]  # the refused ban: no change, and no console_command (it is in schedule_ran)


def test_command_run_list_change_follows_the_changes_switch_not_the_schedules_one(
    timeline, tmp_path, monkeypatch
):
    from lectern.servers import typed_commands

    monkeypatch.setattr(typed_commands, "POLL", 0.01)
    monkeypatch.setattr(typed_commands, "APPLY_TIMEOUT", 0.1)
    _switch(timeline, "timeline_record_schedules", 0)
    sid, schedule_id = _installed_schedule(tmp_path, "op Steve")

    async def send(server_id, text):
        (tmp_path / "ops.json").write_text(json.dumps([_STEVE]))

    monkeypatch.setattr(manager, "send", send)
    try:
        _fire_and_watch(schedule_id)
    finally:
        _drop_schedule_rows(sid)
    assert _events(timeline, sid) == [("playerlist_changed", "Opped Steve", True)]


def test_command_run_on_a_proxy_records_only_schedule_ran(timeline, tmp_path, monkeypatch):
    sid, schedule_id = _installed_schedule(tmp_path, "op Steve", type_="velocity")

    async def send(server_id, text):
        (tmp_path / "ops.json").write_text(json.dumps([_STEVE]))

    monkeypatch.setattr(manager, "send", send)
    try:
        _fire_and_watch(schedule_id)
    finally:
        _drop_schedule_rows(sid)
    assert _events(timeline, sid) == [("schedule_ran", "Command: op Steve", None)]


def test_failed_run_records_schedule_failed_only(timeline):
    from lectern.scheduler import scheduler_service

    sid, schedule_id = _schedule_row(action="command", command="say hi")  # not running
    try:
        asyncio.run(scheduler_service._fire(schedule_id))
    finally:
        _drop_schedule_rows(sid)
    assert _events(timeline, sid) == [
        ("schedule_failed", "command: Server is not running", None)
    ]


def test_run_of_an_unknown_action_records_schedule_failed_only(timeline):
    """A row whose action this build does not know (written by a newer one)
    fails its run instead of reporting it as ran."""
    from lectern.scheduler import scheduler_service

    sid, schedule_id = _schedule_row(action="hibernate")
    try:
        asyncio.run(scheduler_service._fire(schedule_id))
    finally:
        _drop_schedule_rows(sid)
    assert _events(timeline, sid) == [
        ("schedule_failed", "hibernate: Unknown schedule action: hibernate", None)
    ]


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        (
            content.UpdateRun(summaries=["Sodium 1.0 → 2.0"], applied=1),
            [("mods_updated", "Sodium 1.0 → 2.0", True),
             ("schedule_ran", "Mod update: Sodium 1.0 → 2.0", None)],
        ),
        (
            content.UpdateRun(summaries=[], applied=0),
            [("schedule_ran", "Mod update: everything up to date", None)],
        ),
        (
            content.UpdateRun(summaries=["Sodium: update failed (x)"], applied=0,
                              failed_partway=1, failed=1),
            [("mods_updated", "Sodium: update failed (x)", True),
             ("schedule_failed", "update_mods: Sodium: update failed (x)", None)],
        ),
        (
            # Every item failed before writing: no file moved, still a failure.
            content.UpdateRun(summaries=["Sodium: update failed (ConnectError)"], applied=0,
                              failed=1),
            [("schedule_failed", "update_mods: Sodium: update failed (ConnectError)", None)],
        ),
        (
            content.UpdateRun(
                summaries=["Sodium 1.0 → 2.0", "Iris: update failed (x)"], applied=1, failed=1
            ),
            [("mods_updated", "Sodium 1.0 → 2.0; Iris: update failed (x)", True),
             ("schedule_failed", "update_mods: Sodium 1.0 → 2.0; Iris: update failed (x)",
              None)],
        ),
    ],
)
def test_mod_update_run_records_mods_updated_only_when_files_moved(
    timeline, monkeypatch, tmp_path, run, expected
):
    from lectern.db import engine as app_engine
    from lectern.scheduler import scheduler_service

    sid, schedule_id = _schedule_row(action="update_mods")
    with Session(app_engine) as s:
        server = s.get(Server, sid)
        server.path = str(tmp_path)
        s.add(server)
        s.commit()

    async def fake_apply(session, server_id, server_dir, *, mc_version):
        return run

    monkeypatch.setattr(content, "apply_updates_all", fake_apply)
    try:
        asyncio.run(scheduler_service._fire(schedule_id))
    finally:
        _drop_schedule_rows(sid)
    assert _events(timeline, sid) == expected


def test_schedules_switch_silences_runs_but_not_failures(timeline, monkeypatch):
    from lectern.scheduler import scheduler_service

    _switch(timeline, "timeline_record_schedules", 0)
    sid, ok_id = _schedule_row(action="command", command="say ok")

    async def send(server_id, command):
        return None

    monkeypatch.setattr(manager, "send", send)
    try:
        asyncio.run(scheduler_service._fire(ok_id))
        monkeypatch.undo()
        monkeypatch.setattr(events, "engine", timeline)
        asyncio.run(scheduler_service._fire(ok_id))  # now not running: fails
    finally:
        _drop_schedule_rows(sid)
    assert [k for k, _, _ in _events(timeline, sid)] == ["schedule_failed"]


def test_failed_mod_update_is_recorded_with_the_schedules_switch_off(
    timeline, monkeypatch, tmp_path
):
    """An update_mods run whose only item failed before writing is a
    schedule_failed (on the Dashboard), so the Schedules switch cannot hide it."""
    from lectern.db import engine as app_engine
    from lectern.scheduler import scheduler_service

    _switch(timeline, "timeline_record_schedules", 0)
    sid, schedule_id = _schedule_row(action="update_mods")
    with Session(app_engine) as s:
        server = s.get(Server, sid)
        server.path = str(tmp_path)
        s.add(server)
        s.commit()

    async def fake_check(server_dir, *, mc_version):
        return [{"item": {"id": "a", "name": "Sodium", "version_number": "1.0"}}]

    async def fake_apply(
        session, server_id, server_dir, item_id, *, mc_version, version_id=None, probe=None
    ):
        raise content.ContentError("New version has no files")  # before any write

    monkeypatch.setattr(content, "check_updates", fake_check)
    monkeypatch.setattr(content, "apply_update", fake_apply)
    try:
        asyncio.run(scheduler_service._fire(schedule_id))
    finally:
        _drop_schedule_rows(sid)
    assert _events(timeline, sid) == [
        ("schedule_failed", "update_mods: Sodium: update failed (New version has no files)",
         None)
    ]
    assert "schedule_failed" in events.DASHBOARD_KINDS


# --- players ------------------------------------------------------------------------------


def _player_proc(sid: str, m):
    from lectern.servers.process import ServerProcess

    async def on_state(server_id, status, detail=""):
        return None

    def on_player(server_id, change, player):
        m._on_player(server_id, change, player, source=proc)

    proc = ServerProcess(sid, ["java"], "/", m.hub, on_state, on_player=on_player)
    return proc


async def test_joins_and_leaves_of_the_registered_process(timeline):
    from lectern.servers.manager import ServerManager

    m = ServerManager()
    proc = _player_proc("p1", m)
    m._procs["p1"] = proc
    await proc._handle_line(f"{PREFIX}Steve[/192.0.2.7:1] logged in with entity id 1 at (0, 0, 0)")
    await proc._handle_line(f"{PREFIX}Steve joined the game")
    proc.roster.joined("Steve", NOTCH)  # the protocol repeats the arrival
    await proc._handle_line(f"{PREFIX}bot_farm[local] logged in with entity id 2 at (0, 0, 0)")
    await proc._handle_line(f"{PREFIX}bot_farm joined the game")
    await proc._handle_line(f"{PREFIX}Ghost lost connection: Failed to verify username!")
    await proc._handle_line(f"{PREFIX}Steve lost connection: Disconnected")
    await proc._handle_line(f"{PREFIX}Steve left the game")
    await proc._handle_line(f"{PREFIX}bot_farm left the game")
    assert _events(timeline, "p1") == [
        ("player_joined", "Steve", None),
        ("player_joined", "bot_farm (bot)", None),
        ("player_left", "Steve", None),
        ("player_left", "bot_farm (bot)", None),
    ]


async def test_a_superseded_process_records_nothing(timeline):
    from lectern.servers.manager import ServerManager

    m = ServerManager()
    old = _player_proc("p2", m)
    m._procs["p2"] = _player_proc("p2", m)  # a restart registered its successor
    await old._handle_line(f"{PREFIX}Steve joined the game")
    assert _events(timeline, "p2") == []


async def test_a_failing_callback_never_breaks_the_pump(timeline, monkeypatch):
    from lectern.servers.manager import ServerManager

    m = ServerManager()
    proc = _player_proc("p3", m)
    m._procs["p3"] = proc

    def boom(*args, **kwargs):
        raise RuntimeError("database is gone")

    monkeypatch.setattr(m, "_on_player", boom)
    await proc._handle_line(f"{PREFIX}Steve joined the game")
    assert [p.name for p in proc.roster.online()] == ["Steve"]
    assert m.hub.history("p3")[-1].endswith("Steve joined the game")


async def test_a_process_without_player_callback_keeps_its_roster(timeline):
    from lectern.servers.manager import ServerManager
    from lectern.servers.process import ServerProcess

    async def on_state(server_id, status, detail=""):
        return None

    m = ServerManager()
    proc = ServerProcess("p5", ["java"], "/", m.hub, on_state)  # a proxy: no on_player
    m._procs["p5"] = proc
    await proc._handle_line(f"{PREFIX}Steve joined the game")
    await proc._handle_line(f"{PREFIX}Steve left the game")
    await proc._handle_line(f"{PREFIX}Alex joined the game")
    assert [p.name for p in proc.roster.online()] == ["Alex"]
    assert _events(timeline, "p5") == []


async def test_players_switch_off_keeps_the_roster(timeline):
    from lectern.servers.manager import ServerManager

    _switch(timeline, "timeline_record_players", 0)
    m = ServerManager()
    proc = _player_proc("p4", m)
    m._procs["p4"] = proc
    await proc._handle_line(f"{PREFIX}Steve joined the game")
    assert [p.name for p in proc.roster.online()] == ["Steve"]
    assert _events(timeline, "p4") == []


async def test_start_wires_the_player_callback_for_game_servers_only(
    timeline, tmp_path, monkeypatch
):
    from lectern.db import engine as app_engine
    from lectern.db import init_db
    from lectern.servers import manager as manager_mod
    from lectern.servers import velocity
    from lectern.servers.manager import ServerManager
    from lectern.servers.roster import OnlinePlayer

    init_db()
    seen: dict[str, object] = {}

    class FakeProcess:
        def __init__(self, server_id, argv, cwd, hub, on_state, **kwargs):
            seen[server_id] = kwargs.get("on_player")
            self.msmp = None
            self.running = True

        async def start(self):
            return None

    monkeypatch.setattr(manager_mod, "ServerProcess", FakeProcess)
    ids = []
    with Session(app_engine) as s:
        for name, type_ in (("px", "velocity"), ("gm", "vanilla")):
            d = tmp_path / name
            d.mkdir()
            (d / "eula.txt").write_text("eula=true\n")
            velocity.write_initial_config(d, port=26001 if name == "px" else 26002)
            server = Server(name=name, type=type_, mc_version="1.20.1", path=str(d),
                            server_jar="s.jar", java_path="/usr/bin/java",
                            port=26001 if name == "px" else 26002)
            s.add(server)
            s.commit()
            ids.append(server.id)
    try:
        m = ServerManager()
        for sid in ids:
            await m.start(sid)
        assert seen[ids[0]] is None  # the proxy
        on_player = seen[ids[1]]  # the game server
        assert callable(on_player)
        steve = OnlinePlayer(name="Steve", uuid=NOTCH, bot=False, joined_at=0.0)
        on_player(ids[1], "joined", steve)  # reported by the process start() registered
        m._procs[ids[1]] = FakeProcess(ids[1], [], "/", m.hub, None)  # a restart
        on_player(ids[1], "left", steve)  # a late report of the superseded process
        assert _events(timeline, ids[1]) == [("player_joined", "Steve", None)]
    finally:
        with Session(app_engine) as s:
            for sid in ids:
                row = s.get(Server, sid)
                if row is not None:
                    s.delete(row)
            s.commit()


# --- switches and robustness --------------------------------------------------------------


def test_changes_switch_off_records_no_change(client, timeline, tmp_path):
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "server.properties").write_text("motd=a\n")
    _switch(timeline, "timeline_record_changes", 0)
    assert client.put(f"/api/servers/{sid}/files/content?path=f.txt",
                      json={"content": "x"}).status_code == 204
    assert client.patch(f"/api/servers/{sid}/properties", json={"motd": "b"}).status_code \
        == 200
    assert client.patch(f"/api/servers/{sid}", json={"name": "Other"}).status_code == 200
    assert (srv / "f.txt").read_text() == "x"
    assert _events(timeline, sid) == []


def test_console_switch_off_still_sends(client, timeline, tmp_path, monkeypatch):
    sid = _installed(client, timeline, tmp_path / "srv")
    _switch(timeline, "timeline_record_console", 0)
    sent: list[str] = []

    async def send(server_id, command):
        sent.append(command)

    monkeypatch.setattr(manager, "send", send)
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("list")
    assert sent == ["list"]
    assert _events(timeline, sid) == []


@pytest.fixture
def no_event_store(timeline, monkeypatch):
    """Every event write fails (no engine) while requests still use the
    test database."""
    monkeypatch.setattr(events, "engine", None)
    return timeline


def test_failing_event_writes_never_change_a_request(
    client, no_event_store, tmp_path, monkeypatch, modrinth_fake
):
    engine = no_event_store
    srv = tmp_path / "srv"
    sid = _installed(client, engine, srv, type_="fabric", mc="1.20.1")
    (srv / "server.properties").write_text("motd=a\n")
    _register(engine)

    assert client.put(f"/api/servers/{sid}/files/content?path=f.txt",
                      json={"content": "x"}).status_code == 204
    assert (srv / "f.txt").read_text() == "x"
    assert client.post(f"/api/servers/{sid}/content", json={"project_id": "SOD"}) \
        .status_code == 201
    assert client.patch(f"/api/servers/{sid}/properties", json={"motd": "b"}).json() \
        ["properties"]["motd"] == "b"
    assert client.patch(f"/api/servers/{sid}", json={"memory_mb": 3072}).json() \
        ["memory_mb"] == 3072
    assert [p["name"] for p in client.post(
        f"/api/servers/{sid}/playerlists/whitelist", json={"uuid": NOTCH}
    ).json()["whitelist"]] == ["Notch"]

    proc = _Proc()
    monkeypatch.setattr(manager, "get_process", lambda server_id: proc)
    sent: list[str] = []

    async def send(server_id, command):
        sent.append(command)
        if command.startswith("player "):
            proc.roster.feed(f"{PREFIX}{command.split()[1]} left the game")

    monkeypatch.setattr(manager, "send", send)
    assert client.post(f"/api/servers/{sid}/players/online/bot_farm/kick", json={}) \
        .status_code == 200
    with client.websocket_connect(f"/ws/servers/{sid}/console") as ws:
        ws.send_text("list")
    assert sent == ["player bot_farm kill", "list"]


def test_failing_event_writes_never_break_a_schedule_run(no_event_store, monkeypatch):
    from lectern.scheduler import scheduler_service

    sid, schedule_id = _schedule_row(action="restart")
    calls: list[str] = []

    async def restart(server_id):
        calls.append(server_id)

    monkeypatch.setattr(manager, "restart", restart)
    try:
        manager.hub.clear(sid)
        asyncio.run(scheduler_service._fire(schedule_id))
    finally:
        _drop_schedule_rows(sid)
    assert calls == [sid]
    assert not any("failed" in line for line in manager.hub.history(sid))


async def test_failing_event_writes_never_break_a_player_join(no_event_store):
    from lectern.servers.manager import ServerManager

    m = ServerManager()
    proc = _player_proc("p5", m)
    m._procs["p5"] = proc
    await proc._handle_line(f"{PREFIX}Steve joined the game")
    assert [p.name for p in proc.roster.online()] == ["Steve"]


# --- scheduled mod updates that fail on an item ------------------------------------------


def test_mod_update_batch_goes_on_after_any_item_failure(timeline, monkeypatch, tmp_path):
    """A network error after an item's old file was removed, and a malformed
    provider answer before any write, are each one failed item: the batch
    goes on, the partway failure is counted, and the summary names the error
    class only (no URL or host path)."""
    import httpx

    entries = [
        {"item": {"id": i, "name": n, "version_number": "1.0"}, "new_version": {}}
        for i, n in (("a", "Sodium"), ("b", "Lithium"), ("c", "Iris"))
    ]

    async def fake_check(server_dir, *, mc_version):
        return entries

    class _Row:
        version_number = "2.0"

    async def fake_apply(
        session, server_id, server_dir, item_id, *, mc_version, version_id=None, probe=None
    ):
        if item_id == "a":
            probe.wrote = True  # old jar removed, then the download dies
            raise httpx.ConnectError("reset fetching https://cdn.example/secret/a.jar")
        if item_id == "b":
            raise KeyError("url")  # malformed answer, nothing written yet
        return _Row()

    monkeypatch.setattr(content, "check_updates", fake_check)
    monkeypatch.setattr(content, "apply_update", fake_apply)
    with Session(timeline) as session:
        run = asyncio.run(
            content.apply_updates_all(session, "srv", tmp_path, mc_version="1.21")
        )
    assert run == content.UpdateRun(
        summaries=[
            "Sodium: update failed (ConnectError)",
            "Lithium: update failed (KeyError)",
            "Iris 1.0 → 2.0",
        ],
        applied=1,
        failed_partway=1,
        failed=2,
    )


def test_mod_update_batch_rolls_back_a_failed_item_before_the_next(
    timeline, monkeypatch, tmp_path
):
    """A database error in one item's commit must not leave the shared
    session unusable: the next item still applies."""
    with Session(timeline) as s:
        s.add(Setting(key="taken", value="1"))
        s.commit()
    entries = [{"item": {"id": i, "name": n, "version_number": "1.0"}}
               for i, n in (("a", "Sodium"), ("b", "Iris"))]

    async def fake_check(server_dir, *, mc_version):
        return entries

    class _Row:
        version_number = "2.0"

    async def fake_apply(
        session, server_id, server_dir, item_id, *, mc_version, version_id=None, probe=None
    ):
        if item_id == "a":
            session.add(Setting(key="taken", value="2"))  # duplicate key: commit fails
            session.commit()
        session.exec(select(Setting)).all()  # PendingRollbackError without the rollback
        return _Row()

    monkeypatch.setattr(content, "check_updates", fake_check)
    monkeypatch.setattr(content, "apply_update", fake_apply)
    with Session(timeline) as session:
        run = asyncio.run(
            content.apply_updates_all(session, "srv", tmp_path, mc_version="1.21")
        )
    assert run == content.UpdateRun(
        summaries=["Sodium: update failed (IntegrityError)", "Iris 1.0 → 2.0"],
        applied=1,
        failed=1,
    )


def test_mod_update_batch_lets_cancellation_through(timeline, monkeypatch, tmp_path):
    entries = [{"item": {"id": "a", "name": "Sodium", "version_number": "1.0"},
                "new_version": {}}]

    async def fake_check(server_dir, *, mc_version):
        return entries

    async def fake_apply(session, server_id, server_dir, item_id, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(content, "check_updates", fake_check)
    monkeypatch.setattr(content, "apply_update", fake_apply)
    with Session(timeline) as session, pytest.raises(asyncio.CancelledError):
        asyncio.run(content.apply_updates_all(session, "srv", tmp_path, mc_version="1.21"))
