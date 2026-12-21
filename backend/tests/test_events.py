"""Event timeline: record, lifecycle hooks, and the read endpoints."""

from __future__ import annotations

import asyncio

from sqlmodel import Session, select

from lectern import events
from lectern.db import engine, init_db
from lectern.models import Server, ServerEvent, ServerStatus
from lectern.servers.manager import ServerManager

# --- record (module-level engine, like test_manager) -------------------------


def _make_server(**overrides) -> str:
    init_db()
    server = Server(name="ev", mc_version="1.21", **overrides)
    with Session(engine) as session:
        session.add(server)
        session.commit()
        session.refresh(server)
        return server.id


def _events_for(server_id: str) -> list[ServerEvent]:
    with Session(engine) as session:
        return list(
            session.exec(
                select(ServerEvent)
                .where(ServerEvent.server_id == server_id)
                .order_by(ServerEvent.id)
            ).all()
        )


def _cleanup(server_id: str) -> None:
    with Session(engine) as session:
        for row in _events_for(server_id):
            session.delete(session.get(ServerEvent, row.id))
        server = session.get(Server, server_id)
        if server is not None:
            session.delete(server)
        session.commit()


def test_record_keeps_every_row_and_the_sweep_enforces_the_cap(timeline, monkeypatch):
    # Recording no longer prunes: past the old 300-row cap every row stays;
    # the row limit is the sweep's job (here patched small).
    with Session(timeline) as s:
        s.add(Server(id="cap", name="cap", mc_version="1.21"))
        s.commit()
    for i in range(305):
        events.record("cap", "started", f"n{i}")
    with Session(timeline) as s:
        assert len(s.exec(select(ServerEvent)).all()) == 305

    monkeypatch.setattr(events, "ROWS_PER_CATEGORY", 5)
    events.sweep()
    with Session(timeline) as s:
        rows = s.exec(select(ServerEvent).order_by(ServerEvent.id)).all()
    assert [r.message for r in rows] == ["n300", "n301", "n302", "n303", "n304"]


def test_record_never_raises(monkeypatch):
    # Telemetry must not break the manager/backup/scheduler paths that call it.
    monkeypatch.setattr(events, "engine", None)
    events.record("whatever", "started")  # no exception


def test_on_state_records_lifecycle():
    sid = _make_server(status=ServerStatus.starting.value, crash_restart=False)
    try:
        m = ServerManager()
        asyncio.run(m._on_state(sid, ServerStatus.running.value))
        asyncio.run(m._on_state(sid, ServerStatus.crashed.value))
        asyncio.run(m._on_state(sid, ServerStatus.stopped.value))
        assert [e.kind for e in _events_for(sid)] == ["started", "crashed", "stopped"]
    finally:
        _cleanup(sid)


def test_crash_restart_and_give_up_recorded():
    sid = _make_server(status=ServerStatus.starting.value, crash_restart=True)
    try:
        m = ServerManager()
        for _ in range(4):  # _MAX_CRASH_RESTARTS = 3, the 4th gives up
            asyncio.run(m._on_state(sid, ServerStatus.crashed.value))
        kinds = [e.kind for e in _events_for(sid)]
        assert kinds.count("crash_restart") == 3
        assert kinds[-1] == "crash_gave_up"
    finally:
        _cleanup(sid)


# --- endpoints (fixture engine via the client override) ----------------------


def _server_with_events(client, engine_, name, *kinds) -> str:
    sid = client.post(
        "/api/servers", json={"name": name, "type": "vanilla", "mc_version": "1.21"}
    ).json()["id"]
    with Session(engine_) as s:
        for kind in kinds:
            s.add(ServerEvent(server_id=sid, kind=kind, message=f"m-{kind}"))
        s.commit()
    return sid


def test_server_events_newest_first(client, engine):
    sid = _server_with_events(
        client, engine, "EA", "started", "crashed", "crash_restart"
    )

    body = client.get(f"/api/servers/{sid}/events").json()
    assert [e["kind"] for e in body] == ["crash_restart", "crashed", "started"]
    assert body[0]["message"] == "m-crash_restart"

    assert client.get(f"/api/servers/{sid}/events?limit=2").json()[-1]["kind"] == "crashed"
    assert client.get("/api/servers/nope/events").status_code == 404


def test_recent_events_carry_server_name(client, engine):
    a = _server_with_events(client, engine, "EA", "started")
    b = _server_with_events(client, engine, "EB", "backup_failed")

    body = client.get("/api/events").json()
    assert [(e["server_id"], e["kind"], e["server_name"]) for e in body[:2]] == [
        (b, "backup_failed", "EB"),
        (a, "started", "EA"),
    ]


def test_backup_records_event(client, engine, tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(events, "record", lambda *a: calls.append(a))

    sid = client.post(
        "/api/servers", json={"name": "B", "type": "vanilla", "mc_version": "1.21"}
    ).json()["id"]
    with Session(engine) as s:
        srv = s.get(Server, sid)
        srv.path = str(tmp_path)
        srv.status = "stopped"
        s.add(srv)
        s.commit()
    (tmp_path / "world").mkdir()
    (tmp_path / "world" / "level.dat").write_bytes(b"x")

    assert client.post(f"/api/servers/{sid}/backups").status_code == 201
    assert calls and calls[-1][0] == sid and calls[-1][1] == "backup_created"


# --- read endpoints: paging, categories, order --------------------------------


def _bare_server(engine_, name: str = "R") -> str:
    with Session(engine_) as s:
        server = Server(name=name, mc_version="1.21")
        s.add(server)
        s.commit()
        return server.id


def _add_rows(engine_, sid: str, rows: list[tuple[str, str | None]]) -> list[int]:
    """Insert (kind, category) rows in order; returns their ids."""
    with Session(engine_) as s:
        objs = [
            ServerEvent(server_id=sid, kind=kind, message=f"m{i}", category=category)
            for i, (kind, category) in enumerate(rows)
        ]
        s.add_all(objs)
        s.commit()
        return [o.id for o in objs]


def test_rows_carry_category_and_touches_files(client, timeline):
    sid = _bare_server(timeline)
    events.record(sid, "crashed", "exited with code 1")
    events.record(sid, "files_changed", "Saved a.txt", touches_files=True)
    events.record(sid, "settings_changed", "Settings changed: name", touches_files=False)

    body = client.get(f"/api/servers/{sid}/events").json()
    assert [(e["kind"], e["category"], e["touches_files"]) for e in body] == [
        ("settings_changed", "changes", False),
        ("files_changed", "changes", True),
        ("crashed", "lifecycle", None),
    ]
    assert set(body[0]) == {
        "id", "server_id", "created_at", "kind", "message", "category", "touches_files"
    }


def test_order_is_by_id_not_created_at(client, timeline):
    from datetime import UTC, datetime, timedelta

    sid = _bare_server(timeline)
    events.record(sid, "started")
    with Session(timeline) as s:
        s.add(
            ServerEvent(
                server_id=sid, kind="stopped", category="lifecycle",
                created_at=datetime.now(UTC) - timedelta(days=3),
            )
        )
        s.commit()
    body = client.get(f"/api/servers/{sid}/events").json()
    assert [e["kind"] for e in body] == ["stopped", "started"]


def test_limit_is_clamped_silently(client, timeline):
    sid = _bare_server(timeline)
    _add_rows(timeline, sid, [("started", "lifecycle")] * 305)
    for limit, expected in ((0, 1), (-5, 1), (301, 300), (100000, 300), (7, 7)):
        resp = client.get(f"/api/servers/{sid}/events?limit={limit}")
        assert resp.status_code == 200
        assert len(resp.json()) == expected
    assert len(client.get(f"/api/servers/{sid}/events").json()) == 50


def test_invalid_parameters_are_422(client, timeline):
    sid = _bare_server(timeline)
    for query in (
        "limit=abc",
        "before_id=abc",
        "before_id=0",
        "before_id=-3",
        "category=bogus",
        "category=players&category=bogus",
    ):
        assert client.get(f"/api/servers/{sid}/events?{query}").status_code == 422, query
    assert client.get("/api/events?limit=abc").status_code == 422


def test_before_id_pages_through_every_row_once(client, timeline):
    sid = _bare_server(timeline)
    ids = _add_rows(timeline, sid, [("started", "lifecycle")] * 23)
    seen: list[int] = []
    before = None
    while True:
        query = "limit=10" + (f"&before_id={before}" if before is not None else "")
        page = client.get(f"/api/servers/{sid}/events?{query}").json()
        assert all(before is None or e["id"] < before for e in page)
        seen.extend(e["id"] for e in page)
        if len(page) < 10:
            break
        before = page[-1]["id"]
    assert seen == sorted(ids, reverse=True)


def test_huge_before_id_excludes_nothing(client, timeline):
    sid = _bare_server(timeline)
    _add_rows(timeline, sid, [("started", "lifecycle")] * 3)
    resp = client.get(f"/api/servers/{sid}/events?before_id={2**64}")
    assert resp.status_code == 200
    assert len(resp.json()) == 3


def test_category_filter_pages_stay_full(client, timeline):
    sid = _bare_server(timeline)
    pattern = [
        ("player_joined", "players"),
        ("started", "lifecycle"),
        ("files_changed", "changes"),
        ("console_command", "console"),
    ]
    _add_rows(timeline, sid, pattern * 10)
    base = f"/api/servers/{sid}/events?category=players&category=changes&limit=7"
    first = client.get(base).json()
    assert len(first) == 7
    assert {e["category"] for e in first} == {"players", "changes"}
    second = client.get(f"{base}&before_id={first[-1]['id']}").json()
    third = client.get(f"{base}&before_id={second[-1]['id']}").json()
    assert len(second) == 7 and len(third) == 6  # 20 matching rows in all
    assert {e["category"] for e in second + third} == {"players", "changes"}


def test_row_without_category_reads_as_lifecycle(client, timeline):
    # A row written by an older build (category NULL) never 500s and shows
    # under the lifecycle filter.
    sid = _bare_server(timeline)
    _add_rows(timeline, sid, [("started", None), ("player_joined", "players")])
    body = client.get(f"/api/servers/{sid}/events").json()
    assert [(e["kind"], e["category"]) for e in body] == [
        ("player_joined", "players"),
        ("started", "lifecycle"),
    ]
    filtered = client.get(f"/api/servers/{sid}/events?category=lifecycle").json()
    assert [e["kind"] for e in filtered] == ["started"]


def test_dashboard_feed_shows_only_its_ten_kinds(client, timeline):
    sid = _bare_server(timeline, "Dash")
    _add_rows(timeline, sid, [("crashed", "lifecycle")])
    noise = [("player_joined", "players"), ("files_changed", "changes")] * 30
    noise += [("schedule_ran", "schedules"), ("console_command", "console")]
    _add_rows(timeline, sid, noise)
    _add_rows(timeline, sid, [("mods_updated", "changes"), ("schedule_failed", "schedules")])

    body = client.get("/api/events").json()
    assert [e["kind"] for e in body] == ["schedule_failed", "mods_updated", "crashed"]
    assert {e["server_name"] for e in body} == {"Dash"}
    assert set(body[0]) >= {"category", "touches_files", "server_name"}


def test_dashboard_feed_is_the_newest_rows_whatever_their_kind(client, timeline):
    """The feed picks its candidates kind by kind; the result must still be
    the newest rows overall, also when one kind holds all of them."""
    sid = _bare_server(timeline, "Dash")
    old = _add_rows(timeline, sid, [("started", "lifecycle"), ("stopped", "lifecycle")] * 4)
    _add_rows(timeline, sid, [("player_joined", "players")] * 20)
    backups = _add_rows(timeline, sid, [("backup_created", "backups")] * 7)
    _add_rows(timeline, sid, [("files_changed", "changes")] * 20)
    crash = _add_rows(timeline, sid, [("crashed", "lifecycle")])

    def feed(limit: int) -> list[int]:
        return [e["id"] for e in client.get(f"/api/events?limit={limit}").json()]

    newest_first = (old + backups + crash)[::-1]
    assert feed(1) == newest_first[:1]
    assert feed(5) == newest_first[:5]  # the crash, then four of the seven backups
    assert feed(10) == newest_first[:10]  # reaches past the backups into the old rows
    assert feed(50) == newest_first


def test_dashboard_feed_never_reads_the_whole_event_table(engine):
    """With the index ``init_db`` creates, every read of ``serverevent`` in
    the feed's query is a search; without it the query scans the table."""
    from sqlalchemy import text

    from lectern.api.events import _dashboard_statement
    from lectern.db import _add_missing_indexes

    sql = str(_dashboard_statement(50).compile(engine, compile_kwargs={"literal_binds": True}))

    def table_scans() -> list[str]:
        with engine.connect() as conn:
            plan = [row.detail for row in conn.execute(text("EXPLAIN QUERY PLAN " + sql))]
        return [step for step in plan if step.startswith("SCAN") and "serverevent" in step]

    assert table_scans() != []  # the test engine is built without the index
    _add_missing_indexes(engine)
    assert table_scans() == []


def test_deleted_server_events_are_gone(client, timeline):
    sid = client.post(
        "/api/servers", json={"name": "Gone", "type": "vanilla", "mc_version": "1.21"}
    ).json()["id"]
    events.record(sid, "started")
    events.record(sid, "crashed", "boom")
    other = _bare_server(timeline, "Other")
    events.record(other, "started")  # holds the table's highest id

    assert client.delete(f"/api/servers/{sid}").status_code == 204
    with Session(timeline) as s:
        assert s.exec(select(ServerEvent).where(ServerEvent.server_id == sid)).all() == []
    assert client.get(f"/api/servers/{sid}/events").status_code == 404
    assert [e["server_id"] for e in client.get("/api/events").json()] == [other]


def test_deleting_a_server_deletes_its_events_off_the_event_loop(client, timeline, monkeypatch):
    """The batched deletes and commits run in a worker thread, like the
    sweep, never on the loop that serves the running servers."""
    sid = client.post(
        "/api/servers", json={"name": "Gone", "type": "vanilla", "mc_version": "1.21"}
    ).json()["id"]
    real_delete = events.delete_for_server
    where: list[str] = []

    def delete_for_server(server_id: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            where.append("thread")
        else:
            where.append("loop")
        real_delete(server_id)

    monkeypatch.setattr(events, "delete_for_server", delete_for_server)
    assert client.delete(f"/api/servers/{sid}").status_code == 204
    assert where == ["thread"]
