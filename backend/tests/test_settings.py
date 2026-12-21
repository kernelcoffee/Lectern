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
    # The six older tunables are whole numbers.
    others = [i for i in items if i["category"] != "Timeline"]
    assert len(others) == 6 and {i["type"] for i in others} == {"int"}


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
