"""Runtime-editable app settings (the Settings UI).

A small registry of **tunables** — app-level knobs safe to change while running
(upload caps, the restore disk reserve, the age after which an unchanged
server is backed up anyway, the create-form default memory, the event
timeline's retention days and record switches). A tunable is a whole
number or a switch (``type="bool"``, stored as 0 or 1). Each has
an env/config default (from ``config.Settings``); a UI edit persists an override in the ``Setting``
table (key/value), so the effective value is *DB override → config default*.
The ``Setting`` table also holds two rows that are not tunables and are never
listed or editable here: ``events.RECORDING_OFF_KEY`` and
``events.SWEPT_BEFORE_KEY``.

Deployment settings (``LECTERN_DATA``, host, port) are intentionally **not**
here — changing those at runtime doesn't make sense; they stay env-only.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlmodel import Session

from .config import get_settings
from .models import Setting, SettingType


@dataclass(frozen=True)
class Tunable:
    key: str
    label: str
    help: str
    unit: str
    minimum: int
    maximum: int
    config_attr: str  # attribute on ``config.Settings`` giving the default
    category: str  # UI grouping
    type: SettingType = "int"


# The per-server option these settings limit, by its Properties tab label.
_SKIP_OPTION = '"Skip scheduled backups when nothing changed"'
_DAYS_HELP = (
    "How many days {what} stay on the timeline. Older ones are deleted "
    "automatically within the hour. A server set to " + _SKIP_OPTION + " backs "
    "up anyway once its newest backup is older than this."
)
_SWITCH_OFF_BACKUPS = (
    "While it is off, a server set to " + _SKIP_OPTION + " backs up on every "
    "scheduled run."
)
_SWITCH_HELP = (
    "When off, {what} are not recorded at all, so nothing done while it is off "
    "ever shows on the timeline. " + _SWITCH_OFF_BACKUPS
)


def _timeline_days(category: str, label: str, what: str) -> Tunable:
    key = f"timeline_{category}_days"
    return Tunable(
        key, label, _DAYS_HELP.format(what=what), "days", 1, 365, key, "Timeline"
    )


def _timeline_switch(category: str, label: str, help_text: str) -> Tunable:
    key = f"timeline_record_{category}"
    return Tunable(key, label, help_text, "", 0, 1, key, "Timeline", type="bool")


TUNABLES: dict[str, Tunable] = {
    t.key: t
    for t in (
        Tunable(
            "max_file_upload_mb",
            "File manager upload limit",
            "Largest single file you can upload through the file manager "
            "(e.g. a world/modpack zip to unzip in place).",
            "MB", 1, 102400, "max_file_upload_mb", "Uploads",
        ),
        Tunable(
            "max_world_upload_mb",
            "World import upload limit",
            "Largest world archive you can upload when creating a server.",
            "MB", 1, 102400, "max_world_upload_mb", "Uploads",
        ),
        Tunable(
            "max_backup_upload_mb",
            "Backup upload limit",
            "Largest backup archive you can upload on a server's Backups tab "
            "(a whole-server zip, e.g. one downloaded, edited offline and re-uploaded).",
            "MB", 1, 1048576, "max_backup_upload_mb", "Uploads",
        ),
        Tunable(
            "restore_disk_reserve_mb",
            "Restore disk reserve",
            "Free space a restore must leave on the disk holding the server; an "
            "archive that would unpack into this margin is refused. 0 keeps only "
            "the 'must fit' check.",
            "MB", 0, 1048576, "restore_disk_reserve_mb", "Backups",
        ),
        Tunable(
            "backup_skip_max_age_days",
            "Back up at least every",
            "A server set to " + _SKIP_OPTION + " (Properties tab) still gets a "
            "scheduled backup once its newest backup is this old. This covers what "
            "Lectern cannot see: files edited on the host, commands typed in game, a "
            "world running with nobody online. It also backs up on every run while a "
            "Timeline record switch is off, once its newest backup is older than a "
            "Timeline 'Keep' setting, and on the first run after Lectern restarts.",
            "days", 1, 365, "backup_skip_max_age_days", "Backups",
        ),
        Tunable(
            "default_memory_mb",
            "Default server memory",
            "Memory pre-filled for a new server in the create form.",
            "MB", 256, 65536, "default_memory_mb", "Server defaults",
        ),
        Tunable(
            "default_proxy_memory_mb",
            "Default proxy memory",
            "Memory pre-filled for a new proxy — proxies need far less than "
            "game servers (Velocity is comfortable in 512 MB).",
            "MB", 256, 8192, "default_proxy_memory_mb", "Server defaults",
        ),
        _timeline_days("lifecycle", "Keep lifecycle events", "starts, stops and crashes"),
        _timeline_days("backups", "Keep backup events", "backup results"),
        _timeline_days("schedules", "Keep schedule events", "schedule runs"),
        _timeline_days("players", "Keep player events", "player joins and leaves"),
        _timeline_days("changes", "Keep change events", "changes made in Lectern"),
        _timeline_days("console", "Keep console commands", "console commands"),
        _timeline_switch(
            "players",
            "Record player joins and leaves",
            _SWITCH_HELP.format(what="player joins and leaves"),
        ),
        _timeline_switch(
            "changes",
            "Record changes made in Lectern",
            _SWITCH_HELP.format(
                what="changes made in Lectern (mods, properties, settings, files, player "
                "lists, …)"
            ),
        ),
        _timeline_switch(
            "console",
            "Record console commands",
            _SWITCH_HELP.format(what="commands typed in Lectern's console"),
        ),
        _timeline_switch(
            "schedules",
            "Record schedule runs",
            "When off, successful schedule runs are not recorded. Failed runs are "
            "always recorded. " + _SWITCH_OFF_BACKUPS,
        ),
    )
}


def _default(t: Tunable) -> int:
    return int(getattr(get_settings(), t.config_attr))


def get_int(session: Session, key: str) -> int:
    """Effective value: the DB override if set (and valid), else the default."""
    tunable = TUNABLES[key]
    row = session.get(Setting, key)
    if row is not None:
        try:
            return int(row.value)
        except (TypeError, ValueError):
            pass  # corrupt override — fall back to the default
    return _default(tunable)


def all_values(session: Session) -> dict[str, int]:
    return {key: get_int(session, key) for key in TUNABLES}


def set_values(session: Session, updates: dict[str, int]) -> None:
    """Persist overrides. Raises ``ValueError`` on an unknown key or a value
    outside the tunable's bounds; nothing is written if any value is invalid."""
    validated: list[tuple[str, int]] = []
    for key, value in updates.items():
        tunable = TUNABLES.get(key)
        if tunable is None:
            raise ValueError(f"Unknown setting: {key}")
        if not isinstance(value, int) or isinstance(value, bool):
            # ValueError on purpose (not TypeError): the API layer maps
            # ValueError from here to a 400, and this is input validation.
            raise ValueError(f"{tunable.label} must be a whole number")  # noqa: TRY004
        if not (tunable.minimum <= value <= tunable.maximum):
            if tunable.type == "bool":
                raise ValueError(f"{tunable.label} must be 0 (off) or 1 (on)")
            raise ValueError(
                f"{tunable.label} must be between {tunable.minimum} and {tunable.maximum}"
            )
        validated.append((key, value))
    for key, value in validated:
        row = session.get(Setting, key)
        if row is None:
            row = Setting(key=key, value=str(value))
        else:
            row.value = str(value)
        session.add(row)
    session.commit()
