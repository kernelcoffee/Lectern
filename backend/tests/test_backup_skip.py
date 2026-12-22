"""Skipping a scheduled backup when nothing changed (backup_skip.py,
docs/explanation/backups.md).

Every case runs on real rows: Server, Backup, ServerEvent, ServerStat and
Setting rows in the in-memory engine, real archives on disk, the real
scheduler ``_fire``. Only the process manager is replaced, by a fake that
records every stop, start and console command.
"""

from __future__ import annotations

import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlmodel import Session, col, select

from lectern import backup_skip, events, scheduler
from lectern import backups as bk
from lectern.models import Backup, Schedule, Server, ServerEvent, ServerStat, Setting
from lectern.scheduler import scheduler_service
from lectern.servers import stats_sampler as ss
from lectern.servers.manager import NotRunning, manager
from lectern.servers.stats_sampler import StatsSampler, stats_sampler

_SKIP_RE = r"Backup skipped: nothing changed since [0-9]{8}-[0-9]{6}-[0-9]{6}\.zip"
_INCOMPLETE = "a record switch was off, or Lectern restarted, since the backup began"


# --- environment --------------------------------------------------------------


class _Msmp:
    """A connected management client that confirms every save."""

    connected = True

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def call(self, method, params=None, timeout=5.0):
        self.calls.append(method)
        # Autosave reported on (False would be an operator's save-off), every
        # save confirmed.
        return True


def _proc(*online: str, msmp: _Msmp | None = None) -> SimpleNamespace:
    return SimpleNamespace(msmp=msmp, roster=SimpleNamespace(online=lambda: list(online)))


@pytest.fixture(name="env")
def env_fixture(engine, timeline, monkeypatch, tmp_path):
    """The scheduler and the timeline on the test engine; a fake manager
    whose stop and start record their events like the real one."""
    env = SimpleNamespace(engine=engine, tmp=tmp_path, calls=[], running=False, proc=None)
    monkeypatch.setattr(scheduler, "engine", engine)
    monkeypatch.setattr(events, "_stamp_lost", False)
    monkeypatch.setattr(stats_sampler, "_players_seen", {})
    monkeypatch.setattr(bk, "_CONSOLE_FLUSH_GRACE", 0)
    monkeypatch.setattr(manager, "is_running", lambda sid: env.running)
    monkeypatch.setattr(manager, "get_process", lambda sid: env.proc)
    # The fake's process is the registered one while it runs (its stop is
    # reported at once), unless a test registers a process in the manager's
    # real table (one that exited unreported).
    monkeypatch.setattr(
        manager,
        "registered_process",
        lambda sid: manager._procs.get(sid, env.proc if env.running else None),
    )

    async def send(sid, command):
        env.calls.append(("send", command))
        if not env.running:
            raise NotRunning("Server is not running")

    async def stop(sid):
        env.calls.append(("stop",))
        env.running = False
        events.record(sid, "stopped", "Stopped")

    async def start(sid):
        env.calls.append(("start",))
        env.running = True
        events.record(sid, "started", "Started")

    monkeypatch.setattr(manager, "send", send)
    monkeypatch.setattr(manager, "stop", stop)
    monkeypatch.setattr(manager, "start", start)
    return env


def _server(env, *, name: str = "skip", **fields) -> str:
    server_dir = env.tmp / name
    (server_dir / "world").mkdir(parents=True)
    (server_dir / "logs").mkdir()
    (server_dir / "world/level.dat").write_bytes(b"WORLD")
    (server_dir / "server.properties").write_text("motd=hi\n")
    values = {"backup_skip_unchanged": True, "path": str(server_dir), **fields}
    with Session(env.engine) as s:
        server = Server(name=name, mc_version="1.21", **values)
        s.add(server)
        s.commit()
        return server.id


def _schedule(env, sid: str, *, one_time: bool = False) -> str:
    with Session(env.engine) as s:
        row = Schedule(server_id=sid, action="backup", cron="0 3 * * *", one_time=one_time)
        s.add(row)
        s.commit()
        return row.id


async def _archive(env, sid: str, trigger: str = "manual") -> str:
    with Session(env.engine) as s:
        backup = await bk.create_backup(s, s.get(Server, sid), trigger=trigger)
        return backup.filename


def _events(env, sid: str) -> list[tuple[str, str]]:
    with Session(env.engine) as s:
        rows = s.exec(
            select(ServerEvent).where(ServerEvent.server_id == sid).order_by(col(ServerEvent.id))
        ).all()
        return [(r.kind, r.message) for r in rows]


def _rows(env, sid: str) -> list[SimpleNamespace]:
    """The server's Backup rows, newest first."""
    with Session(env.engine) as s:
        rows = s.exec(
            select(Backup)
            .where(Backup.server_id == sid)
            .order_by(col(Backup.created_at).desc())
        ).all()
        return [SimpleNamespace(**r.model_dump()) for r in rows]


def _zips(sid: str) -> set[str]:
    return {p.name for p in bk._backups_dir(sid).glob("*.zip")}


def _decide(env, sid: str, now: datetime | None = None) -> backup_skip.Decision:
    with Session(env.engine) as s:
        return backup_skip.decide(s, s.get(Server, sid), now=now)


def _edit(env, model, key, **values) -> None:
    with Session(env.engine) as s:
        row = s.get(model, key)
        for name, value in values.items():
            setattr(row, name, value)
        s.add(row)
        s.commit()


def _ref_id(env, filename: str) -> str:
    with Session(env.engine) as s:
        return s.exec(select(Backup.id).where(Backup.filename == filename)).one()


def _set(env, key: str, value: str) -> None:
    with Session(env.engine) as s:
        row = s.get(Setting, key) or Setting(key=key, value=value)
        row.value = value
        s.add(row)
        s.commit()


def _insert_event(env, sid: str, kind: str, message: str = "", **fields) -> None:
    with Session(env.engine) as s:
        s.add(ServerEvent(server_id=sid, kind=kind, message=message, **fields))
        s.commit()


def _skip_text(filename: str) -> str:
    return f"Backup skipped: nothing changed since {filename}"


async def _idle(env, **fields) -> tuple[str, str]:
    """A server with the option on and one reference archive (manual, the
    server stopped), with nothing recorded since."""
    sid = _server(env, **fields)
    return sid, await _archive(env, sid)


# --- counts: every kind --------------------------------------------------------

_NOT_COUNTED = {
    "started",
    "stopped",
    "crashed",
    "crash_restart",
    "crash_gave_up",
    "backup_created",
    "backup_failed",
    "schedule_failed",
}
# Changes that, with touches_files false, only changed Lectern's own record.
_RECORD_ONLY = {
    "content_changed",
    "mods_updated",
    "properties_changed",
    "settings_changed",
    "files_changed",
    "playerlist_changed",
    "player_kicked",
    "world_imported",
    "version_changed",
    "proxy_linked",
    "eula_accepted",
    "schedule_changed",
    "backup_deleted",
    "pack_offered",
    "server_cloned",
    "server_created",
}
_ALWAYS_COUNTED = {
    "change_failed",
    "backup_restored",
    "player_joined",
    "player_left",
    "console_command",
    "future_kind",
}


def test_counts_table_covers_every_kind():
    """A kind added to events.KINDS must be classified here on purpose."""
    known = _NOT_COUNTED | _RECORD_ONLY | (_ALWAYS_COUNTED - {"future_kind"}) | {"schedule_ran"}
    assert set(events.KINDS) == known


@pytest.mark.parametrize("kind", sorted(_NOT_COUNTED | _RECORD_ONLY | _ALWAYS_COUNTED))
@pytest.mark.parametrize("touches_files", [False, True, None])
def test_counts_by_kind(kind, touches_files):
    message = "Settings changed: name" if kind == "settings_changed" else "x"
    if kind in _NOT_COUNTED:
        expected = False
    elif kind in _RECORD_ONLY:
        expected = touches_files is not False
    else:
        expected = True
    assert backup_skip.counts(kind, touches_files, message) is expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Start", False),
        ("Stop", False),
        ("Restart", False),
        ("Backup", False),
        ("Backup skipped: nothing changed since 20261221-030000-000123.zip", False),
        ("Mod update: everything up to date", False),
        ("Mod update: Sodium 0.9.0 → 0.9.1", True),
        ("Command: say hi", True),
        ("Backup skipped: by hand", True),
        ("Backup skipped: nothing changed since ../../x.zip", True),
        ("start", True),
        ("Backup ", True),
        ("", True),
    ],
)
@pytest.mark.parametrize("touches_files", [None, False])
def test_counts_schedule_ran_by_text(message, expected, touches_files):
    assert backup_skip.counts("schedule_ran", touches_files, message) is expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Settings changed: name, backups kept", False),
        ("Settings changed: backup exclusions", False),
        ("Settings changed: " + "x" * (511 - len("Settings changed: ")), False),
        ("Settings changed: " + "x" * (512 - len("Settings changed: ")), True),
        ("Something changed: name", True),
        ("", True),
    ],
)
def test_counts_settings_changed_trusts_only_its_own_text(message, expected):
    assert backup_skip.counts("settings_changed", False, message) is expected


# --- the scheduled run ---------------------------------------------------------


async def test_option_off_archives_without_reading_for_a_decision(env, monkeypatch):
    sid = _server(env, backup_skip_unchanged=False)
    schedule_id = _schedule(env, sid)
    await scheduler_service._fire(schedule_id)
    decided: list[str] = []
    monkeypatch.setattr(backup_skip, "decide", lambda *a, **k: decided.append("called"))
    await scheduler_service._fire(schedule_id)

    assert decided == []
    rows = _rows(env, sid)
    assert len(rows) == 2 and len(_zips(sid)) == 2
    assert {r.trigger for r in rows} == {"scheduled"}
    assert all(r.event_marker is not None and r.started_at is not None for r in rows)
    assert [kind for kind, _ in _events(env, sid)] == [
        "backup_created",
        "schedule_ran",
        "backup_created",
        "schedule_ran",
    ]
    assert _events(env, sid)[-1] == ("schedule_ran", "Backup")


async def test_idle_run_skips_with_exactly_one_event(env):
    sid = _server(env)
    schedule_id = _schedule(env, sid)
    await scheduler_service._fire(schedule_id)  # no reference yet: archives
    [ref] = _rows(env, sid)
    before = _events(env, sid)

    await scheduler_service._fire(schedule_id)

    assert [r.filename for r in _rows(env, sid)] == [ref.filename]
    assert _zips(sid) == {ref.filename}
    assert _events(env, sid) == [*before, ("schedule_ran", _skip_text(ref.filename))]
    assert env.calls == []


@pytest.mark.parametrize("stop_for_backup", [False, True])
async def test_skip_on_a_running_server_sends_nothing(env, stop_for_backup):
    env.running = True
    env.proc = _proc(msmp=_Msmp())
    sid = _server(env, backup_stop_server=stop_for_backup)
    ref = await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is not None
    env.calls.clear()
    env.proc.msmp.calls.clear()
    before = _events(env, sid)

    await scheduler_service._fire(_schedule(env, sid))

    assert env.calls == [] and env.proc.msmp.calls == []
    assert env.running is True
    assert _events(env, sid) == [*before, ("schedule_ran", _skip_text(ref))]


async def test_skip_deletes_nothing_beyond_retention(env):
    sid = _server(env, backup_max=5)
    for _ in range(3):
        await _archive(env, sid)
    _edit(env, Server, sid, backup_max=1)
    rows_before = [r.filename for r in _rows(env, sid)]

    await scheduler_service._fire(_schedule(env, sid))

    assert [r.filename for r in _rows(env, sid)] == rows_before
    assert _zips(sid) == set(rows_before)
    assert _events(env, sid)[-1] == ("schedule_ran", _skip_text(rows_before[0]))


async def test_two_idle_runs_both_skip_naming_the_same_archive(env):
    sid, ref = await _idle(env)
    schedule_id = _schedule(env, sid)
    await scheduler_service._fire(schedule_id)
    await scheduler_service._fire(schedule_id)
    assert _events(env, sid)[-2:] == [("schedule_ran", _skip_text(ref))] * 2
    assert len(_rows(env, sid)) == 1


async def test_a_change_archives_then_the_next_idle_run_skips_against_it(env):
    sid, _ref = await _idle(env)
    schedule_id = _schedule(env, sid)
    events.record_file_change(sid, "Saved server.properties")

    await scheduler_service._fire(schedule_id)
    newest = _rows(env, sid)[0]
    assert newest.trigger == "scheduled" and len(_rows(env, sid)) == 2
    assert _events(env, sid)[-1] == ("schedule_ran", "Backup")

    await scheduler_service._fire(schedule_id)
    assert _events(env, sid)[-1] == ("schedule_ran", _skip_text(newest.filename))


async def test_a_manual_archive_is_a_reference(env):
    sid = _server(env)
    manual = await _archive(env, sid, "manual")
    await scheduler_service._fire(_schedule(env, sid))
    assert _events(env, sid)[-1] == ("schedule_ran", _skip_text(manual))


async def test_manual_backup_is_never_skipped(env, client):
    sid, _ref = await _idle(env)
    resp = client.post(f"/api/servers/{sid}/backups")
    assert resp.status_code == 201, resp.text
    assert len(_rows(env, sid)) == 2
    assert _events(env, sid)[-1][0] == "backup_created"


async def test_one_time_schedule_is_never_skipped(env):
    sid, _ref = await _idle(env)
    schedule_id = _schedule(env, sid, one_time=True)
    await scheduler_service._fire(schedule_id)
    assert len(_rows(env, sid)) == 2
    assert _events(env, sid)[-1] == ("schedule_ran", "Backup")
    with Session(env.engine) as s:
        assert s.get(Schedule, schedule_id) is None


async def test_proxy_is_never_skipped(env):
    sid, _ref = await _idle(env, type="velocity")
    schedule_id = _schedule(env, sid)
    await scheduler_service._fire(schedule_id)
    await scheduler_service._fire(schedule_id)
    assert len(_rows(env, sid)) == 3
    assert [m for k, m in _events(env, sid) if k == "schedule_ran"] == ["Backup", "Backup"]


async def test_uninstalled_server_fails_as_today(env):
    sid = _server(env, path="")
    await scheduler_service._fire(_schedule(env, sid))
    assert _events(env, sid) == [("schedule_failed", "backup: Server is not installed yet")]


async def test_non_skipping_run_logs_its_reason_and_records_as_usual(env, caplog):
    sid, _ref = await _idle(env)
    events.record(sid, "console_command", "op secret-password-123")
    before = _events(env, sid)
    with caplog.at_level("INFO", logger="lectern.scheduler"):
        await scheduler_service._fire(_schedule(env, sid))
    new_events = _events(env, sid)[len(before):]
    assert [kind for kind, _ in new_events] == ["backup_created", "schedule_ran"]
    assert new_events[-1] == ("schedule_ran", "Backup")
    assert f"scheduled backup of {sid} not skipped: " in caplog.text
    assert "'console_command'" in caplog.text
    assert "secret-password-123" not in caplog.text


async def test_skip_event_is_on_the_server_timeline_not_the_dashboard(env, client):
    sid, ref = await _idle(env)
    await scheduler_service._fire(_schedule(env, sid))
    timeline = client.get(f"/api/servers/{sid}/events").json()
    assert timeline[0]["kind"] == "schedule_ran"
    assert timeline[0]["category"] == "schedules"
    assert timeline[0]["message"] == _skip_text(ref)
    assert timeline[0]["touches_files"] is None
    filtered = client.get(f"/api/servers/{sid}/events", params={"category": "schedules"})
    assert [e["message"] for e in filtered.json()] == [_skip_text(ref)]
    dashboard = client.get("/api/events").json()
    assert all(not e["message"].startswith("Backup skipped") for e in dashboard)
    assert len(events.DASHBOARD_KINDS) == 10 and "schedule_ran" not in events.DASHBOARD_KINDS


async def test_backup_list_exposes_no_marker(env, client):
    sid, _ref = await _idle(env)
    [item] = client.get(f"/api/servers/{sid}/backups").json()
    assert set(item) == {"id", "server_id", "filename", "size_bytes", "created_at", "trigger"}


# --- what is not a change ------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "message", "touches_files"),
    [
        ("started", "Started", None),
        ("stopped", "Stopped", None),
        ("crashed", "Crashed", None),
        ("crash_restart", "Restarting", None),
        ("crash_gave_up", "Gave up", None),
        ("schedule_changed", "Schedule added", False),
        ("backup_deleted", "x.zip", False),
        ("player_kicked", "Kicked Steve", False),
        ("settings_changed", "Settings changed: memory, backups kept", False),
        ("backup_created", "x.zip (manual)", None),
        ("backup_failed", "disk full", None),
        ("schedule_failed", "backup: boom", None),
        ("schedule_ran", "Start", None),
        ("schedule_ran", "Stop", None),
        ("schedule_ran", "Restart", None),
        ("schedule_ran", "Backup", None),
        ("schedule_ran", "Mod update: everything up to date", None),
    ],
)
async def test_not_a_change_still_skips(env, kind, message, touches_files):
    sid, ref = await _idle(env)
    events.record(sid, kind, message, touches_files=touches_files)
    decision = _decide(env, sid)
    assert decision == backup_skip.Decision(skip=True, reason="nothing changed", reference=ref)


async def test_a_previous_skip_event_is_not_a_change(env):
    sid, ref = await _idle(env)
    events.record(sid, "schedule_ran", _skip_text(ref))
    assert _decide(env, sid).skip is True


async def test_stop_for_backup_events_around_the_reference_are_not_a_change(env):
    env.running = True
    env.proc = _proc()
    sid = _server(env, backup_stop_server=True)
    ref = await _archive(env, sid)
    assert [k for k, _ in _events(env, sid)] == ["stopped", "started", "backup_created"]
    decision = _decide(env, sid)
    assert decision.skip is True and decision.reference == ref


async def test_counted_events_of_another_server_do_not_matter(env):
    sid, _ref = await _idle(env)
    other = _server(env, name="other")
    events.record(other, "console_command", "say hi")
    events.record(other, "player_joined", "Steve")
    assert _decide(env, sid).skip is True


# --- what is a change ------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "message", "touches_files"),
    [
        ("files_changed", "Saved a.yml", True),
        ("properties_changed", "Properties changed: motd", True),
        ("content_changed", "Installed Sodium", True),
        ("version_changed", "1.21 → 1.21.1", True),
        ("world_imported", "world.zip", True),
        ("settings_changed", "Settings changed: port", True),
        ("content_changed", "Installed Sodium", None),
        ("change_failed", "Install failed partway", True),
        ("console_command", "say hi", None),
        ("schedule_ran", "Command: say hi", None),
        ("schedule_ran", "Mod update: Sodium 0.9.0 → 0.9.1", None),
        ("schedule_ran", "Something new", None),
        ("player_joined", "Steve", None),
        ("player_left", "Steve", None),
        ("backup_restored", "x.zip", None),
        ("settings_changed", "Changed by another tool", False),
        ("settings_changed", "Settings changed: " + "x" * 600, False),
    ],
)
async def test_a_counted_event_archives(env, kind, message, touches_files):
    sid, _ref = await _idle(env)
    events.record(sid, kind, message, touches_files=touches_files)
    assert _decide(env, sid) == backup_skip.Decision(
        False, f"change since the backup began: {kind!r}"
    )


@pytest.mark.parametrize("category", [None, "lifecycle", "changes", "foreign"])
async def test_an_unknown_kind_archives_whatever_its_category(env, category):
    sid, _ref = await _idle(env)
    _insert_event(env, sid, "future_kind", "x", category=category, touches_files=False)
    assert _decide(env, sid).skip is False


async def test_a_file_saved_during_the_zip_archives_next_time(env, monkeypatch):
    sid = _server(env)
    real = bk._write_archive

    def save_during_zip(*args, **kwargs):
        events.record_file_change(sid, "Saved world/level.dat")
        return real(*args, **kwargs)

    monkeypatch.setattr(bk, "_write_archive", save_during_zip)
    await _archive(env, sid)
    monkeypatch.setattr(bk, "_write_archive", real)
    kinds = [k for k, _ in _events(env, sid)]
    assert kinds == ["files_changed", "backup_created"]
    assert _decide(env, sid).skip is False


async def test_a_failed_scheduled_backup_leaves_the_older_reference(env, monkeypatch):
    sid, ref = await _idle(env)
    schedule_id = _schedule(env, sid)
    events.record(sid, "console_command", "say hi")

    def broken(*args, **kwargs):
        raise bk.BackupError("disk full")

    monkeypatch.setattr(bk, "_write_archive", broken)
    await scheduler_service._fire(schedule_id)
    assert [r.filename for r in _rows(env, sid)] == [ref]
    assert _events(env, sid)[-2:] == [
        ("backup_failed", "disk full"),
        ("schedule_failed", "backup: disk full"),
    ]
    # The console command is still above the older archive's marker.
    assert _decide(env, sid).skip is False


# --- the reference -------------------------------------------------------------


async def test_no_reference_archives(env):
    sid = _server(env)
    assert _decide(env, sid) == backup_skip.Decision(False, "no backup yet")


async def test_newest_row_without_marker_archives_even_if_an_older_has_one(env, tmp_path):
    sid, _ref = await _idle(env)
    upload = tmp_path / "up.zip"
    with zipfile.ZipFile(upload, "w") as zf:
        zf.writestr("server.properties", "motd=up\n")
    staged = bk.upload_staging_dir(sid) / "staged.zip"
    staged.write_bytes(upload.read_bytes())
    with Session(env.engine) as s:
        await bk.import_backup(s, s.get(Server, sid), staged, size=staged.stat().st_size)
    newest = _rows(env, sid)[0]
    assert newest.trigger == "uploaded" and newest.event_marker is None
    assert newest.started_at is None
    assert _decide(env, sid).reason == "newest backup has no marker"


async def test_reference_written_before_the_upgrade_archives(env):
    sid, ref = await _idle(env)
    _edit(env, Backup, _ref_id(env, ref), event_marker=None, started_at=None, excluded=None)
    assert _decide(env, sid).skip is False


async def test_reference_without_start_time_archives(env):
    sid, ref = await _idle(env)
    _edit(env, Backup, _ref_id(env, ref), started_at=None)
    assert _decide(env, sid).reason == "newest backup has no marker"


async def test_reference_file_missing_archives(env):
    sid, ref = await _idle(env)
    (bk._backups_dir(sid) / ref).unlink()
    assert _decide(env, sid).reason == "newest backup archive missing or changed"


async def test_reference_file_of_another_size_archives(env):
    sid, ref = await _idle(env)
    with (bk._backups_dir(sid) / ref).open("ab") as fh:
        fh.write(b"tail")
    assert _decide(env, sid).reason == "newest backup archive missing or changed"


async def test_reference_file_that_is_a_symlink_archives(env, tmp_path):
    sid, ref = await _idle(env)
    path = bk._backups_dir(sid) / ref
    elsewhere = tmp_path / "elsewhere.zip"
    path.rename(elsewhere)
    path.symlink_to(elsewhere)
    assert _decide(env, sid).reason == "newest backup archive missing or changed"


@pytest.mark.parametrize("filename", ["../../escape.zip", "20261221-030000.zip", "x.zip"])
async def test_reference_with_a_foreign_filename_archives(env, filename):
    sid, ref = await _idle(env)
    _edit(env, Backup, _ref_id(env, ref), filename=filename)
    assert _decide(env, sid).reason == "newest backup has an unexpected filename"


async def test_newest_deleted_by_hand_falls_back_to_the_previous(env):
    sid = _server(env)
    older = await _archive(env, sid)
    newer = await _archive(env, sid)
    with Session(env.engine) as s:
        bk.delete_backup(s, s.exec(select(Backup).where(Backup.filename == newer)).one())
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", older)


async def test_newest_deleted_by_hand_with_a_change_above_the_older_marker(env):
    sid = _server(env)
    await _archive(env, sid)
    events.record(sid, "console_command", "say hi")
    newer = await _archive(env, sid)
    with Session(env.engine) as s:
        bk.delete_backup(s, s.exec(select(Backup).where(Backup.filename == newer)).one())
    assert _decide(env, sid).skip is False


async def test_newest_deleted_by_hand_leaving_a_row_without_marker(env):
    sid = _server(env)
    older = await _archive(env, sid)
    _edit(env, Backup, _ref_id(env, older), event_marker=None)
    newer = await _archive(env, sid)
    with Session(env.engine) as s:
        bk.delete_backup(s, s.exec(select(Backup).where(Backup.filename == newer)).one())
    assert _decide(env, sid).reason == "newest backup has no marker"


# --- times ---------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


async def test_maximum_age_default_seven_days(env):
    sid, _ref = await _idle(env)
    assert _decide(env, sid, now=_now() + timedelta(days=1)).skip is True
    assert _decide(env, sid, now=_now() + timedelta(days=6, hours=23)).skip is True
    decision = _decide(env, sid, now=_now() + timedelta(days=8))
    assert decision.reason == "newest backup older than the maximum age"


async def test_maximum_age_from_the_settings_page(env):
    sid, _ref = await _idle(env)
    _set(env, "backup_skip_max_age_days", "3")
    assert _decide(env, sid, now=_now() + timedelta(days=2)).skip is True
    assert _decide(env, sid, now=_now() + timedelta(days=4)).skip is False


async def test_maximum_age_counts_from_the_rows_without_injected_time(env):
    sid, ref = await _idle(env)
    old = datetime.now(UTC) - timedelta(days=8)
    _edit(env, Backup, _ref_id(env, ref), created_at=old, started_at=old)
    # The rows above the marker are newer than the rewound start: the
    # maximum age decides first.
    assert _decide(env, sid).reason == "newest backup older than the maximum age"


@pytest.mark.parametrize(("stored", "days"), [("0", 1), ("-5", 1), ("100000", 365), ("12", 12)])
def test_maximum_age_is_clamped(engine, stored, days):
    with Session(engine) as s:
        s.add(Setting(key="backup_skip_max_age_days", value=stored))
        s.commit()
        assert backup_skip._max_age(s) == timedelta(days=days)


@pytest.mark.parametrize(("env_value", "days"), [("0", 1), ("100000", 365)])
def test_maximum_age_environment_default_is_clamped(engine, monkeypatch, env_value, days):
    from lectern import config

    monkeypatch.setenv("LECTERN_BACKUP_SKIP_MAX_AGE_DAYS", env_value)
    config.get_settings.cache_clear()
    try:
        with Session(engine) as s:
            assert backup_skip._max_age(s) == timedelta(days=days)
    finally:
        monkeypatch.delenv("LECTERN_BACKUP_SKIP_MAX_AGE_DAYS")
        config.get_settings.cache_clear()


@pytest.mark.parametrize("field", ["created_at", "started_at"])
async def test_reference_dated_in_the_future_archives(env, field):
    sid, ref = await _idle(env)
    _edit(env, Backup, _ref_id(env, ref), **{field: _now() + timedelta(hours=1)})
    assert _decide(env, sid).reason == "newest backup dated in the future"


@pytest.mark.parametrize("category", list(events.CATEGORIES))
async def test_retention_shorter_than_the_reference_age_archives(env, category):
    sid, _ref = await _idle(env)
    _set(env, f"timeline_{category}_days", "1")
    assert _decide(env, sid, now=_now() + timedelta(hours=12)).skip is True
    decision = _decide(env, sid, now=_now() + timedelta(days=1))
    assert decision.reason == "timeline retention shorter than the backup's age"


async def test_changes_retention_of_one_day_and_a_two_day_old_reference(env):
    sid, _ref = await _idle(env)
    _set(env, "timeline_changes_days", "1")
    assert _decide(env, sid, now=_now() + timedelta(days=2)).skip is False


# --- record switches and the stamp -------------------------------------------


@pytest.mark.parametrize("category", ["players", "changes", "console", "schedules"])
async def test_a_switch_off_now_archives(env, category):
    sid, _ref = await _idle(env)
    _set(env, f"timeline_record_{category}", "0")
    assert _decide(env, sid).reason == "a record switch is off"


async def test_a_switch_off_when_the_reference_began_leaves_no_marker(env, client):
    sid = _server(env)
    assert client.patch("/api/settings", json={"timeline_record_players": 0}).status_code == 200
    ref = await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is None
    assert client.patch("/api/settings", json={"timeline_record_players": 1}).status_code == 200
    assert ref in _zips(sid)
    assert _decide(env, sid).reason == "newest backup has no marker"


async def test_a_switch_turned_off_and_on_after_the_reference_archives(env, client):
    sid, _ref = await _idle(env)
    assert client.patch("/api/settings", json={"timeline_record_console": 0}).status_code == 200
    assert client.patch("/api/settings", json={"timeline_record_console": 1}).status_code == 200
    with Session(env.engine) as s:
        assert events.switches_off(s) == []
    assert _decide(env, sid).reason == _INCOMPLETE


async def test_a_switch_turned_off_and_on_before_the_reference_still_skips(env, client):
    sid = _server(env)
    assert client.patch("/api/settings", json={"timeline_record_changes": 0}).status_code == 200
    assert client.patch("/api/settings", json={"timeline_record_changes": 1}).status_code == 200
    ref = await _archive(env, sid)
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)


async def test_a_switch_off_by_environment_in_an_earlier_run_archives(env, monkeypatch):
    from lectern import config

    sid, _ref = await _idle(env)
    # The next start of Lectern runs with the switch off through its default.
    monkeypatch.setenv("LECTERN_TIMELINE_RECORD_PLAYERS", "false")
    config.get_settings.cache_clear()
    try:
        events.stamp_if_recording_off()
    finally:
        monkeypatch.delenv("LECTERN_TIMELINE_RECORD_PLAYERS")
        config.get_settings.cache_clear()
    # Restarted again with the switch on: the stamp outlives that run.
    with Session(env.engine) as s:
        assert events.switches_off(s) == []
    assert _decide(env, sid).reason == _INCOMPLETE


async def test_the_sweep_renews_the_stamp_while_a_switch_is_off(env):
    _set(env, "timeline_record_console", "0")
    events.sweep()
    with Session(env.engine) as s:
        first = events.recording_off_at(s)
    assert first is not None
    events.sweep()
    with Session(env.engine) as s:
        assert events.recording_off_at(s) >= first


async def test_the_sweep_leaves_no_stamp_while_every_switch_is_on(env):
    events.sweep()
    with Session(env.engine) as s:
        assert s.get(Setting, events.RECORDING_OFF_KEY) is None


@pytest.mark.parametrize("value", ["not a time", "2026-13-45T00:00:00"])
async def test_an_unreadable_stamp_archives(env, value):
    sid, _ref = await _idle(env)
    _set(env, events.RECORDING_OFF_KEY, value)
    assert _decide(env, sid).reason == "record-switch stamp unreadable"


async def test_a_stamp_later_than_now_archives(env):
    sid = _server(env)
    _set(env, events.RECORDING_OFF_KEY, (_now() + timedelta(days=30)).isoformat())
    await _archive(env, sid)
    assert _decide(env, sid).reason == _INCOMPLETE


async def test_a_naive_stamp_before_the_reference_still_skips(env):
    sid = _server(env)
    _set(env, events.RECORDING_OFF_KEY, (_now() - timedelta(hours=2)).replace(tzinfo=None)
         .isoformat())
    await _archive(env, sid)
    assert _decide(env, sid).skip is True


_FAIL_STAMP = """
CREATE TRIGGER no_stamp_{op} BEFORE {op} ON setting
WHEN NEW.key = 'timeline_recording_off_at'
BEGIN SELECT RAISE(ABORT, 'stamp refused'); END
"""


async def test_a_lost_stamp_archives_until_one_is_written(env, client):
    sid, _ref = await _idle(env)
    with env.engine.begin() as conn:
        for op in ("INSERT", "UPDATE"):
            conn.execute(text(_FAIL_STAMP.format(op=op)))

    resp = client.patch("/api/settings", json={"timeline_record_players": 0})
    assert resp.status_code == 200
    assert events.stamp_lost() is True
    resp = client.patch("/api/settings", json={"timeline_record_players": 1})
    assert resp.status_code == 200
    assert {i["key"]: i["value"] for i in resp.json()}["timeline_record_players"] == 1
    assert _decide(env, sid).reason == "record-switch stamp lost"
    await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is None  # a new archive vouches for nothing

    with env.engine.begin() as conn:
        for op in ("INSERT", "UPDATE"):
            conn.execute(text(f"DROP TRIGGER no_stamp_{op}"))
    # Any later settings change writes the stamp again and clears the loss.
    assert client.patch("/api/settings", json={"max_file_upload_mb": 100}).status_code == 200
    assert events.stamp_lost() is False
    ref = await _archive(env, sid)
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)


async def test_a_refused_settings_patch_writes_no_stamp(env, client):
    resp = client.patch(
        "/api/settings", json={"timeline_record_players": 0, "backup_skip_max_age_days": 0}
    )
    assert resp.status_code == 422
    with Session(env.engine) as s:
        assert s.get(Setting, events.RECORDING_OFF_KEY) is None


# --- someone online --------------------------------------------------------------


async def test_someone_on_the_roster_now_archives(env):
    sid, _ref = await _idle(env)
    env.running = True
    env.proc = _proc("bot_1")
    assert _decide(env, sid).reason == "someone online"


async def test_someone_online_at_the_reference_leaves_no_marker(env):
    sid = _server(env)
    env.running = True
    env.proc = _proc("Steve")
    await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is None
    # The server crashed: no leave was recorded and the roster is gone.
    env.running = False
    env.proc = None
    schedule_id = _schedule(env, sid)
    await scheduler_service._fire(schedule_id)
    assert _events(env, sid)[-1] == ("schedule_ran", "Backup")
    # That archive began with nobody online: the next run can skip.
    newest = _rows(env, sid)[0]
    assert newest.event_marker is not None
    await scheduler_service._fire(schedule_id)
    assert _events(env, sid)[-1] == ("schedule_ran", _skip_text(newest.filename))


async def test_an_unreadable_roster_at_the_start_leaves_no_marker(env):
    sid = _server(env)
    env.running = True
    env.proc = SimpleNamespace(msmp=None)  # no roster at all
    ref = await _archive(env, sid)
    assert ref in _zips(sid)
    assert _rows(env, sid)[0].event_marker is None


async def test_a_roster_that_raises_at_the_start_leaves_no_marker(env):
    def broken():
        raise RuntimeError("roster gone")

    sid = _server(env)
    env.running = True
    env.proc = SimpleNamespace(msmp=None, roster=SimpleNamespace(online=broken))
    await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is None


async def test_players_seen_by_the_ping_since_the_reference_archive(env):
    sid, _ref = await _idle(env)
    with Session(env.engine) as s:
        s.add(ServerStat(server_id=sid, created_at=_now() - timedelta(hours=1), players_online=2))
        s.commit()
    assert _decide(env, sid).skip is True  # before the reference began
    with Session(env.engine) as s:
        s.add(ServerStat(server_id=sid, players_online=1))
        s.add(ServerStat(server_id=sid, players_online=0))
        s.commit()
    assert _decide(env, sid).reason == "players seen online since the backup began"


async def test_the_snapshot_reads_the_roster_after_the_marker(env):
    """A join landing between the marker and the roster read has an id above
    the marker, so the next decision sees it."""
    sid = _server(env)
    env.running = True

    def online():
        events.record(sid, "player_joined", "Steve")
        return []

    env.proc = SimpleNamespace(msmp=_Msmp(), roster=SimpleNamespace(online=online))
    await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is not None
    env.proc = _proc()
    assert _decide(env, sid).reason == "change since the backup began: 'player_joined'"


# --- archives that cannot vouch for the world ----------------------------------


async def test_not_flushed_leaves_no_marker(env, monkeypatch):
    sid = _server(env)
    env.running = True
    env.proc = _proc()

    async def refuse(server_id, command):
        env.calls.append(("send", command))
        raise NotRunning("Server is not running")

    monkeypatch.setattr(manager, "send", refuse)
    await _archive(env, sid)
    assert _events(env, sid)[-1][1].endswith("(manual, not flushed)")
    assert _rows(env, sid)[0].event_marker is None


async def test_a_server_started_during_the_zip_leaves_no_marker(env, monkeypatch):
    sid = _server(env)
    real = bk._write_archive

    def started_meanwhile(*args, **kwargs):
        env.running = True
        return real(*args, **kwargs)

    monkeypatch.setattr(bk, "_write_archive", started_meanwhile)
    await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is None
    assert _decide(env, sid).skip is False


async def test_a_server_stopped_during_the_zip_leaves_no_marker(env, monkeypatch):
    sid = _server(env)
    env.running = True
    env.proc = _proc(msmp=_Msmp())
    real = bk._write_archive

    def stopped_meanwhile(*args, **kwargs):
        env.running = False
        return real(*args, **kwargs)

    monkeypatch.setattr(bk, "_write_archive", stopped_meanwhile)
    await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is None


async def test_a_process_replaced_during_the_zip_leaves_no_marker_without_events(
    env, monkeypatch
):
    """A crash and its restart whose events were dropped (the timeline is
    best effort): the process object changed while the zip read the world."""
    sid = _server(env)
    env.running = True
    env.proc = _proc(msmp=_Msmp())
    real = bk._write_archive

    def replaced_meanwhile(*args, **kwargs):
        env.proc = _proc(msmp=_Msmp())
        return real(*args, **kwargs)

    monkeypatch.setattr(bk, "_write_archive", replaced_meanwhile)
    await _archive(env, sid)
    assert [k for k, _ in _events(env, sid)] == ["backup_created"]
    assert _rows(env, sid)[0].event_marker is None
    assert _decide(env, sid).skip is False


def test_registered_process_includes_an_exited_unreported_process():
    """get_process hides an exited process; registered_process does not, so
    a process that exited but was not yet deregistered is still seen."""
    owner = type(manager)()
    exited = SimpleNamespace(running=False)
    owner._procs["s"] = exited
    assert owner.get_process("s") is None
    assert owner.registered_process("s") is exited
    assert owner.registered_process("other") is None


async def test_an_exited_process_deregistered_during_the_zip_leaves_no_marker(
    env, monkeypatch
):
    """A process that had exited before the zip, unreported, is deregistered
    during it with its crashed event dropped (best effort): the registered
    process changed while the zip read the world, so no marker."""
    real_manager = type(manager)
    monkeypatch.setattr(manager, "get_process", real_manager.get_process.__get__(manager))
    sid = _server(env)
    manager._procs[sid] = SimpleNamespace(
        running=False, msmp=None, roster=SimpleNamespace(online=list)
    )
    real = bk._write_archive

    def reported_meanwhile(*args, **kwargs):
        manager._procs.pop(sid, None)
        return real(*args, **kwargs)

    monkeypatch.setattr(bk, "_write_archive", reported_meanwhile)
    try:
        await _archive(env, sid)
    finally:
        manager._procs.pop(sid, None)
    assert [k for k, _ in _events(env, sid)] == ["backup_created"]
    assert _rows(env, sid)[0].event_marker is None
    assert _decide(env, sid).skip is False


async def test_an_exited_process_registered_throughout_the_zip_keeps_the_marker(
    env, monkeypatch
):
    """The same exited process registered before and after the zip: nothing
    came or went, so the archive still vouches for the world."""
    real_manager = type(manager)
    monkeypatch.setattr(manager, "get_process", real_manager.get_process.__get__(manager))
    sid = _server(env)
    manager._procs[sid] = SimpleNamespace(
        running=False, msmp=None, roster=SimpleNamespace(online=list)
    )
    try:
        ref = await _archive(env, sid)
    finally:
        manager._procs.pop(sid, None)
    assert _rows(env, sid)[0].event_marker is not None
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)


async def test_another_servers_process_events_during_the_zip_keep_the_marker(
    env, monkeypatch
):
    sid = _server(env)
    other = _server(env, name="other")
    real = bk._write_archive

    def other_started_and_crashed(*args, **kwargs):
        events.record(other, "started", "Started")
        events.record(other, "crashed", "Crashed (exit code 1)")
        return real(*args, **kwargs)

    monkeypatch.setattr(bk, "_write_archive", other_started_and_crashed)
    ref = await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is not None
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)


async def test_an_unreadable_event_id_before_the_zip_leaves_no_marker(env, monkeypatch):
    """The snapshot reads its marker; the read just before the zip fails. The
    backup succeeds as usual and cannot vouch for the world."""
    sid = _server(env)
    real = backup_skip._max_event_id
    reads: list[int] = []

    def fails_after_the_snapshot(session):
        reads.append(1)
        if len(reads) > 1:
            raise RuntimeError("database locked")
        return real(session)

    with monkeypatch.context() as patch:
        patch.setattr(backup_skip, "_max_event_id", fails_after_the_snapshot)
        ref = await _archive(env, sid)
    assert len(reads) == 2
    assert _events(env, sid) == [("backup_created", f"{ref} (manual)")]
    assert _rows(env, sid)[0].event_marker is None
    assert _decide(env, sid).skip is False


async def test_process_changed_since_counts_only_this_servers_lifecycle(env):
    sid = _server(env)
    other = _server(env, name="other")
    with Session(env.engine) as s:
        marker = backup_skip.event_id_now(s, sid)
        assert marker == 0
        assert backup_skip.process_changed_since(s, sid, None) is True
        events.record(sid, "player_joined", "Steve")
        events.record(sid, "backup_created", "x.zip (manual)")
        events.record(other, "crash_gave_up", "crashed 4 times in a row")
        assert backup_skip.process_changed_since(s, sid, marker) is False
        for kind in ("started", "stopped", "crashed", "crash_restart", "crash_gave_up"):
            before = backup_skip.event_id_now(s, sid)
            events.record(sid, kind, kind)
            assert backup_skip.process_changed_since(s, sid, before) is True
            after = backup_skip.event_id_now(s, sid)
            assert backup_skip.process_changed_since(s, sid, after) is False


async def test_process_changed_since_answers_true_on_a_failing_read(env):
    sid = _server(env)
    with env.engine.begin() as conn:
        conn.execute(text("DROP TABLE serverevent"))
    with Session(env.engine) as s:
        assert backup_skip.event_id_now(s, sid) is None
        assert backup_skip.process_changed_since(s, sid, 0) is True


async def test_a_running_server_kept_up_through_the_zip_keeps_its_marker(env):
    sid = _server(env)
    env.running = True
    env.proc = _proc(msmp=_Msmp())
    await _archive(env, sid)
    assert _events(env, sid)[-1][1].endswith("flushed via management protocol)")
    assert _rows(env, sid)[0].event_marker is not None


async def test_an_unreadable_file_leaves_no_marker(env, monkeypatch):
    sid = _server(env)
    real_write = zipfile.ZipFile.write

    def write(self, filename, arcname=None, *args, **kwargs):
        if arcname == "world/level.dat":
            raise PermissionError("unreadable")
        return real_write(self, filename, arcname, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "write", write)
    ref = await _archive(env, sid)
    with zipfile.ZipFile(bk._backups_dir(sid) / ref) as zf:
        assert zf.namelist() == ["server.properties"]
    assert _rows(env, sid)[0].event_marker is None


def test_write_archive_counts_vanished_files_but_not_excluded_ones(tmp_path, monkeypatch):
    server_dir = tmp_path / "srv"
    (server_dir / "world").mkdir(parents=True)
    (server_dir / "world/level.dat").write_bytes(b"W")
    (server_dir / "session.lock").write_bytes(b"L")
    real_rglob = Path.rglob

    def rglob(self, pattern):
        listed = list(real_rglob(self, pattern))
        return [*listed, self / "logs/gone.log", self / "session.lock"]

    monkeypatch.setattr(Path, "rglob", rglob)
    written = bk._write_archive(
        server_dir, tmp_path / "out/a.zip", prefixes=["logs"], compress=False
    )
    assert written.missed == 0
    (server_dir / "session.lock").unlink()
    monkeypatch.setattr(
        Path, "rglob", lambda self, pattern: [*real_rglob(self, pattern), self / "world/r.mca"]
    )
    written = bk._write_archive(
        server_dir, tmp_path / "out/b.zip", prefixes=["logs"], compress=False
    )
    assert written.missed == 1
    with zipfile.ZipFile(tmp_path / "out/b.zip") as zf:
        assert zf.namelist() == ["world/level.dat"]


async def _console_flushed_after_a_leave(env, minutes_before: float) -> tuple[str, str]:
    sid = _server(env)
    _insert_event(
        env,
        sid,
        "player_left",
        "Steve",
        category="players",
        created_at=_now() - timedelta(minutes=minutes_before),
    )
    env.running = True
    env.proc = _proc()  # no management client: the console flush
    ref = await _archive(env, sid)
    assert _events(env, sid)[-1][1].endswith("(manual, flushed via console)")
    return sid, ref


async def test_a_console_flush_right_after_a_leave_leaves_no_marker(env):
    sid, _ref = await _console_flushed_after_a_leave(env, 5)
    assert _rows(env, sid)[0].event_marker is None
    await scheduler_service._fire(_schedule(env, sid))
    assert _events(env, sid)[-1] == ("schedule_ran", "Backup")


async def test_a_console_flush_after_a_quiet_spell_keeps_its_marker(env):
    sid, ref = await _console_flushed_after_a_leave(env, 15)
    assert _rows(env, sid)[0].event_marker is not None
    await scheduler_service._fire(_schedule(env, sid))
    assert _events(env, sid)[-1] == ("schedule_ran", _skip_text(ref))


async def test_a_protocol_flush_right_after_a_leave_keeps_its_marker(env):
    sid = _server(env)
    _insert_event(
        env, sid, "player_left", "Steve", category="players",
        created_at=_now() - timedelta(minutes=1),
    )
    env.running = True
    env.proc = _proc(msmp=_Msmp())
    await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is not None


# --- exclusions ------------------------------------------------------------------


async def test_changed_exclusions_archive(env, client):
    sid, _ref = await _idle(env)
    resp = client.patch(f"/api/servers/{sid}", json={"backup_excluded": "logs"})
    assert resp.status_code == 200
    assert _decide(env, sid).reason == "backup exclusions changed"


async def test_other_backup_settings_do_not_archive(env, client):
    sid, ref = await _idle(env)
    resp = client.patch(
        f"/api/servers/{sid}",
        json={"backup_max": 3, "backup_compress": False, "backup_stop_server": True},
    )
    assert resp.status_code == 200
    client.patch(f"/api/servers/{sid}", json={"backup_skip_unchanged": False})
    client.patch(f"/api/servers/{sid}", json={"backup_skip_unchanged": True})
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)


async def test_the_archive_stores_its_exclusions(env):
    sid, _ref = await _idle(env)
    assert _rows(env, sid)[0].excluded == "logs,crash-reports"


# --- the timeline itself -------------------------------------------------------


async def test_marker_above_the_table_archives(env):
    sid, ref = await _idle(env)
    with Session(env.engine) as s:
        top = s.exec(select(ServerEvent.id).order_by(col(ServerEvent.id).desc())).first()
    _edit(env, Backup, _ref_id(env, ref), event_marker=top + 10)
    assert _decide(env, sid).reason == "timeline older than the marker"


async def test_emptied_table_archives(env):
    sid = _server(env)
    events.record(sid, "started", "Started")
    await _archive(env, sid)
    with env.engine.begin() as conn:
        conn.execute(text("DELETE FROM serverevent"))
    assert _decide(env, sid).reason == "timeline older than the marker"


async def test_ids_handed_out_again_archive(env):
    sid, ref = await _idle(env)
    with Session(env.engine) as s:
        top = s.exec(select(ServerEvent.id).order_by(col(ServerEvent.id).desc())).first()
    # A table restored out of band: an old row sits above the marker.
    _insert_event(
        env, sid, "started", "Started", category="lifecycle",
        created_at=_now() - timedelta(hours=1),
    )
    _edit(env, Backup, _ref_id(env, ref), event_marker=top)
    assert _decide(env, sid).reason == "event ids handed out again"


async def test_a_full_page_above_the_marker_archives(env):
    sid, _ref = await _idle(env)
    with Session(env.engine) as s:
        s.add_all(
            ServerEvent(server_id=sid, kind="started", category="lifecycle")
            for _ in range(events.ROWS_PER_CATEGORY - 1)
        )
        s.commit()
    # backup_created plus 4,999 starts: a full page.
    assert _decide(env, sid).reason == "too many events since the backup began"


async def test_a_page_one_short_of_full_still_skips(env):
    sid, _ref = await _idle(env)
    with Session(env.engine) as s:
        s.add_all(
            ServerEvent(server_id=sid, kind="started", category="lifecycle")
            for _ in range(events.ROWS_PER_CATEGORY - 2)
        )
        s.commit()
    assert _decide(env, sid).skip is True


# --- errors ----------------------------------------------------------------------


async def test_a_decision_error_archives_without_schedule_failed(env, monkeypatch):
    sid, _ref = await _idle(env)

    def broken(session, category):
        raise RuntimeError("settings unreadable")

    monkeypatch.setattr(events, "retention_days", broken)
    before = _events(env, sid)
    await scheduler_service._fire(_schedule(env, sid))
    assert [k for k, _ in _events(env, sid)[len(before):]] == ["backup_created", "schedule_ran"]
    assert len(_rows(env, sid)) == 2


async def test_a_roster_raising_at_decision_time_archives(env):
    sid, _ref = await _idle(env)

    def broken():
        raise RuntimeError("roster gone")

    env.running = True
    env.proc = SimpleNamespace(msmp=_Msmp(), roster=SimpleNamespace(online=broken))
    decision = _decide(env, sid)
    assert decision == backup_skip.Decision(False, "decision failed: RuntimeError")


@pytest.mark.parametrize("table", ["backup", "serverevent", "setting"])
async def test_a_failing_read_archives(env, table):
    sid, _ref = await _idle(env)
    with Session(env.engine) as s:
        server = s.get(Server, sid)
        s.expunge(server)
    with env.engine.begin() as conn:
        conn.execute(text(f"DROP TABLE {table}"))
    with Session(env.engine) as s:
        decision = backup_skip.decide(s, server)
    assert decision.skip is False
    assert decision.reason == "decision failed: OperationalError"


async def test_a_session_without_a_bind_archives(env):
    sid, _ref = await _idle(env)
    with Session(env.engine) as s:
        server = s.get(Server, sid)

        def no_bind():
            raise RuntimeError("closed")

        broken = SimpleNamespace(get_bind=no_bind)
        assert backup_skip.decide(broken, server).skip is False


async def test_a_marker_read_error_leaves_no_marker_and_the_backup_succeeds(env, monkeypatch):
    sid = _server(env)

    def broken(session):
        raise RuntimeError("database locked")

    with monkeypatch.context() as patch:
        patch.setattr(backup_skip, "_max_event_id", broken)
        ref = await _archive(env, sid)
    assert _events(env, sid) == [("backup_created", f"{ref} (manual)")]
    [row] = _rows(env, sid)
    assert row.event_marker is None and row.started_at is not None
    assert _decide(env, sid).skip is False


async def test_the_snapshot_never_raises_and_records_nothing(env):
    sid = _server(env)

    def no_bind():
        raise RuntimeError("closed")

    with Session(env.engine) as s:
        server = s.get(Server, sid)
        snap = backup_skip.snapshot(SimpleNamespace(get_bind=no_bind), server)
    assert snap.event_marker is None and snap.started_at.tzinfo is UTC
    assert _events(env, sid) == []


async def test_the_snapshot_takes_its_time_before_the_marker(env):
    sid = _server(env)
    events.record(sid, "started", "Started")
    with Session(env.engine) as s:
        before = datetime.now(UTC)
        snap = backup_skip.snapshot(s, s.get(Server, sid))
        top = s.exec(select(ServerEvent.id).order_by(col(ServerEvent.id).desc())).first()
    assert snap.event_marker == top
    assert before <= snap.started_at <= datetime.now(UTC)


@pytest.mark.parametrize("console_switch", ["false", None])
async def test_startup_stamps_before_anything_runs(engine, timeline, monkeypatch, console_switch):
    """``lifespan`` writes the stamp before anything else runs, every switch
    on or not: a switch off through its default never passes through the
    settings PATCH, and nothing was recorded while Lectern was down."""
    from lectern import config
    from lectern import main as main_module
    from lectern.scheduler import SchedulerService
    from lectern.servers.stats_sampler import StatsSampler

    seen: list[datetime | None] = []

    class _Manager:
        def reconcile(self) -> None:
            with Session(engine) as s:
                seen.append(events.recording_off_at(s))

        def autostart(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    monkeypatch.setattr(main_module, "init_db", lambda: None)
    monkeypatch.setattr(main_module, "manager", _Manager())
    monkeypatch.setattr(main_module, "_sweep_stale_parts", lambda: None)
    monkeypatch.setattr(main_module, "scheduler_service", SchedulerService())
    monkeypatch.setattr(main_module, "stats_sampler", StatsSampler())
    monkeypatch.setattr(scheduler, "engine", engine)
    monkeypatch.setattr(events, "sweeper", events.Sweeper())
    monkeypatch.setattr(events, "_stamp_lost", False)
    if console_switch is not None:
        monkeypatch.setenv("LECTERN_TIMELINE_RECORD_CONSOLE", console_switch)
    config.get_settings.cache_clear()
    try:
        before = datetime.now(UTC)
        async with main_module.lifespan(main_module.app):
            pass
    finally:
        monkeypatch.delenv("LECTERN_TIMELINE_RECORD_CONSOLE", raising=False)
        config.get_settings.cache_clear()
    assert len(seen) == 1 and seen[0] is not None and seen[0] >= before


# --- a restart of Lectern ---------------------------------------------------------


async def test_a_startup_after_the_reference_archives_then_skips_again(env):
    sid, _old = await _idle(env)
    events.stamp_at_startup()
    assert _decide(env, sid).reason == _INCOMPLETE
    ref = await _archive(env, sid)
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)


async def test_stamps_lost_twice_then_a_restart_still_archives(env, client):
    """Both settings stamps fail, then Lectern restarts: the in-memory loss is
    forgotten, but the startup stamp still keeps the decision from trusting
    the hole left while the switch was off."""
    sid, _ref = await _idle(env)
    with env.engine.begin() as conn:
        for op in ("INSERT", "UPDATE"):
            conn.execute(text(_FAIL_STAMP.format(op=op)))
    assert client.patch("/api/settings", json={"timeline_record_console": 0}).status_code == 200
    assert client.patch("/api/settings", json={"timeline_record_console": 1}).status_code == 200
    assert events.stamp_lost() is True
    with env.engine.begin() as conn:
        for op in ("INSERT", "UPDATE"):
            conn.execute(text(f"DROP TRIGGER no_stamp_{op}"))
    with Session(env.engine) as s:
        assert s.get(Setting, events.RECORDING_OFF_KEY) is None
    events._stamp_lost = False  # what a restart forgets
    events.stamp_at_startup()
    assert _decide(env, sid).reason == _INCOMPLETE


async def test_a_failed_startup_stamp_is_remembered_as_lost(env):
    sid, _ref = await _idle(env)
    with env.engine.begin() as conn:
        for op in ("INSERT", "UPDATE"):
            conn.execute(text(_FAIL_STAMP.format(op=op)))
    events.stamp_at_startup()
    assert events.stamp_lost() is True
    assert _decide(env, sid).reason == "record-switch stamp lost"


# --- retention changed since the reference -------------------------------------


def _swept(env) -> datetime | None:
    with Session(env.engine) as s:
        return events.swept_before(s)


async def _two_day_old_reference_with_a_saved_file(env) -> tuple[str, str]:
    """A reference that began two days ago, then a file saved a day and a
    half ago (a counted event above its marker), then an uncounted event so
    the saved file is not the table's newest row."""
    sid, ref = await _idle(env)
    old = _now() - timedelta(days=2)
    _edit(env, Backup, _ref_id(env, ref), created_at=old, started_at=old)
    _insert_event(
        env, sid, "files_changed", "Saved server.properties",
        category="changes", touches_files=True, created_at=_now() - timedelta(days=1.5),
    )
    _insert_event(env, sid, "backup_created", "x.zip (manual)", category="backups")
    assert _decide(env, sid).reason == "change since the backup began: 'files_changed'"
    return sid, ref


async def test_a_retention_shortened_then_lengthened_again_archives(env):
    sid, _ref = await _two_day_old_reference_with_a_saved_file(env)
    _set(env, "timeline_changes_days", "1")
    events.sweep()
    assert "files_changed" not in [kind for kind, _ in _events(env, sid)]
    _set(env, "timeline_changes_days", "30")
    # Today's retention is longer than the reference's age and nothing counted
    # is left above its marker; only the stored cutoff shows the hole.
    assert _decide(env, sid).reason == "timeline swept past the backup's start"


async def test_a_retention_lowered_by_the_environment_for_one_run_archives(env, monkeypatch):
    from lectern import config

    sid, _ref = await _two_day_old_reference_with_a_saved_file(env)
    monkeypatch.setenv("LECTERN_TIMELINE_CHANGES_DAYS", "1")
    config.get_settings.cache_clear()
    try:
        events.sweep()
    finally:
        monkeypatch.delenv("LECTERN_TIMELINE_CHANGES_DAYS")
        config.get_settings.cache_clear()
    assert "files_changed" not in [kind for kind, _ in _events(env, sid)]
    assert _decide(env, sid).reason == "timeline swept past the backup's start"


async def test_a_sweep_at_the_usual_retention_still_skips(env):
    sid, ref = await _idle(env)
    before = _now()
    events.sweep()
    swept = _swept(env)
    assert swept is not None and swept >= before - timedelta(days=30)
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)


async def test_the_swept_cutoff_never_moves_back(env):
    _set(env, "timeline_lifecycle_days", "1")
    events.sweep()
    first = _swept(env)
    _set(env, "timeline_lifecycle_days", "30")
    events.sweep()
    assert _swept(env) == first


async def test_an_unreadable_swept_cutoff_archives_and_the_sweep_replaces_it(env):
    sid, _ref = await _idle(env)
    _set(env, events.SWEPT_BEFORE_KEY, "not a time")
    assert _decide(env, sid).reason == "timeline sweep time unreadable"
    before = _now()
    events.sweep()
    # Replaced by the safe bound: anything before the sweep may be gone.
    assert _swept(env) >= before
    assert _decide(env, sid).reason == "timeline swept past the backup's start"


async def test_a_swept_cutoff_later_than_now_archives(env):
    sid, _ref = await _idle(env)
    _set(env, events.SWEPT_BEFORE_KEY, (_now() + timedelta(days=1)).isoformat())
    assert _decide(env, sid).reason == "timeline swept past the backup's start"


async def test_the_sweep_deletes_nothing_when_its_cutoff_cannot_be_stored(env):
    sid = _server(env)
    _insert_event(env, sid, "started", "Started", category="lifecycle",
                  created_at=_now() - timedelta(days=60))
    _insert_event(env, sid, "stopped", "Stopped", category="lifecycle")
    with env.engine.begin() as conn:
        for op in ("INSERT", "UPDATE"):
            conn.execute(text(
                f"CREATE TRIGGER no_swept_{op} BEFORE {op} ON setting "
                "WHEN NEW.key = 'timeline_swept_before' "
                "BEGIN SELECT RAISE(ABORT, 'refused'); END"
            ))
    events.sweep()
    assert [kind for kind, _ in _events(env, sid)] == ["started", "stopped"]
    with env.engine.begin() as conn:
        for op in ("INSERT", "UPDATE"):
            conn.execute(text(f"DROP TRIGGER no_swept_{op}"))
    events.sweep()
    assert [kind for kind, _ in _events(env, sid)] == ["stopped"]


# --- the quiet spell before a console flush ---------------------------------------


async def _console_flushed_after(
    env, kind: str, message: str, minutes_before: float, **fields
) -> tuple[str, str]:
    sid = _server(env)
    _insert_event(
        env, sid, kind, message, created_at=_now() - timedelta(minutes=minutes_before), **fields
    )
    env.running = True
    env.proc = _proc()  # no management client: the console flush
    ref = await _archive(env, sid)
    assert _events(env, sid)[-1][1].endswith("(manual, flushed via console)")
    return sid, ref


@pytest.mark.parametrize(
    ("kind", "message", "fields"),
    [
        ("console_command", "fill 0 0 0 9 9 9 stone", {"category": "console"}),
        ("schedule_ran", "Command: setblock 0 64 0 stone", {"category": "schedules"}),
        ("files_changed", "Saved world/x.dat", {"category": "changes", "touches_files": True}),
        ("properties_changed", "Properties changed: motd", {"category": "changes"}),
    ],
)
async def test_a_console_flush_right_after_a_counted_event_leaves_no_marker(
    env, kind, message, fields
):
    sid, _ref = await _console_flushed_after(env, kind, message, 1, **fields)
    assert _rows(env, sid)[0].event_marker is None
    await scheduler_service._fire(_schedule(env, sid))
    assert _events(env, sid)[-1] == ("schedule_ran", "Backup")


async def test_a_console_flush_after_uncounted_events_keeps_its_marker(env):
    sid, _ref = await _console_flushed_after(
        env, "settings_changed", "Settings changed: backups kept", 1,
        category="changes", touches_files=False,
    )
    _insert_event(env, sid, "schedule_ran", "Backup", category="schedules")
    env.running = True
    ref = await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is not None
    env.running = False
    env.proc = None
    await scheduler_service._fire(_schedule(env, sid))
    assert _events(env, sid)[-1] == ("schedule_ran", _skip_text(ref))


async def test_a_console_flush_after_a_full_page_of_recent_events_leaves_no_marker(
    env, monkeypatch
):
    monkeypatch.setattr(events, "ROWS_PER_CATEGORY", 3)
    sid = _server(env)
    for _ in range(3):
        _insert_event(env, sid, "started", "Started", category="lifecycle")
    env.running = True
    env.proc = _proc()
    await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is None


# --- a failed restore -------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("restore of 20261221-030000-000123.zip: [Errno 13] Permission denied", True),
        ("restore of x", True),
        ("upload: not a zip", False),
        ("could not stop server: timeout", False),
        ("Restore of x", False),
    ],
)
def test_counts_a_failed_restore_only(message, expected):
    assert backup_skip.counts("backup_failed", None, message) is expected


async def test_a_restore_failing_after_its_extract_archives_next_time(env, monkeypatch):
    sid, ref = await _idle(env)
    real_rmtree = bk.shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if Path(path).name.endswith(".pre-restore"):
            raise PermissionError(13, "Permission denied")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(bk.shutil, "rmtree", rmtree)
    with Session(env.engine) as s:
        backup = s.exec(select(Backup).where(Backup.filename == ref)).one()
        with pytest.raises(PermissionError):
            await bk.restore_backup(s, s.get(Server, sid), backup)
    assert _events(env, sid)[-1][0] == "backup_failed"
    assert _events(env, sid)[-1][1].startswith(f"restore of {ref}: ")
    assert _decide(env, sid).reason == "change since the backup began: 'backup_failed'"


# --- a stop-for-backup reported after the exit -------------------------------------


def _late_report_manager(env, monkeypatch, sid: str, *, report: bool = True) -> None:
    """A manager whose stop makes the process exit (``is_running`` False) and
    reports it only on a later turn of the loop, as the real pump does: the
    exited process stays registered until then. Its start registers a new
    process."""
    import asyncio

    monkeypatch.setattr(manager, "_procs", {})
    env.running = True
    env.proc = _proc()
    manager._procs[sid] = env.proc

    def reported() -> None:
        manager._procs.pop(sid, None)
        events.record(sid, "stopped", "Stopped")

    async def stop(server_id):
        env.calls.append(("stop",))
        env.running = False
        if report:
            asyncio.get_running_loop().call_soon(reported)

    async def start(server_id):
        env.calls.append(("start",))
        env.running = True
        env.proc = _proc()
        manager._procs[sid] = env.proc
        events.record(sid, "started", "Started")

    monkeypatch.setattr(manager, "stop", stop)
    monkeypatch.setattr(manager, "start", start)


async def test_a_stop_reported_after_the_exit_keeps_the_marker(env, monkeypatch):
    """The exit is visible before the pump records ``stopped`` and drops the
    process; the backup waits for that report before it reads the process
    and the event id, so the report does not land during the zip."""
    sid = _server(env, backup_stop_server=True)
    _late_report_manager(env, monkeypatch, sid)

    ref = await _archive(env, sid)

    assert [k for k, _ in _events(env, sid)] == ["stopped", "started", "backup_created"]
    assert _rows(env, sid)[0].event_marker is not None
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)


async def test_a_stop_never_reported_does_not_hang_the_backup(env, monkeypatch):
    """A pump that never reports (stdout held open) costs at most
    ``_STOP_REPORT_TIMEOUT``: the archive is still written."""
    import asyncio

    monkeypatch.setattr(bk, "_STOP_REPORT_TIMEOUT", 0.2)
    sid = _server(env, backup_stop_server=True)
    _late_report_manager(env, monkeypatch, sid, report=False)

    ref = await asyncio.wait_for(_archive(env, sid), timeout=5)

    assert ref in _zips(sid)
    assert [k for k, _ in _events(env, sid)] == ["started", "backup_created"]


# --- players seen by the ping beyond the rows' day ----------------------------------


async def test_players_seen_more_than_a_day_ago_still_archive(env):
    """The ping rows are pruned after a day; the sampler's own record of its
    last sighting covers a reference older than that."""
    sid, ref = await _idle(env)
    old = _now() - timedelta(days=3)
    _edit(env, Backup, _ref_id(env, ref), created_at=old, started_at=old)
    with Session(env.engine) as s:
        marker = s.exec(select(Backup.event_marker).where(Backup.filename == ref)).one()
        # The rows above the marker must not look older than the rewound start.
        s.exec(
            text("UPDATE serverevent SET created_at = :t WHERE id > :m"),
            params={"t": old.replace(tzinfo=None).isoformat(sep=" "), "m": marker},
        )
        s.commit()
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)

    stats_sampler._players_seen[sid] = _now() - timedelta(days=2)  # rows long pruned
    assert _decide(env, sid).reason == "players seen online since the backup began"


async def test_players_seen_before_the_reference_do_not_archive(env):
    sid, ref = await _idle(env)
    stats_sampler._players_seen[sid] = _now() - timedelta(hours=1)
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)


async def test_the_sampler_remembers_a_sighting_even_when_its_row_fails(env, monkeypatch):
    sid = _server(env)
    sampler = StatsSampler()
    monkeypatch.setattr(ss, "engine", env.engine)
    monkeypatch.setattr(
        manager, "running_processes", lambda: [(sid, SimpleNamespace(pid=4242, running=True))]
    )
    monkeypatch.setattr(ss.stats_mod, "resource_usage", lambda pid: None)
    online = {"count": 0}

    async def ping(host, port):
        return ss.stats_mod.PingResult(online=online["count"], max=20)

    monkeypatch.setattr(ss.stats_mod, "server_list_ping", ping)

    await sampler.sample_once(compute_sizes=False)
    assert sampler.players_seen_at(sid) is None  # nobody online

    def refused(*args, **kwargs):
        raise RuntimeError("database is locked")

    online["count"] = 2
    monkeypatch.setattr(sampler, "_record", refused)
    before = _now()
    with pytest.raises(RuntimeError):
        await sampler.sample_once(compute_sizes=False)
    seen = sampler.players_seen_at(sid)
    assert seen is not None and seen >= before


# --- an event the timeline failed to write ----------------------------------------

_REFUSE_EVENT = """
CREATE TRIGGER no_event BEFORE INSERT ON serverevent
WHEN NEW.kind = '{kind}'
BEGIN SELECT RAISE(ABORT, 'event refused'); END
"""


@pytest.mark.parametrize(
    ("kind", "message", "touches_files"),
    [
        ("files_changed", "Saved config/a.yml", True),
        ("content_changed", "Installed Sodium", True),
        ("player_joined", "Steve", None),
        ("console_command", "say hi", None),
        ("stopped", "", None),
    ],
)
async def test_a_dropped_event_archives_until_stamped_then_skips_again(
    env, kind, message, touches_files
):
    sid, _ref = await _idle(env)
    with env.engine.begin() as conn:
        conn.execute(text(_REFUSE_EVENT.format(kind=kind)))

    events.record(sid, kind, message, touches_files=touches_files)

    assert kind not in [k for k, _ in _events(env, sid)]
    assert events.stamp_lost() is True
    assert _decide(env, sid).reason == "record-switch stamp lost"
    # An archive begun before the loss is stamped vouches for nothing either.
    await _archive(env, sid)
    assert _rows(env, sid)[0].event_marker is None

    with env.engine.begin() as conn:
        conn.execute(text("DROP TRIGGER no_event"))
    # The hourly sweep makes the loss durable and clears it.
    events.sweep()
    assert events.stamp_lost() is False
    assert _decide(env, sid).reason == "newest backup has no marker"
    ref = await _archive(env, sid)
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)


async def test_a_dropped_event_is_not_forgotten_by_a_restart(env):
    sid, _ref = await _idle(env)
    with env.engine.begin() as conn:
        conn.execute(text(_REFUSE_EVENT.format(kind="properties_changed")))
    events.record(sid, "properties_changed", "Properties changed: motd", touches_files=True)
    with env.engine.begin() as conn:
        conn.execute(text("DROP TRIGGER no_event"))
    events._stamp_lost = False  # what a restart forgets
    events.stamp_at_startup()
    assert _decide(env, sid).reason == _INCOMPLETE


async def test_a_dropped_file_manager_write_archives(env):
    sid, _ref = await _idle(env)
    with env.engine.begin() as conn:
        conn.execute(text(_REFUSE_EVENT.format(kind="files_changed")))
    events.record_file_change(sid, "Saved config/a.yml")
    assert events.stamp_lost() is True
    assert _decide(env, sid).reason == "record-switch stamp lost"


async def test_a_dropped_partial_failure_archives(env):
    sid, _ref = await _idle(env)
    with env.engine.begin() as conn:
        conn.execute(text(_REFUSE_EVENT.format(kind="change_failed")))
    probe = events.WriteProbe()
    with pytest.raises(OSError), events.partial_failure(sid, "Install", probe):
        probe.wrote = True
        raise OSError("disk full")
    assert events.stamp_lost() is True
    assert _decide(env, sid).skip is False


async def test_a_switch_off_drop_is_not_a_loss(env):
    """A record switch that is off is not a failed write: the stamp of the
    settings change covers it, nothing is marked lost."""
    sid, _ref = await _idle(env)
    _set(env, "timeline_record_players", "0")
    events.record(sid, "player_joined", "Steve")
    assert events.stamp_lost() is False


async def test_a_loss_during_the_stamp_write_stays_known(env):
    """A write dropped while the stamp is being written may be later than
    the stamp's time: the stamp does not clear it."""

    class LossDuringCommit(Session):
        def commit(self) -> None:
            events.mark_incomplete()
            super().commit()

    with LossDuringCommit(env.engine) as s:
        events.stamp_recording_off(s)
    assert events.stamp_lost() is True

    with Session(env.engine) as s:
        events.stamp_recording_off(s)
    assert events.stamp_lost() is False


# --- a settings PATCH naming a switch ----------------------------------------------


async def test_a_patch_naming_a_switch_stamps_even_when_nothing_is_off(env, client):
    """Two overlapping PATCHes (one off, one back on) can each see every
    switch on before and after; naming a switch is enough to stamp."""
    sid, _ref = await _idle(env)
    resp = client.patch("/api/settings", json={"timeline_record_players": 1})
    assert resp.status_code == 200
    with Session(env.engine) as s:
        assert events.switches_off(s) == []
        assert events.recording_off_at(s) is not None
    assert _decide(env, sid).reason == _INCOMPLETE


async def test_a_patch_naming_no_switch_leaves_no_stamp(env, client):
    sid, ref = await _idle(env)
    assert client.patch("/api/settings", json={"timeline_players_days": 30}).status_code == 200
    with Session(env.engine) as s:
        assert s.get(Setting, events.RECORDING_OFF_KEY) is None
    assert _decide(env, sid) == backup_skip.Decision(True, "nothing changed", ref)
