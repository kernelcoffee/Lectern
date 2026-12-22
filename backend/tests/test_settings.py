"""App settings (runtime tunables): GET/PATCH, validation, and that the values
actually drive the upload caps + create-form default."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session

from lectern.models import Server


def _by_key(items: list[dict]) -> dict[str, dict]:
    return {i["key"]: i for i in items}


def test_list_settings_defaults(client):
    items = _by_key(client.get("/api/settings").json())
    assert items["max_file_upload_mb"]["value"] == 2048
    assert items["max_world_upload_mb"]["value"] == 20480
    assert items["max_backup_upload_mb"]["value"] == 16384
    assert items["max_backup_upload_mb"]["category"] == "Uploads"
    assert items["default_memory_mb"]["value"] == 2048
    reserve = items["restore_disk_reserve_mb"]
    assert reserve["value"] == 1024
    assert reserve["min"] == 0 and reserve["max"] == 1048576
    assert reserve["unit"] == "MB" and reserve["category"] == "Backups"
    # metadata present for the UI.
    assert items["max_file_upload_mb"]["unit"] == "MB"
    assert items["max_file_upload_mb"]["min"] >= 1


def test_patch_persists_and_reflects(client):
    resp = client.patch("/api/settings", json={"max_file_upload_mb": 512})
    assert resp.status_code == 200
    assert _by_key(resp.json())["max_file_upload_mb"]["value"] == 512
    # A fresh GET still shows the override.
    assert _by_key(client.get("/api/settings").json())["max_file_upload_mb"]["value"] == 512


def test_restore_reserve_accepts_zero(client):
    resp = client.patch("/api/settings", json={"restore_disk_reserve_mb": 0})
    assert resp.status_code == 200
    assert _by_key(client.get("/api/settings").json())["restore_disk_reserve_mb"]["value"] == 0


def test_patch_out_of_bounds_422(client):
    resp = client.patch("/api/settings", json={"default_memory_mb": 1})  # min 256
    assert resp.status_code == 422
    assert "between" in resp.json()["detail"]
    # Nothing changed.
    assert _by_key(client.get("/api/settings").json())["default_memory_mb"]["value"] == 2048


def test_patch_unknown_key_422(client):
    resp = client.patch("/api/settings", json={"nope": 5})
    assert resp.status_code == 422
    assert "Unknown setting" in resp.json()["detail"]


def test_default_memory_flows_into_suggest(client):
    assert client.get("/api/servers/suggest").json()["memory_mb"] == 2048
    client.patch("/api/settings", json={"default_memory_mb": 4096})
    assert client.get("/api/servers/suggest").json()["memory_mb"] == 4096


def test_file_upload_cap_honours_setting(client, engine, tmp_path):
    # Lower the file-manager cap to 1 MB, then a 2 MB upload is rejected.
    sid = client.post(
        "/api/servers", json={"name": "S", "type": "vanilla", "mc_version": "1.21"}
    ).json()["id"]
    with Session(engine) as s:
        srv = s.get(Server, sid)
        srv.path = str(tmp_path)
        srv.status = "stopped"
        s.add(srv)
        s.commit()

    client.patch("/api/settings", json={"max_file_upload_mb": 1})
    big = b"x" * (2 * 1024 * 1024)  # 2 MB
    resp = client.post(
        f"/api/servers/{sid}/files/upload",
        files={"file": ("big.bin", big, "application/octet-stream")},
        data={"path": ""},
    )
    assert resp.status_code == 413
    assert not (Path(tmp_path) / "big.bin").exists()  # partial cleaned up
    assert list((Path(tmp_path) / ".lectern").glob("*.part")) == []


def test_restore_reserve_default_from_env(client, monkeypatch):
    # LECTERN_RESTORE_DISK_RESERVE_MB changes the default when nothing is stored.
    from lectern import config

    monkeypatch.setenv("LECTERN_RESTORE_DISK_RESERVE_MB", "5")
    config.get_settings.cache_clear()
    try:
        items = _by_key(client.get("/api/settings").json())
        assert items["restore_disk_reserve_mb"]["value"] == 5
        assert items["restore_disk_reserve_mb"]["category"] == "Backups"
    finally:
        monkeypatch.delenv("LECTERN_RESTORE_DISK_RESERVE_MB")
        config.get_settings.cache_clear()


# --- Timeline settings -----------------------------------------------------------

_DAYS = [f"timeline_{c}_days" for c in
         ("lifecycle", "backups", "schedules", "players", "changes", "console")]
_SWITCHES = [f"timeline_record_{c}" for c in ("players", "changes", "console", "schedules")]


def test_timeline_settings_listed_in_order_with_types(client):
    items = client.get("/api/settings").json()
    timeline = [i for i in items if i["category"] == "Timeline"]
    assert [i["key"] for i in timeline] == _DAYS + _SWITCHES
    for item in timeline[:6]:
        assert (item["type"], item["unit"], item["min"], item["max"], item["value"]) == (
            "int", "days", 1, 365, 30
        )
        assert "within the hour" in item["help"]
    for item in timeline[6:]:
        assert (item["type"], item["unit"], item["min"], item["max"], item["value"]) == (
            "bool", "", 0, 1, 1
        )
    assert "always recorded" in timeline[-1]["help"]
    # The seven other tunables are whole numbers.
    others = [i for i in items if i["category"] != "Timeline"]
    assert len(others) == 7 and {i["type"] for i in others} == {"int"}


def test_switch_and_days_round_trip(client):
    resp = client.patch(
        "/api/settings", json={"timeline_record_console": 0, "timeline_players_days": 7}
    )
    assert resp.status_code == 200
    items = _by_key(client.get("/api/settings").json())
    assert items["timeline_record_console"]["value"] == 0
    assert items["timeline_players_days"]["value"] == 7


@pytest.mark.parametrize(
    ("key", "value", "detail"),
    [
        ("timeline_record_players", 2, "must be 0 (off) or 1 (on)"),
        ("timeline_record_players", -1, "must be 0 (off) or 1 (on)"),
        ("timeline_changes_days", 0, "between 1 and 365"),
        ("timeline_changes_days", 366, "between 1 and 365"),
    ],
)
def test_timeline_values_out_of_range_422(client, key, value, detail):
    resp = client.patch("/api/settings", json={key: value})
    assert resp.status_code == 422
    assert detail in resp.json()["detail"]
    assert str(value) not in resp.json()["detail"].replace("365", "")
    assert _by_key(client.get("/api/settings").json())[key]["value"] in (1, 30)


@pytest.mark.parametrize("value", [1.5, "on", True, False, "0", "1", 0.0, 1.0])
def test_non_integer_switch_value_422(client, value):
    resp = client.patch("/api/settings", json={"timeline_record_players": value})
    assert resp.status_code == 422
    # FastAPI's validation body (a list of errors), not a set_values message.
    assert isinstance(resp.json()["detail"], list)
    assert _by_key(client.get("/api/settings").json())["timeline_record_players"]["value"] == 1


@pytest.mark.parametrize("value", [True, "20", 20.0])
def test_non_integer_days_value_422_writes_nothing(client, value):
    resp = client.patch(
        "/api/settings", json={"timeline_players_days": 7, "timeline_console_days": value}
    )
    assert resp.status_code == 422
    items = _by_key(client.get("/api/settings").json())
    assert items["timeline_players_days"]["value"] == 30
    assert items["timeline_console_days"]["value"] == 30


def test_one_invalid_value_writes_nothing(client):
    resp = client.patch(
        "/api/settings", json={"timeline_record_players": 0, "timeline_record_console": 5}
    )
    assert resp.status_code == 422
    items = _by_key(client.get("/api/settings").json())
    assert items["timeline_record_players"]["value"] == 1
    assert items["timeline_record_console"]["value"] == 1


def test_timeline_default_from_env_then_stored_value_wins(client, monkeypatch):
    from lectern import config

    monkeypatch.setenv("LECTERN_TIMELINE_PLAYERS_DAYS", "7")
    monkeypatch.setenv("LECTERN_TIMELINE_RECORD_CONSOLE", "false")
    config.get_settings.cache_clear()
    try:
        items = _by_key(client.get("/api/settings").json())
        assert items["timeline_players_days"]["value"] == 7
        assert items["timeline_record_console"]["value"] == 0
        client.patch("/api/settings", json={"timeline_players_days": 12})
        assert _by_key(client.get("/api/settings").json())["timeline_players_days"]["value"] == 12
    finally:
        monkeypatch.delenv("LECTERN_TIMELINE_PLAYERS_DAYS")
        monkeypatch.delenv("LECTERN_TIMELINE_RECORD_CONSOLE")
        config.get_settings.cache_clear()


# --- Backup skip limit and the record-switch stamp -----------------------------


def test_backup_skip_max_age_listed_in_backups(client):
    items = client.get("/api/settings").json()
    keys = [i["key"] for i in items]
    # Right after the restore reserve, so the Backups group stays together.
    assert keys[keys.index("restore_disk_reserve_mb") + 1] == "backup_skip_max_age_days"
    item = _by_key(items)["backup_skip_max_age_days"]
    assert {k: v for k, v in item.items() if k != "help"} == {
        "key": "backup_skip_max_age_days",
        "label": "Back up at least every",
        "unit": "days",
        "value": 7,
        "min": 1,
        "max": 365,
        "category": "Backups",
        "type": "int",
    }
    assert '"Skip scheduled backups when nothing changed"' in item["help"]


def test_backup_skip_max_age_round_trip(client):
    resp = client.patch("/api/settings", json={"backup_skip_max_age_days": 3})
    assert resp.status_code == 200
    assert _by_key(client.get("/api/settings").json())["backup_skip_max_age_days"]["value"] == 3


@pytest.mark.parametrize("value", [0, 366])
def test_backup_skip_max_age_out_of_range_422(client, value):
    resp = client.patch(
        "/api/settings", json={"max_file_upload_mb": 5, "backup_skip_max_age_days": value}
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Back up at least every must be between 1 and 365"
    items = _by_key(client.get("/api/settings").json())
    assert items["backup_skip_max_age_days"]["value"] == 7
    assert items["max_file_upload_mb"]["value"] == 2048


@pytest.mark.parametrize("value", [True, "7", 7.0])
def test_backup_skip_max_age_non_integer_422(client, value):
    resp = client.patch("/api/settings", json={"backup_skip_max_age_days": value})
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], list)
    assert _by_key(client.get("/api/settings").json())["backup_skip_max_age_days"]["value"] == 7


def test_backup_skip_max_age_default_from_env(client, monkeypatch):
    from lectern import config

    monkeypatch.setenv("LECTERN_BACKUP_SKIP_MAX_AGE_DAYS", "14")
    config.get_settings.cache_clear()
    try:
        items = _by_key(client.get("/api/settings").json())
        assert items["backup_skip_max_age_days"]["value"] == 14
    finally:
        monkeypatch.delenv("LECTERN_BACKUP_SKIP_MAX_AGE_DAYS")
        config.get_settings.cache_clear()


_STAMP = "timeline_recording_off_at"


@pytest.mark.parametrize("stamp_present", [False, True])
def test_stamp_row_is_never_listed(client, engine, stamp_present):
    from lectern.models import Setting

    if stamp_present:
        with Session(engine) as s:
            s.add(Setting(key=_STAMP, value="2026-12-21T00:00:00+00:00"))
            s.commit()
    assert _STAMP not in _by_key(client.get("/api/settings").json())
    # A PATCH that writes the stamp does not list it either.
    resp = client.patch("/api/settings", json={"timeline_record_players": 0})
    assert resp.status_code == 200
    assert _STAMP not in _by_key(resp.json())
    with Session(engine) as s:
        assert s.get(Setting, _STAMP) is not None


@pytest.mark.parametrize("value", [0, 1, 1767225600])
def test_stamp_row_cannot_be_patched(client, engine, value):
    from lectern.models import Setting

    with Session(engine) as s:
        s.add(Setting(key=_STAMP, value="2026-12-21T00:00:00+00:00"))
        s.commit()
    resp = client.patch("/api/settings", json={_STAMP: value})
    assert resp.status_code == 422
    assert resp.json()["detail"] == f"Unknown setting: {_STAMP}"
    with Session(engine) as s:
        assert s.get(Setting, _STAMP).value == "2026-12-21T00:00:00+00:00"


def test_turning_a_switch_off_or_on_writes_the_stamp(client, engine):
    from datetime import UTC, datetime

    from lectern.models import Setting

    def stamp():
        with Session(engine) as s:
            row = s.get(Setting, _STAMP)
            return None if row is None else datetime.fromisoformat(row.value)

    client.patch("/api/settings", json={"max_file_upload_mb": 5})
    assert stamp() is None  # every switch on: nothing to stamp
    before = datetime.now(UTC)
    client.patch("/api/settings", json={"timeline_record_schedules": 0})
    off = stamp()
    assert off is not None and off >= before
    client.patch("/api/settings", json={"timeline_record_schedules": 1})
    on = stamp()
    assert on >= off
    client.patch("/api/settings", json={"max_file_upload_mb": 6})
    assert stamp() == on  # switches on before and after: unchanged


_SWEPT = "timeline_swept_before"


def test_swept_row_is_never_listed_and_cannot_be_patched(client, engine):
    from lectern.models import Setting

    with Session(engine) as s:
        s.add(Setting(key=_SWEPT, value="2026-12-01T00:00:00+00:00"))
        s.commit()
    assert _SWEPT not in _by_key(client.get("/api/settings").json())
    resp = client.patch("/api/settings", json={_SWEPT: 0})
    assert resp.status_code == 422
    assert resp.json()["detail"] == f"Unknown setting: {_SWEPT}"
    with Session(engine) as s:
        assert s.get(Setting, _SWEPT).value == "2026-12-01T00:00:00+00:00"


_OPTION = '"Skip scheduled backups when nothing changed"'


@pytest.mark.parametrize(
    "key",
    [
        "timeline_record_players",
        "timeline_record_changes",
        "timeline_record_console",
        "timeline_record_schedules",
    ],
)
def test_switch_help_says_skipping_stops_while_off(client, key):
    help_text = _by_key(client.get("/api/settings").json())[key]["help"]
    assert help_text.endswith(
        f"While it is off, a server set to {_OPTION} backs up on every scheduled run."
    )


@pytest.mark.parametrize(
    "category", ["lifecycle", "backups", "schedules", "players", "changes", "console"]
)
def test_retention_help_says_it_limits_skipping(client, category):
    help_text = _by_key(client.get("/api/settings").json())[f"timeline_{category}_days"]["help"]
    assert help_text.endswith(
        f"A server set to {_OPTION} backs up anyway once its newest backup is older than this."
    )


def test_max_age_help_names_what_else_stops_skipping(client):
    help_text = _by_key(client.get("/api/settings").json())["backup_skip_max_age_days"]["help"]
    assert "while a Timeline record switch is off" in help_text
    assert "older than a Timeline 'Keep' setting" in help_text
    assert "the first run after Lectern restarts" in help_text
