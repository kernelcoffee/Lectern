"""QA cases for skipping unchanged scheduled backups (backup_skip.py,
docs/explanation/backups.md) that the dev and challenger suites left open:
the option on every ``ServerDetailRead`` endpoint, refused requests that must
leave files and other values alone, user flows driven through the API, and
schedules of one server firing at the same moment.

Real rows in the in-memory engine and real archives on disk; only the process
manager is replaced (the shared ``env`` fixture of test_backup_skip.py).
"""

from __future__ import annotations

import asyncio

from sqlmodel import Session

from lectern import events
from lectern.models import Server, Setting
from lectern.scheduler import scheduler_service
from lectern.servers.manager import manager
from tests import test_backup_skip as base
from tests.test_servers import _installed_with_content

env = base.env_fixture


def _settings(client) -> dict[str, int]:
    return {i["key"]: i["value"] for i in client.get("/api/settings").json()}


# --- contract 1: every endpoint returning ServerDetailRead ---------------------


def test_eula_and_action_responses_carry_the_stored_option(client, engine, tmp_path, monkeypatch):
    sid = _installed_with_content(client, engine, tmp_path)
    assert client.patch(f"/api/servers/{sid}", json={"backup_skip_unchanged": True}).json()[
        "backup_skip_unchanged"
    ] is True

    resp = client.post(f"/api/servers/{sid}/eula")
    assert resp.status_code == 200, resp.text
    assert resp.json()["backup_skip_unchanged"] is True

    async def stop(server_id):
        return None

    monkeypatch.setattr(manager, "stop", stop)
    resp = client.post(f"/api/servers/{sid}/action/stop")
    assert resp.status_code == 200, resp.text
    assert resp.json()["backup_skip_unchanged"] is True

    # And false once turned off again: read from the row, not a constant.
    client.patch(f"/api/servers/{sid}", json={"backup_skip_unchanged": False})
    assert client.post(f"/api/servers/{sid}/eula").json()["backup_skip_unchanged"] is False


def test_a_proxy_stores_the_option_it_never_uses(client, engine):
    sid = client.post(
        "/api/servers", json={"name": "Proxy", "type": "velocity", "mc_version": "3.4.0"}
    ).json()["id"]
    resp = client.patch(f"/api/servers/{sid}", json={"backup_skip_unchanged": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["backup_skip_unchanged"] is True
    with Session(engine) as s:
        assert s.get(Server, sid).backup_skip_unchanged is True


def test_a_clone_carries_an_off_option_too(client, engine, tmp_path):
    src = _installed_with_content(client, engine, tmp_path)
    client.patch(f"/api/servers/{src}", json={"backup_skip_unchanged": True})
    on = client.post(f"/api/servers/{src}/clone", json={"name": "On copy"})
    assert on.status_code == 201, on.text
    client.patch(f"/api/servers/{src}", json={"backup_skip_unchanged": False})
    off = client.post(f"/api/servers/{src}/clone", json={"name": "Off copy"})
    assert off.status_code == 201, off.text
    assert client.get(f"/api/servers/{on.json()['id']}").json()["backup_skip_unchanged"] is True
    assert client.get(f"/api/servers/{off.json()['id']}").json()["backup_skip_unchanged"] is False


# --- contract 2 and 5: a refused request stores nothing ------------------------


def test_a_refused_option_leaves_the_port_and_server_properties_alone(
    client, engine, timeline, tmp_path
):
    """The port is the one field a PATCH writes to disk before its commit: a
    422 on the option must come before that write."""
    sid = _installed_with_content(client, engine, tmp_path)
    resp = client.patch(
        f"/api/servers/{sid}", json={"port": 25600, "backup_skip_unchanged": "true"}
    )
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], list)
    assert (tmp_path / "server.properties").read_text() == "server-port=25565\nmotd=hi\n"
    with Session(engine) as s:
        row = s.get(Server, sid)
        assert (row.port, row.backup_skip_unchanged) == (25565, False)


def test_a_non_integer_age_limit_stores_no_other_value_and_no_stamp(client, engine, timeline):
    before = _settings(client)
    resp = client.patch(
        "/api/settings",
        json={
            "max_file_upload_mb": 5,
            "timeline_record_players": 0,
            "backup_skip_max_age_days": "7",
        },
    )
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], list)
    assert _settings(client) == before
    with Session(engine) as s:
        assert s.get(Setting, events.RECORDING_OFF_KEY) is None


# --- user flows through the API --------------------------------------------------


async def test_turning_the_option_on_after_an_archive_skips_the_next_run(env, client):
    """The option's own settings_changed event is not a change."""
    sid = base._server(env, backup_skip_unchanged=False)
    ref = await base._archive(env, sid)
    resp = client.patch(f"/api/servers/{sid}", json={"backup_skip_unchanged": True})
    assert resp.status_code == 200, resp.text

    await scheduler_service._fire(base._schedule(env, sid))

    assert base._events(env, sid)[-1] == ("schedule_ran", base._skip_text(ref))
    assert [r.filename for r in base._rows(env, sid)] == [ref]


async def test_a_port_change_through_the_api_archives_then_skips_again(env, client):
    """A port PATCH on an installed server rewrites server.properties."""
    sid, ref = await base._idle(env)
    resp = client.patch(f"/api/servers/{sid}", json={"port": 25600})
    assert resp.status_code == 200, resp.text
    assert "server-port=25600" in (env.tmp / "skip" / "server.properties").read_text()
    schedule_id = base._schedule(env, sid)

    await scheduler_service._fire(schedule_id)
    assert base._events(env, sid)[-1] == ("schedule_ran", "Backup")
    newest = base._rows(env, sid)[0]
    assert newest.filename != ref

    await scheduler_service._fire(schedule_id)
    assert base._events(env, sid)[-1] == ("schedule_ran", base._skip_text(newest.filename))


async def test_a_change_after_a_skip_archives_the_next_run(env):
    """A skip writes nothing, so it cannot move the reference forward past a
    change recorded after it."""
    sid, ref = await base._idle(env)
    schedule_id = base._schedule(env, sid)
    await scheduler_service._fire(schedule_id)
    assert base._events(env, sid)[-1] == ("schedule_ran", base._skip_text(ref))

    events.record(sid, "console_command", "time set day")
    await scheduler_service._fire(schedule_id)

    assert base._events(env, sid)[-1] == ("schedule_ran", "Backup")
    assert len(base._rows(env, sid)) == 2


async def test_a_file_saved_in_the_file_manager_archives_the_next_run(env, client):
    sid, ref = await base._idle(env)
    resp = client.put(
        f"/api/servers/{sid}/files/content",
        params={"path": "server.properties"},
        json={"content": "motd=changed\n"},
    )
    assert resp.status_code == 204, resp.text

    await scheduler_service._fire(base._schedule(env, sid))

    assert base._events(env, sid)[-1] == ("schedule_ran", "Backup")
    rows = base._rows(env, sid)
    assert len(rows) == 2 and rows[1].filename == ref and rows[0].trigger == "scheduled"


async def test_restoring_an_older_archive_archives_the_next_run(env, client):
    """The newest archive is still the newest row after a restore of an older
    one, but the world on disk is now the older one."""
    sid = base._server(env)
    older = await base._archive(env, sid)
    (env.tmp / "skip" / "world" / "level.dat").write_bytes(b"NEWER WORLD")
    events.record_file_change(sid, "Saved world/level.dat")
    newer = await base._archive(env, sid)
    older_id = base._ref_id(env, older)

    resp = client.post(f"/api/servers/{sid}/backups/{older_id}/restore")
    assert resp.status_code == 204, resp.text
    assert (env.tmp / "skip" / "world" / "level.dat").read_bytes() == b"WORLD"
    assert base._rows(env, sid)[0].filename == newer

    await scheduler_service._fire(base._schedule(env, sid))

    assert base._events(env, sid)[-1] == ("schedule_ran", "Backup")
    assert len(base._rows(env, sid)) == 3


async def test_deleting_the_newest_archive_through_the_api_skips_against_the_previous(
    env, client
):
    """The deletion's backup_deleted event is not a change."""
    sid = base._server(env)
    older = await base._archive(env, sid)
    newer = await base._archive(env, sid)
    resp = client.delete(f"/api/servers/{sid}/backups/{base._ref_id(env, newer)}")
    assert resp.status_code == 204, resp.text
    assert base._events(env, sid)[-1] == ("backup_deleted", newer)

    await scheduler_service._fire(base._schedule(env, sid))

    assert base._events(env, sid)[-1] == ("schedule_ran", base._skip_text(older))
    assert [r.filename for r in base._rows(env, sid)] == [older]


# --- concurrent runs -------------------------------------------------------------


async def test_two_schedules_firing_together_after_a_change_never_skip_against_the_old_archive(
    env,
):
    """Two backup schedules of one server fire at the same moment with a change
    pending. Neither may skip naming the archive from before the change."""
    sid, ref = await base._idle(env)
    first, second = base._schedule(env, sid), base._schedule(env, sid)
    events.record_file_change(sid, "Saved world/level.dat")

    await asyncio.gather(scheduler_service._fire(first), scheduler_service._fire(second))

    ran = [m for k, m in base._events(env, sid) if k in ("schedule_ran", "schedule_failed")]
    assert len(ran) == 2
    assert base._skip_text(ref) not in ran
    newer = [r.filename for r in base._rows(env, sid) if r.filename != ref]
    assert newer, "at least one run must archive"
    for message in ran:
        assert message == "Backup" or message in {base._skip_text(f) for f in newer}
