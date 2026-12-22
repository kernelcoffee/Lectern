"""Challenger cases for the skip decision (backup_skip.py, backups._create).

An archive may vouch for the world only when no process started, stopped,
crashed or restarted while it was being written (lead ruling B2). The dev's
check compares ``manager.is_running`` once, after the zip, with the state the
server should be in; a transition that ends where it began (a start that
crashes, a crash followed by the automatic restart) passes that check while
a process wrote to the world during the zip. Such an archive must get no
marker, or every later run skips against a possibly torn archive until the
maximum age.
"""

from __future__ import annotations

from types import SimpleNamespace

from lectern import backups as bk
from lectern import events
from lectern.scheduler import scheduler_service
from lectern.servers.manager import manager
from tests import test_backup_skip as base

# The shared ``env`` fixture (fake manager, test engine, timeline).
env = base.env_fixture


async def test_a_start_that_crashes_during_the_zip_leaves_no_marker(env, monkeypatch):
    """A stopped server is started during the zip (the user's Start button,
    a start schedule) and crashes on boot before the zip ends. The world was
    written to by a process while it was being read."""
    sid = base._server(env)
    real = bk._write_archive

    def started_and_crashed_meanwhile(*args, **kwargs):
        env.running = True
        events.record(sid, "started", "Started")
        written = real(*args, **kwargs)
        env.running = False
        events.record(sid, "crashed", "Crashed (exit code 1)")
        return written

    monkeypatch.setattr(bk, "_write_archive", started_and_crashed_meanwhile)
    await base._archive(env, sid)
    assert base._rows(env, sid)[0].event_marker is None

    await scheduler_service._fire(base._schedule(env, sid))
    assert base._events(env, sid)[-1] == ("schedule_ran", "Backup")


async def test_a_crash_and_restart_during_the_zip_leaves_no_marker(env, monkeypatch):
    """A bracketed server (protocol flush confirmed, saving off) crashes
    during the zip and is restarted by crash recovery before it ends. The new
    process has saving on and writes the world while the zip reads it."""
    sid = base._server(env)
    env.running = True
    env.proc = base._proc(msmp=base._Msmp())
    real = bk._write_archive

    def crashed_and_restarted_meanwhile(*args, **kwargs):
        env.running = False
        events.record(sid, "crashed", "Crashed (exit code 137)")
        events.record(sid, "crash_restart", "Restarting after a crash (1/3)")
        env.proc = base._proc(msmp=base._Msmp())  # a new process
        env.running = True
        events.record(sid, "started", "Started")
        return real(*args, **kwargs)

    monkeypatch.setattr(bk, "_write_archive", crashed_and_restarted_meanwhile)
    await base._archive(env, sid)
    assert base._rows(env, sid)[0].event_marker is None

    await scheduler_service._fire(base._schedule(env, sid))
    assert base._events(env, sid)[-1] == ("schedule_ran", "Backup")


async def test_an_exited_but_unreported_process_during_the_zip_leaves_no_marker(
    env, monkeypatch
):
    """Round 2. A stopped server is started during the zip and its JVM exits
    on boot (before ``Done``, so no ``started`` event) just before the zip
    ends. The process's return code is set, but its pump has not yet reached
    ``on_state``: the process is still registered in the manager and its
    ``crashed`` event is not written yet. ``manager.get_process`` hides a
    registered process that is no longer running, so the identity guard
    compares None with None and cannot see that a process existed during the
    zip; the event guard finds nothing above the id. The marker is kept and
    the late ``crashed`` event is not a counted change, so the next run skips
    against an archive a booting server wrote into."""
    real_manager = type(manager)
    monkeypatch.setattr(manager, "is_running", real_manager.is_running.__get__(manager))
    monkeypatch.setattr(manager, "get_process", real_manager.get_process.__get__(manager))
    sid = base._server(env)
    real = bk._write_archive

    def spawned_and_exited_meanwhile(*args, **kwargs):
        written = real(*args, **kwargs)
        # Registered by manager.start, exited, not yet reported by its pump.
        manager._procs[sid] = SimpleNamespace(
            running=False, msmp=None, roster=SimpleNamespace(online=list)
        )
        return written

    monkeypatch.setattr(bk, "_write_archive", spawned_and_exited_meanwhile)
    try:
        await base._archive(env, sid)
    finally:
        # The pump reports a moment later: deregistered, crashed recorded.
        manager._procs.pop(sid, None)
    events.record(sid, "crashed", "Crashed (exit code 1)")
    assert base._rows(env, sid)[0].event_marker is None

    monkeypatch.setattr(bk, "_write_archive", real)
    await scheduler_service._fire(base._schedule(env, sid))
    assert base._events(env, sid)[-1] == ("schedule_ran", "Backup")
