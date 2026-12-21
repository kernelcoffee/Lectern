"""Startup column auto-migration (``db._add_missing_columns``).

Reproduces the M6 field bug: a database created by an older build (the
compose-volume one had a pre-M6 ``contentitem`` without ``channel``/
``version_number``) must be upgraded in place on startup instead of 500ing
with "no such column" until someone deletes it.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlmodel import Session, SQLModel, create_engine, select

from lectern.db import _add_missing_columns, _add_missing_indexes
from lectern.models import ContentItem

# The M3-era contentitem schema — no version_number, no channel.
_OLD_CONTENTITEM = """
CREATE TABLE contentitem (
    id VARCHAR NOT NULL PRIMARY KEY,
    server_id VARCHAR NOT NULL,
    kind VARCHAR NOT NULL,
    source VARCHAR NOT NULL,
    project_id VARCHAR,
    version_id VARCHAR,
    slug VARCHAR,
    name VARCHAR NOT NULL,
    filename VARCHAR NOT NULL,
    sha512 VARCHAR,
    enabled BOOLEAN NOT NULL,
    installed_at DATETIME NOT NULL
)
"""


def test_old_table_gains_new_columns(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/old.sqlite")
    with engine.begin() as conn:
        conn.execute(text(_OLD_CONTENTITEM))
        conn.execute(
            text(
                "INSERT INTO contentitem (id, server_id, kind, source, name, filename,"
                " enabled, installed_at) VALUES ('i1', 's1', 'mod', 'modrinth',"
                " 'Old Mod', 'old.jar', 1, '2026-01-01 00:00:00')"
            )
        )

    SQLModel.metadata.create_all(engine)  # no-op for the existing table
    _add_missing_columns(engine)

    with Session(engine) as session:
        row = session.exec(select(ContentItem)).one()
        # Pre-existing row readable through the new model, defaults applied.
        assert row.name == "Old Mod"
        assert row.channel == "release"
        assert row.version_number is None
        assert row.pinned is False
        # And new-model writes work.
        row.channel = "beta"
        row.version_number = "1.2.3"
        session.add(row)
        session.commit()


def test_migration_is_idempotent(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/new.sqlite")
    SQLModel.metadata.create_all(engine)
    _add_missing_columns(engine)
    _add_missing_columns(engine)  # second run must not raise (duplicate column)


# The serverevent schema before the event timeline gained categories.
_OLD_SERVEREVENT = """
CREATE TABLE serverevent (
    id INTEGER NOT NULL,
    server_id VARCHAR NOT NULL,
    created_at DATETIME NOT NULL,
    kind VARCHAR NOT NULL,
    message VARCHAR NOT NULL,
    PRIMARY KEY (id)
)
"""

_OLD_KINDS = {
    "started": "lifecycle",
    "stopped": "lifecycle",
    "crashed": "lifecycle",
    "crash_restart": "lifecycle",
    "crash_gave_up": "lifecycle",
    "backup_created": "backups",
    "backup_restored": "backups",
    "backup_failed": "backups",
    "schedule_failed": "schedules",
    "mods_updated": "changes",
}


def _old_event_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/events.sqlite")
    with engine.begin() as conn:
        conn.execute(text(_OLD_SERVEREVENT))
        for i, kind in enumerate(_OLD_KINDS, start=1):
            conn.execute(
                text(
                    "INSERT INTO serverevent (id, server_id, created_at, kind, message)"
                    " VALUES (:id, 's1', '2026-01-01 00:00:00', :kind, :msg)"
                ),
                {"id": i, "kind": kind, "msg": f"old {kind}"},
            )
    return engine


def _event_rows(engine) -> list[tuple]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                text(
                    "SELECT id, kind, message, category, touches_files"
                    " FROM serverevent ORDER BY id"
                )
            )
        )


def test_old_serverevent_gains_category(tmp_path):
    from lectern.events import backfill_categories

    engine = _old_event_db(tmp_path)
    SQLModel.metadata.create_all(engine)
    _add_missing_columns(engine)
    backfill_categories(engine)

    rows = _event_rows(engine)
    assert [(r.kind, r.message, r.category) for r in rows] == [
        (kind, f"old {kind}", category) for kind, category in _OLD_KINDS.items()
    ]
    # The second start changes nothing.
    _add_missing_columns(engine)
    backfill_categories(engine)
    assert _event_rows(engine) == rows


def test_old_serverevent_gains_touches_files_left_null(tmp_path):
    from lectern.events import backfill_categories

    engine = _old_event_db(tmp_path)
    SQLModel.metadata.create_all(engine)
    _add_missing_columns(engine)
    backfill_categories(engine)
    assert {r.touches_files for r in _event_rows(engine)} == {None}
    # And the model reads and writes the upgraded table.
    from lectern.models import ServerEvent

    with Session(engine) as session:
        session.add(ServerEvent(server_id="s1", kind="files_changed", category="changes",
                                touches_files=True))
        session.commit()
        newest = session.exec(select(ServerEvent).order_by(ServerEvent.id.desc())).first()
        assert newest.touches_files is True and newest.id == len(_OLD_KINDS) + 1


_KIND_INDEX = "ix_serverevent_kind_id"


def _index_columns(engine, name: str) -> list[str] | None:
    """The columns of index ``name`` on serverevent, or None when it is missing."""
    with engine.connect() as conn:
        names = [row.name for row in conn.execute(text("PRAGMA index_list('serverevent')"))]
        if name not in names:
            return None
        return [row.name for row in conn.execute(text(f"PRAGMA index_info('{name}')"))]


def test_old_serverevent_gains_kind_index(tmp_path):
    engine = _old_event_db(tmp_path)
    assert _index_columns(engine, _KIND_INDEX) is None
    SQLModel.metadata.create_all(engine)  # no-op for the existing table
    _add_missing_columns(engine)
    assert _index_columns(engine, _KIND_INDEX) is None  # create_all does not add it

    _add_missing_indexes(engine)

    assert _index_columns(engine, _KIND_INDEX) == ["kind", "id"]
    # The rows are untouched, and the second start changes nothing.
    assert [r.kind for r in _event_rows(engine)] == list(_OLD_KINDS)
    _add_missing_indexes(engine)
    assert _index_columns(engine, _KIND_INDEX) == ["kind", "id"]


def test_new_database_gets_the_same_kind_index(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/new.sqlite")
    SQLModel.metadata.create_all(engine)
    _add_missing_columns(engine)
    _add_missing_indexes(engine)
    assert _index_columns(engine, _KIND_INDEX) == ["kind", "id"]


def test_startup_creates_the_kind_index(tmp_path, monkeypatch):
    """``init_db`` itself adds the index, on the engine the app runs on."""
    from lectern import db, events

    engine = _old_event_db(tmp_path)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(events, "engine", engine)

    db.init_db()

    assert _index_columns(engine, _KIND_INDEX) == ["kind", "id"]
    assert {r.category for r in _event_rows(engine)} == set(_OLD_KINDS.values())


def test_failed_backfill_is_logged_and_startup_continues(tmp_path, caplog):
    from lectern.events import backfill_categories

    engine = _old_event_db(tmp_path)  # columns not added yet: the UPDATE fails
    with caplog.at_level("ERROR", logger="lectern.events"):
        backfill_categories(engine)
    assert "category of older events failed" in caplog.text
