"""Challenger tests for the event timeline: cases the hooks get wrong.

Each test names the behaviour the brief or the contract requires; it fails
against the build it was written for.
"""

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path

import httpx
from sqlmodel import Session, select

from lectern.content import manager as content
from lectern.models import Schedule, Server, ServerEvent


def _events(engine, sid: str) -> list[tuple[str, str, str | None, bool | None]]:
    with Session(engine) as s:
        rows = s.exec(
            select(ServerEvent).where(ServerEvent.server_id == sid).order_by(ServerEvent.id)
        ).all()
        return [(r.kind, r.message, r.category, r.touches_files) for r in rows]


def _installed(client, engine, path: Path) -> str:
    sid = client.post(
        "/api/servers", json={"name": "C", "type": "vanilla", "mc_version": "1.21"}
    ).json()["id"]
    path.mkdir(parents=True, exist_ok=True)
    with Session(engine) as s:
        server = s.get(Server, sid)
        server.path = str(path)
        server.status = "stopped"
        s.add(server)
        s.commit()
    return sid


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


# --- B10: a scheduled mod update that dies partway ---------------------------------


def test_scheduled_mod_update_aborted_by_a_network_error_still_records_the_change(
    timeline, monkeypatch, tmp_path
):
    """B10: ``apply_updates_all`` passes a probe per item so a run that removed
    files and then failed is still a Changes event. A network error (httpx)
    while downloading the new build, after the old jar was deleted and after
    an earlier item was already swapped, escapes ``apply_updates_all`` (it
    only catches ContentError/ChecksumMismatch), so the run ends as
    ``schedule_failed`` only: two mod files changed on disk and nothing in the
    Changes category says so. The later backup task reads Changes to decide
    whether to back up."""
    from lectern.db import engine as app_engine
    from lectern.db import init_db
    from lectern.scheduler import scheduler_service

    init_db()
    with Session(app_engine) as s:
        server = Server(name="mods-net", mc_version="1.21", path=str(tmp_path))
        s.add(server)
        s.commit()
        schedule = Schedule(server_id=server.id, cron="* * * * *", action="update_mods")
        s.add(schedule)
        s.commit()
        sid, schedule_id = server.id, schedule.id

    entries = [
        {"item": {"id": "a", "name": "Sodium", "version_number": "1.0"}, "new_version": {}},
        {"item": {"id": "b", "name": "Lithium", "version_number": "1.0"}, "new_version": {}},
    ]

    async def fake_check(server_dir, *, mc_version):
        return entries

    class _Row:
        version_number = "2.0"

    async def fake_apply(
        session, server_id, server_dir, item_id, *, mc_version, version_id=None, probe=None
    ):
        if item_id == "a":
            return _Row()
        assert probe is not None
        probe.wrote = True  # old Lithium jar removed, then the download dies
        raise httpx.ConnectError("connection reset")

    monkeypatch.setattr(content, "check_updates", fake_check)
    monkeypatch.setattr(content, "apply_update", fake_apply)
    try:
        asyncio.run(scheduler_service._fire(schedule_id))
    finally:
        with Session(app_engine) as s:
            for row in s.exec(select(Schedule).where(Schedule.server_id == sid)).all():
                s.delete(row)
            row = s.get(Server, sid)
            if row is not None:
                s.delete(row)
            s.commit()

    changes = [e for e in _events(timeline, sid) if e[2] == "changes"]
    assert changes, f"no Changes event although mod files changed: {_events(timeline, sid)}"
    assert all(touches is True for *_, touches in changes)


# --- B10: unzip refused before writing anything -------------------------------------


def test_unzip_refused_after_only_an_existing_directory_records_nothing(
    client, timeline, tmp_path
):
    """Contract: a change_failed only when the request already wrote files.
    An archive whose first member is a directory that already exists
    (``mkdir(exist_ok=True)`` writes nothing) and whose next member is unsafe
    is refused before any write, yet ``probe.wrote`` is set before the mkdir,
    so a ``change_failed`` 'failed partway' row is recorded for an unzip that
    changed nothing."""
    srv = tmp_path / "srv"
    sid = _installed(client, timeline, srv)
    (srv / "config").mkdir()
    (srv / "bad.zip").write_bytes(_zip({"config/": b"", "../evil.txt": b"x"}))
    before = sorted(p.relative_to(srv).as_posix() for p in srv.rglob("*"))

    resp = client.post(f"/api/servers/{sid}/files/unzip", json={"path": "bad.zip"})

    assert resp.status_code == 400
    assert sorted(p.relative_to(srv).as_posix() for p in srv.rglob("*")) == before
    assert _events(timeline, sid) == []
