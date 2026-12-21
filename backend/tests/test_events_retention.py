"""Event timeline storage rules (events.py): the writer (clamp, registry,
switches), retention by the sweep, deletion, the backfill, and the id rule
(every new row's id is greater than every id handed out before it).

All through the ``timeline`` fixture: ``lectern.events`` writes to the test's
in-memory engine."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, select

from lectern import config, events
from lectern.models import Server, ServerEvent, Setting


def _server(engine, sid: str = "s1") -> str:
    with Session(engine) as s:
        s.add(Server(id=sid, name=sid, mc_version="1.21"))
        s.commit()
    return sid


def _rows(engine, sid: str | None = None) -> list[ServerEvent]:
    with Session(engine) as s:
        query = select(ServerEvent).order_by(ServerEvent.id)
        if sid is not None:
            query = query.where(ServerEvent.server_id == sid)
        return list(s.exec(query).all())


def _old(engine, sid: str, kind: str, category: str | None, days: float) -> int:
    with Session(engine) as s:
        row = ServerEvent(
            server_id=sid, kind=kind, category=category,
            created_at=datetime.now(UTC) - timedelta(days=days),
        )
        s.add(row)
        s.commit()
        return row.id


def _set(engine, **values: int) -> None:
    with Session(engine) as s:
        for key, value in values.items():
            s.merge(Setting(key=key, value=str(value)))
        s.commit()


def _max_id(engine) -> int:
    rows = _rows(engine)
    return rows[-1].id if rows else 0


# --- record ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("length", "stored"),
    [
        (10, "x" * 10),
        (4000, "x" * 4000),
        (4001, "x" * 4000 + " (+1 more characters)"),
        (10000, "x" * 4000 + " (+6000 more characters)"),
    ],
)
def test_message_is_clamped_with_a_marker(timeline, length, stored):
    sid = _server(timeline)
    events.record(sid, "console_command", "x" * length)
    assert _rows(timeline)[0].message == stored


def test_every_kind_is_stored_under_its_category(timeline):
    sid = _server(timeline)
    for kind in events.KINDS:
        events.record(sid, kind, "m")
    rows = _rows(timeline)
    assert [(r.kind, r.category) for r in rows] == list(events.KINDS.items())
    assert set(events.KINDS.values()) == set(events.CATEGORIES)
    assert set(events.DASHBOARD_KINDS) <= set(events.KINDS)


def test_unknown_kind_goes_to_lifecycle_with_a_warning(timeline, caplog):
    sid = _server(timeline)
    with caplog.at_level(logging.WARNING, logger="lectern.events"):
        events.record(sid, "something_new", "m")
    (row,) = _rows(timeline)
    assert (row.kind, row.category) == ("something_new", "lifecycle")
    assert "something_new" in caplog.text


def test_record_never_raises_and_never_logs_the_message(monkeypatch, caplog):
    from sqlalchemy import text
    from sqlalchemy.pool import StaticPool
    from sqlmodel import SQLModel, create_engine

    marker = "authme register hunter2-not-a-real-password"
    # Built like the app's engine (db.py), then broken for real: the table is
    # gone, so the insert itself fails with a statement error.
    broken = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        hide_parameters=True,
    )
    SQLModel.metadata.create_all(broken)
    with broken.begin() as conn:
        conn.execute(text("DROP TABLE serverevent"))
    monkeypatch.setattr(events, "engine", broken)
    monkeypatch.setattr(events, "_bursts", {})
    with caplog.at_level(logging.WARNING, logger="lectern.events"):
        events.record("s1", "console_command", marker)
        events.record_file_change("s1", f"Saved {marker}")
    assert "could not record" in caplog.text
    assert "no such table" in caplog.text
    assert marker not in caplog.text


def test_production_engine_hides_sql_parameters():
    # The log lines above rely on the app's engine never printing bound
    # values (an event message) in a database error.
    from lectern import db

    assert db.engine.hide_parameters is True


def test_record_with_no_engine_is_swallowed(monkeypatch):
    monkeypatch.setattr(events, "engine", None)
    events.record("whatever", "player_joined", "Steve")
    events.record_file_change("whatever", "Saved a")
    events.delete_for_server("whatever")
    events.sweep()
    events.backfill_categories()


def test_more_than_300_rows_of_one_server_all_stay(timeline):
    sid = _server(timeline)
    for i in range(320):
        events.record(sid, "player_joined", f"p{i}")
    assert len(_rows(timeline, sid)) == 320


# --- switches -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("switch", "kind"),
    [
        ("timeline_record_players", "player_joined"),
        ("timeline_record_changes", "content_changed"),
        ("timeline_record_console", "console_command"),
        ("timeline_record_schedules", "schedule_ran"),
    ],
)
def test_a_switch_off_drops_its_category(timeline, switch, kind):
    sid = _server(timeline)
    _set(timeline, **{switch: 0})
    events.record(sid, kind, "m")
    assert _rows(timeline) == []
    # Flipped back on: the next action records, no restart needed.
    _set(timeline, **{switch: 1})
    events.record(sid, kind, "m")
    assert [r.kind for r in _rows(timeline)] == [kind]


def test_lifecycle_backups_and_failed_runs_ignore_the_switches(timeline):
    sid = _server(timeline)
    _set(
        timeline,
        timeline_record_players=0,
        timeline_record_changes=0,
        timeline_record_console=0,
        timeline_record_schedules=0,
    )
    for kind in ("started", "crashed", "backup_created", "backup_failed", "schedule_failed"):
        events.record(sid, kind, "m")
    assert [r.kind for r in _rows(timeline)] == [
        "started", "crashed", "backup_created", "backup_failed", "schedule_failed"
    ]


def test_a_corrupt_switch_value_records(timeline):
    sid = _server(timeline)
    _set(timeline, timeline_record_players=7)
    with Session(timeline) as s:
        s.merge(Setting(key="timeline_record_console", value="garbage"))
        s.commit()
    events.record(sid, "player_joined", "Steve")
    events.record(sid, "console_command", "list")
    assert [r.kind for r in _rows(timeline)] == ["player_joined", "console_command"]


def test_switch_default_from_the_environment(timeline, monkeypatch):
    sid = _server(timeline)
    monkeypatch.setenv("LECTERN_TIMELINE_RECORD_PLAYERS", "false")
    config.get_settings.cache_clear()
    try:
        events.record(sid, "player_joined", "Steve")
        assert _rows(timeline) == []
    finally:
        monkeypatch.delenv("LECTERN_TIMELINE_RECORD_PLAYERS")
        config.get_settings.cache_clear()


# --- file-manager bursts --------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_three_writes_merge_into_one_newer_row(timeline, monkeypatch):
    sid = _server(timeline)
    clock = _Clock()
    monkeypatch.setattr(events, "_clock", clock)
    events.record_file_change(sid, "Saved a.yml")
    (first,) = _rows(timeline)
    clock.now += 20
    events.record_file_change(sid, "Saved b.yml")
    clock.now += 20
    events.record_file_change(sid, "Deleted c.log")

    (row,) = _rows(timeline)
    assert row.id > first.id
    assert row.message == "3 file changes: Saved a.yml; Saved b.yml; Deleted c.log"
    assert (row.kind, row.category, row.touches_files) == ("files_changed", "changes", True)


def test_a_burst_names_three_and_counts_the_rest(timeline, monkeypatch):
    sid = _server(timeline)
    monkeypatch.setattr(events, "_clock", _Clock())
    for name in "abcde":
        events.record_file_change(sid, f"Saved {name}")
    (row,) = _rows(timeline)
    assert row.message == "5 file changes: Saved a; Saved b; Saved c and 2 more"


def test_another_event_in_between_closes_the_burst(timeline, monkeypatch):
    sid = _server(timeline)
    monkeypatch.setattr(events, "_clock", _Clock())
    events.record_file_change(sid, "Saved a")
    events.record(sid, "player_joined", "Steve")
    events.record_file_change(sid, "Saved b")
    assert [(r.kind, r.message) for r in _rows(timeline)] == [
        ("files_changed", "Saved a"),
        ("player_joined", "Steve"),
        ("files_changed", "Saved b"),
    ]


def test_an_event_committed_during_the_merge_check_closes_the_burst(timeline, monkeypatch):
    """``record`` does not take the burst lock: an event of the same server
    committed after the merge check read the newest id, but before the insert,
    must still close the burst instead of being merged across."""
    sid = _server(timeline)
    monkeypatch.setattr(events, "_clock", _Clock())
    events.record_file_change(sid, "Saved a")
    (first,) = _rows(timeline)
    real_newest = events._newest_id
    racing = [lambda: events.record(sid, "player_joined", "Steve")]

    def newest_then_race(session, server_id):
        newest = real_newest(session, server_id)
        if racing:
            racing.pop()()  # lands between the check and the insert
        return newest

    monkeypatch.setattr(events, "_newest_id", newest_then_race)
    events.record_file_change(sid, "Saved b")
    rows = _rows(timeline)
    assert [(r.kind, r.message) for r in rows] == [
        ("files_changed", "Saved a"),
        ("player_joined", "Steve"),
        ("files_changed", "Saved b"),
    ]
    assert rows[0].id == first.id
    assert rows[2].id > rows[1].id
    # The new single-write burst continues normally afterwards.
    events.record_file_change(sid, "Saved c")
    assert [r.message for r in _rows(timeline)][-1] == "2 file changes: Saved b; Saved c"


def test_writes_more_than_the_window_apart_do_not_merge(timeline, monkeypatch):
    sid = _server(timeline)
    clock = _Clock()
    monkeypatch.setattr(events, "_clock", clock)
    events.record_file_change(sid, "Saved a")
    clock.now += events.BURST_WINDOW_S
    events.record_file_change(sid, "Saved b")
    assert [r.message for r in _rows(timeline)] == ["Saved a", "Saved b"]


def test_bursts_of_two_servers_never_merge(timeline, monkeypatch):
    a, b = _server(timeline, "a"), _server(timeline, "b")
    monkeypatch.setattr(events, "_clock", _Clock())
    events.record_file_change(a, "Saved x")
    events.record_file_change(b, "Saved y")
    events.record_file_change(a, "Saved z")
    assert [(r.server_id, r.message) for r in _rows(timeline)] == [
        ("b", "Saved y"),
        ("a", "2 file changes: Saved x; Saved z"),
    ]


def test_a_failed_merge_drops_the_burst(timeline, monkeypatch):
    sid = _server(timeline)
    monkeypatch.setattr(events, "_clock", _Clock())
    events.record_file_change(sid, "Saved a")
    real_newest = events._newest_id

    def broken(session, server_id):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(events, "_newest_id", broken)
    events.record_file_change(sid, "Saved b")  # swallowed
    assert sid not in events._bursts
    monkeypatch.setattr(events, "_newest_id", real_newest)
    events.record_file_change(sid, "Saved c")
    assert [r.message for r in _rows(timeline)] == ["Saved a", "Saved c"]


def test_burst_with_changes_off_records_nothing(timeline, monkeypatch):
    sid = _server(timeline)
    monkeypatch.setattr(events, "_clock", _Clock())
    _set(timeline, timeline_record_changes=0)
    events.record_file_change(sid, "Saved a")
    assert _rows(timeline) == []


# --- sweep ----------------------------------------------------------------------


def test_sweep_applies_each_category_own_days(timeline):
    sid = _server(timeline)
    _set(timeline, timeline_players_days=1, timeline_lifecycle_days=30)
    old_join = _old(timeline, sid, "player_joined", "players", 2)
    old_crash = _old(timeline, sid, "crashed", "lifecycle", 2)
    young_join = _old(timeline, sid, "player_joined", "players", 0.5)
    events.record(sid, "started")  # the newest row
    events.sweep()
    ids = [r.id for r in _rows(timeline)]
    assert old_join not in ids
    assert old_crash in ids and young_join in ids


def test_sweep_trims_one_category_to_the_row_limit(timeline, monkeypatch):
    a, b = _server(timeline, "a"), _server(timeline, "b")
    monkeypatch.setattr(events, "ROWS_PER_CATEGORY", 50)
    monkeypatch.setattr(events, "SWEEP_BATCH", 7)  # several batches
    with Session(timeline) as s:
        s.add_all(
            ServerEvent(server_id=a, kind="player_joined", category="players", message=str(i))
            for i in range(51)
        )
        s.add_all(
            ServerEvent(server_id=a, kind="started", category="lifecycle") for _ in range(60)
        )
        s.add_all(
            ServerEvent(server_id=b, kind="player_joined", category="players")
            for _ in range(10)
        )
        s.commit()
    events.sweep()
    players_a = [r for r in _rows(timeline, a) if r.category == "players"]
    assert len(players_a) == 50
    assert players_a[0].message == "1"  # the oldest went
    assert len([r for r in _rows(timeline, a) if r.category == "lifecycle"]) == 50
    assert len(_rows(timeline, b)) == 10


def test_sweep_removes_events_of_deleted_servers(timeline):
    keep = _server(timeline, "keep")
    events.record("gone", "started")
    events.record("gone", "crashed")
    events.record(keep, "started")
    events.sweep()
    assert [r.server_id for r in _rows(timeline)] == [keep]


def test_sweep_never_deletes_the_newest_row(timeline):
    events.record("gone", "started")  # orphan, and the table's highest id
    newest = _max_id(timeline)
    events.sweep()
    assert [r.id for r in _rows(timeline)] == [newest]
    # Once a newer row exists, the next sweep takes it.
    keep = _server(timeline, "keep")
    events.record(keep, "started")
    events.sweep()
    assert [r.server_id for r in _rows(timeline)] == [keep]


def test_sweep_keeps_an_expired_newest_row(timeline):
    sid = _server(timeline)
    _set(timeline, timeline_lifecycle_days=1)
    newest = _old(timeline, sid, "crashed", "lifecycle", 10)
    events.sweep()
    assert [r.id for r in _rows(timeline)] == [newest]


@pytest.mark.parametrize("stored", ["0", "-5", "garbage", "100000"])
def test_a_bad_days_value_never_deletes_everything(timeline, stored):
    sid = _server(timeline)
    with Session(timeline) as s:
        s.merge(Setting(key="timeline_players_days", value=stored))
        s.commit()
    recent = _old(timeline, sid, "player_joined", "players", 0.5)
    events.record(sid, "started")
    events.sweep()
    assert recent in [r.id for r in _rows(timeline)]


@pytest.mark.parametrize("env", ["0", "-5"])
def test_days_from_the_environment_are_clamped(timeline, monkeypatch, env):
    sid = _server(timeline)
    monkeypatch.setenv("LECTERN_TIMELINE_PLAYERS_DAYS", env)
    config.get_settings.cache_clear()
    try:
        recent = _old(timeline, sid, "player_joined", "players", 0.5)
        expired = _old(timeline, sid, "player_joined", "players", 1.5)
        events.record(sid, "started")
        events.sweep()
        ids = [r.id for r in _rows(timeline)]
        assert recent in ids and expired not in ids  # treated as 1 day
    finally:
        monkeypatch.delenv("LECTERN_TIMELINE_PLAYERS_DAYS")
        config.get_settings.cache_clear()


def test_rows_without_a_category_use_the_lifecycle_days(timeline):
    sid = _server(timeline)
    _set(timeline, timeline_lifecycle_days=1, timeline_players_days=30)
    legacy = _old(timeline, sid, "started", None, 2)
    events.record(sid, "started")
    events.sweep()
    assert legacy not in [r.id for r in _rows(timeline)]


def test_a_failing_sweep_step_is_logged_and_the_rest_runs(timeline, monkeypatch, caplog):
    sid = _server(timeline)
    _set(timeline, timeline_players_days=1)
    expired = _old(timeline, sid, "player_joined", "players", 2)
    events.record("gone", "started")
    events.record(sid, "started")
    real = events._category_condition

    def broken(category):
        if category == "lifecycle":
            raise RuntimeError("boom")
        return real(category)

    monkeypatch.setattr(events, "_category_condition", broken)
    with caplog.at_level(logging.ERROR, logger="lectern.events"):
        events.sweep()
    ids = [r.id for r in _rows(timeline)]
    assert expired not in ids
    assert "gone" not in [r.server_id for r in _rows(timeline)]
    assert "lifecycle" in caplog.text


# --- deletion and ids -------------------------------------------------------------


def test_delete_for_server_keeps_only_the_table_newest(timeline):
    events.record("doomed", "started")
    events.record("doomed", "crashed")
    events.delete_for_server("doomed")
    rows = _rows(timeline)
    assert len(rows) == 1 and rows[0].kind == "crashed"  # the highest id stays


def test_ids_only_grow_across_record_merge_sweep_and_delete(timeline, monkeypatch):
    keep = _server(timeline, "keep")
    monkeypatch.setattr(events, "_clock", _Clock())
    handed_out: list[int] = []

    def wrote() -> None:
        top = _max_id(timeline)
        assert all(top > earlier for earlier in handed_out)
        handed_out.append(top)

    events.record("doomed", "started")
    wrote()
    events.delete_for_server("doomed")  # would free the top id: it is kept
    events.record(keep, "started")
    wrote()
    events.record_file_change(keep, "Saved a")
    wrote()
    events.record_file_change(keep, "Saved b")  # merge: insert, then delete
    wrote()
    _set(timeline, timeline_lifecycle_days=1, timeline_changes_days=1)
    with Session(timeline) as s:
        for row in s.exec(select(ServerEvent)).all():
            row.created_at = datetime.now(UTC) - timedelta(days=5)
            s.add(row)
        s.commit()
    events.sweep()  # everything expired: all but the newest row go
    events.record(keep, "stopped")
    wrote()


# --- backfill ---------------------------------------------------------------------


def test_backfill_sets_categories_and_is_idempotent(timeline):
    with Session(timeline) as s:
        for kind in ("started", "backup_failed", "schedule_failed", "mods_updated", "odd"):
            s.add(ServerEvent(server_id="x", kind=kind))
        s.add(ServerEvent(server_id="x", kind="started", category="players"))
        s.commit()
    events.backfill_categories(timeline)
    got = [(r.kind, r.category, r.touches_files) for r in _rows(timeline)]
    assert got == [
        ("started", "lifecycle", None),
        ("backup_failed", "backups", None),
        ("schedule_failed", "schedules", None),
        ("mods_updated", "changes", None),
        ("odd", "lifecycle", None),
        ("started", "players", None),  # an existing category is never rewritten
    ]
    events.backfill_categories(timeline)
    assert [(r.kind, r.category, r.touches_files) for r in _rows(timeline)] == got


# --- the sweeper loop ---------------------------------------------------------------


async def test_sweeper_runs_at_once_survives_a_failure_and_wakes(monkeypatch):
    passes: list[int] = []

    def fake_sweep() -> None:
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("first pass fails")

    monkeypatch.setattr(events, "sweep", fake_sweep)
    sweeper = events.Sweeper()
    sweeper.start()
    try:
        for _ in range(100):
            if passes:
                break
            await asyncio.sleep(0.01)
        assert len(passes) == 1  # ran at startup
        sweeper.wake()  # a category filled up: sweep again without waiting an hour
        for _ in range(100):
            if len(passes) >= 2:
                break
            await asyncio.sleep(0.01)
        assert len(passes) == 2
    finally:
        await sweeper.stop()
    sweeper.wake()  # stopped: a no-op


async def test_sweeper_sweeps_again_when_the_interval_elapses(monkeypatch):
    passes: list[int] = []
    monkeypatch.setattr(events, "sweep", lambda: passes.append(1))
    monkeypatch.setattr(events, "SWEEP_INTERVAL_S", 0.02)
    sweeper = events.Sweeper()
    sweeper.start()
    try:
        for _ in range(200):
            if len(passes) >= 3:
                break
            await asyncio.sleep(0.01)
        assert len(passes) >= 3  # never woken: each pass after the first is the interval's
    finally:
        await sweeper.stop()


def test_waking_a_sweeper_whose_loop_closed_is_ignored(monkeypatch, caplog):
    """A file handler in the thread pool can record (and wake the sweeper)
    after the app's loop closed without the sweeper being stopped."""
    monkeypatch.setattr(events, "sweep", lambda: None)
    sweeper = events.Sweeper()

    async def start_and_leave() -> None:
        sweeper.start()
        await asyncio.sleep(0)

    asyncio.run(start_and_leave())  # closes the loop; the sweeper was never stopped
    caplog.set_level(logging.DEBUG, logger="lectern.events")
    sweeper.wake()
    assert "loop closed, wake ignored" in caplog.text


def test_filling_a_category_wakes_the_sweeper(timeline, monkeypatch):
    sid = _server(timeline)
    woken: list[int] = []
    monkeypatch.setattr(events, "ROWS_PER_CATEGORY", 3)
    monkeypatch.setattr(events.sweeper, "wake", lambda: woken.append(1))
    for _ in range(4):
        events.record(sid, "console_command", "list")
    assert woken == [1]
