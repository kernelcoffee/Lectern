"""Persisted per-server event timeline (docs/explanation/timeline.md).

Every row carries a stored ``category`` (one of ``CATEGORIES``, looked up in
``KINDS`` when the row is written) and, for changes, ``touches_files``: true
when Lectern wrote in the server directory, false when only Lectern's own
configuration changed, null when unknown or not applicable.

Writers:

- ``record`` — one row, one short commit. Called from the manager
  (lifecycle, player joins and leaves), backups, the scheduler, the console
  socket and the request handlers that change a server. Telemetry must never
  break what it records, so every function here swallows and logs its own
  errors; a log line never carries the message (a console command may hold a
  password) nor SQL parameters.
- ``record_file_change`` — file-manager writes, merged per server into one
  ``files_changed`` row while they come in a burst.
- ``partial_failure`` — records ``change_failed`` when a change request fails
  after it already wrote in the server directory.

Rows are never updated in place (the startup backfill of the ``category``
column of rows written by an older build is the one exception). Ids are the
order of the timeline, and the table has no AUTOINCREMENT, so SQLite hands a
deleted top id out again. Two rules keep ids growing: no statement deletes the
row holding the table's highest id, and a merged burst is inserted before the
row it replaces is deleted.

Retention is not done on write: ``sweep`` (run by ``Sweeper`` at startup and
then hourly) deletes rows older than their category's days, trims each server
to ``ROWS_PER_CATEGORY`` rows per category and drops the rows of servers that
no longer exist. ``delete_for_server`` drops a deleted server's rows. No other
code deletes event rows.

A record switch that is off, or a write that failed, leaves no trace on the
timeline, so the last moment the timeline was known to be incomplete is kept
apart, in the ``RECORDING_OFF_KEY`` row of ``Setting`` (``stamp_recording_off``;
written after a settings change that names a switch or leaves one off, at
every startup, and at every sweep while a switch is off or a failed write is
not yet stamped: ``mark_incomplete``, ``stamp_lost``). Likewise the sweep keeps, in the
``SWEPT_BEFORE_KEY`` row, the latest time before which it may have deleted
rows, whatever the retention was then. The skip decision for scheduled
backups (backup_skip.py) reads both.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, Engine, delete, func, or_, update
from sqlalchemy.orm import aliased
from sqlmodel import Session, col, select

from . import app_settings
from .db import engine
from .models import EVENT_CATEGORIES, Server, ServerEvent, Setting
from .servers.playerlists import as_utc

log = logging.getLogger(__name__)

# A stored message keeps this many characters, then says how many were cut.
MESSAGE_MAX = 4000
# Safety net under the days setting: rows kept per server and category.
ROWS_PER_CATEGORY = 5000
# File-manager writes this close together (and with no other event of the
# server in between) merge into one ``files_changed`` row.
BURST_WINDOW_S = 60
SWEEP_INTERVAL_S = 3600
# Rows deleted per transaction by the sweep, so a record() waiting for the
# write lock (on the event loop) never waits long.
SWEEP_BATCH = 500
# Upper bound for the retention of any category, and the lower one: a bad
# stored value must never make the sweep delete every row.
DAYS_MIN = 1
DAYS_MAX = 365

CATEGORIES = EVENT_CATEGORIES

KINDS: dict[str, str] = {
    **dict.fromkeys(
        ("started", "stopped", "crashed", "crash_restart", "crash_gave_up"), "lifecycle"
    ),
    **dict.fromkeys(("backup_created", "backup_restored", "backup_failed"), "backups"),
    **dict.fromkeys(("schedule_ran", "schedule_failed"), "schedules"),
    **dict.fromkeys(("player_joined", "player_left"), "players"),
    "console_command": "console",
    **dict.fromkeys(
        (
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
            "change_failed",
        ),
        "changes",
    ),
}

# What the Dashboard's cross-server feed shows (GET /api/events).
DASHBOARD_KINDS: tuple[str, ...] = (
    "started",
    "stopped",
    "crashed",
    "crash_restart",
    "crash_gave_up",
    "backup_created",
    "backup_restored",
    "backup_failed",
    "schedule_failed",
    "mods_updated",
)

# Categories the user may switch off (app setting -> 0). Lifecycle and
# backups are always recorded.
_SWITCHES: dict[str, str] = {
    "players": "timeline_record_players",
    "changes": "timeline_record_changes",
    "console": "timeline_record_console",
    "schedules": "timeline_record_schedules",
}
# The app-setting keys of the record switches.
SWITCH_KEYS = frozenset(_SWITCHES.values())
# A noise switch must not hide an incident: failed runs are always recorded.
_ALWAYS_RECORDED = frozenset({"schedule_failed"})

_FALLBACK_CATEGORY = "lifecycle"


# --- helpers -----------------------------------------------------------------


def category_of(kind: str) -> str:
    """The category a kind is stored under; an unknown kind goes to
    lifecycle (logged), so nothing is silently dropped."""
    category = KINDS.get(kind)
    if category is None:
        log.warning("timeline: unknown event kind %r stored under lifecycle", kind[:100])
        return _FALLBACK_CATEGORY
    return category


def clamp_message(message: str) -> str:
    """At most ``MESSAGE_MAX`` characters, then a marker saying how many
    were left out; a shorter message is stored unchanged."""
    if len(message) <= MESSAGE_MAX:
        return message
    return f"{message[:MESSAGE_MAX]} (+{len(message) - MESSAGE_MAX} more characters)"


def _recording(session: Session, category: str, kind: str) -> bool:
    """Whether the category's record switch lets this kind through. Fails
    open: only a stored 0 switches recording off."""
    key = _SWITCHES.get(category)
    if key is None or kind in _ALWAYS_RECORDED:
        return True
    return app_settings.get_int(session, key) != 0


def switches_off(session: Session) -> list[str]:
    """The categories whose record switch is off now, by the same test as
    ``_recording`` (a stored or default 0)."""
    return [
        category
        for category, key in _SWITCHES.items()
        if app_settings.get_int(session, key) == 0
    ]


# --- the record-switch stamp -------------------------------------------------
#
# Nothing on the timeline says that a switch was off or that a write failed:
# the events are simply missing. The ``RECORDING_OFF_KEY`` row of ``Setting``
# (not a tunable, so never listed or editable through the settings API) holds
# the last moment the timeline was known to be incomplete, as ISO-8601 UTC. A
# reader of "what changed since X" (backup_skip.py,
# docs/explanation/backups.md) cannot trust the timeline from before that
# moment. Written after a settings change that names a switch or leaves one
# off, at every sweep while a switch is off or a loss is not yet stamped, and
# at every startup: nothing recorded what happened while Lectern was not
# running, and a loss the previous run knew only in memory (``stamp_lost``)
# would otherwise be forgotten.

RECORDING_OFF_KEY = "timeline_recording_off_at"
# Not a tunable either: the latest time before which the sweep may have
# deleted rows of any category (``sweep``). Never moves back, so a retention
# shortened and then lengthened again still shows.
SWEPT_BEFORE_KEY = "timeline_swept_before"
# Set when the timeline is known incomplete and no stamp says so yet: writing
# the stamp failed, or an event could not be recorded (``mark_incomplete``).
# Cleared by the next successful stamp unless another loss came in while it
# was written (``_losses`` counts them). A reader then trusts no stretch of
# the timeline. Writers run on the event loop, in the thread pool and in the
# sweep's thread, hence the lock.
_stamp_lost = False
_losses = 0
_loss_lock = threading.Lock()


def stamp_lost() -> bool:
    """Whether the timeline is known incomplete and no stamp records it yet:
    the last attempt to write the stamp failed, or an event was dropped since."""
    return _stamp_lost


def mark_incomplete() -> None:
    """Remember that the timeline missed something (a write failed). Only in
    memory, so it never waits on the database: the next stamp (the hourly
    sweep, a settings change, the next startup) makes it durable."""
    global _stamp_lost, _losses
    with _loss_lock:
        _stamp_lost = True
        _losses += 1


def stamp_recording_off(session: Session) -> None:
    """Write now (UTC) to the stamp row and commit. Never raises: a failure
    is rolled back, logged by exception class and remembered (``stamp_lost``)."""
    global _stamp_lost
    with _loss_lock:
        # Taken before the time: a loss reported after this point may be
        # later than the stamp, and then must stay known.
        seen = _losses
    try:
        value = datetime.now(UTC).isoformat()
        row = session.get(Setting, RECORDING_OFF_KEY)
        if row is None:
            row = Setting(key=RECORDING_OFF_KEY, value=value)
        else:
            row.value = value
        session.add(row)
        session.commit()
    except Exception as exc:
        mark_incomplete()
        log.warning(
            "timeline: could not write the record-switch stamp (%s)",
            type(exc).__name__,
            exc_info=True,
        )
        try:
            session.rollback()
        except Exception as rollback_exc:
            log.warning(
                "timeline: rolling back the record-switch stamp failed (%s)",
                type(rollback_exc).__name__,
                exc_info=True,
            )
        return
    with _loss_lock:
        if _losses == seen:
            _stamp_lost = False


def _stored_time(session: Session, key: str) -> datetime | None:
    """A ``Setting`` row holding an ISO-8601 time, as an aware UTC datetime
    (a naive stored value is UTC), or None when the row does not exist.
    Raises ``ValueError`` on a value that is not an ISO-8601 time."""
    row = session.get(Setting, key)
    if row is None:
        return None
    return as_utc(datetime.fromisoformat(row.value))


def recording_off_at(session: Session) -> datetime | None:
    """The stamp, or None when the timeline was never known incomplete.
    Raises ``ValueError`` on a value that is not an ISO-8601 time: the caller
    must then trust nothing."""
    return _stored_time(session, RECORDING_OFF_KEY)


def stamp_if_recording_off() -> None:
    """Stamp when a switch is off now, or when a loss is known only in memory
    (a failed stamp or a dropped event). Called by every sweep. Never raises."""
    try:
        with Session(engine) as session:
            if switches_off(session) or stamp_lost():
                stamp_recording_off(session)
    except Exception as exc:
        log.warning(
            "timeline: could not read the record switches (%s)",
            type(exc).__name__,
            exc_info=True,
        )


def stamp_at_startup() -> None:
    """Stamp unconditionally, once at startup: a switch off through its
    environment default never passes through the settings PATCH, nothing was
    recorded while Lectern was not running, and a stamp the previous run
    failed to write is no longer known as lost. Never raises; a failure is
    remembered (``stamp_lost``) for this run."""
    try:
        with Session(engine) as session:
            stamp_recording_off(session)
    except Exception as exc:
        mark_incomplete()
        log.warning(
            "timeline: could not open a session for the startup stamp (%s)",
            type(exc).__name__,
            exc_info=True,
        )


def swept_before(session: Session) -> datetime | None:
    """The latest time before which the sweep may have deleted rows, or None
    when it never ran. Raises ``ValueError`` on a value that is not an
    ISO-8601 time: the caller must then trust nothing."""
    return _stored_time(session, SWEPT_BEFORE_KEY)


def _record_swept_before(session: Session, cutoff: datetime) -> None:
    """Move the ``SWEPT_BEFORE_KEY`` row forward to ``cutoff`` and commit;
    never back. An unreadable stored value is replaced by now, the safe
    bound. Raises on a failed write: the sweep then deletes nothing."""
    try:
        stored = swept_before(session)
    except ValueError:
        stored, cutoff = None, max(cutoff, datetime.now(UTC))
    if stored is not None and stored >= cutoff:
        return
    row = session.get(Setting, SWEPT_BEFORE_KEY)
    if row is None:
        row = Setting(key=SWEPT_BEFORE_KEY, value=cutoff.isoformat())
    else:
        row.value = cutoff.isoformat()
    session.add(row)
    session.commit()


def _not_newest() -> ColumnElement[bool]:
    """``id <> (SELECT MAX(id) FROM serverevent)``: the condition every
    delete of event rows carries (see the module docstring). The inner table
    is an alias so the subquery is never correlated to the outer statement."""
    newest = aliased(ServerEvent)
    return col(ServerEvent.id) != select(func.max(newest.id)).scalar_subquery()


def _delete_batched(target_engine: Engine, condition: ColumnElement[bool]) -> int:
    """Delete the rows matching ``condition`` (never the table's newest),
    ``SWEEP_BATCH`` at a time, each batch in its own short transaction."""
    deleted = 0
    while True:
        with Session(target_engine) as session:
            ids = list(
                session.exec(
                    select(ServerEvent.id).where(condition, _not_newest()).limit(SWEEP_BATCH)
                ).all()
            )
            if not ids:
                return deleted
            session.exec(delete(ServerEvent).where(col(ServerEvent.id).in_(ids), _not_newest()))
            session.commit()
        deleted += len(ids)
        if len(ids) < SWEEP_BATCH:
            return deleted


def _category_condition(category: str) -> ColumnElement[bool]:
    """Rows of one stored category. Lifecycle also takes the rows without a
    known category (NULL, or a category this build does not know)."""
    column = col(ServerEvent.category)
    if category == _FALLBACK_CATEGORY:
        return or_(column == category, column.is_(None), column.not_in(CATEGORIES))
    return column == category


# --- recording ---------------------------------------------------------------


def record(
    server_id: str, kind: str, message: str = "", *, touches_files: bool | None = None
) -> None:
    """Store one event. Never raises: a failure costs the event and one log
    line, never the action being recorded."""
    try:
        category = category_of(kind)
        with Session(engine) as session:
            if not _recording(session, category, kind):
                return
            session.add(
                ServerEvent(
                    server_id=server_id,
                    kind=kind,
                    message=clamp_message(message),
                    category=category,
                    touches_files=touches_files,
                )
            )
            session.commit()
    except Exception:
        # The timeline now misses an event: a reader of "what changed since"
        # must not trust it (backup_skip.py).
        mark_incomplete()
        # Never the message (a console command may hold a password); the
        # engine hides SQL parameters (db.py).
        log.exception("timeline: could not record %r for server %s", kind[:100], server_id)
        return
    _count_insert(server_id, category)


@dataclass
class _Burst:
    row_id: int
    count: int
    phrases: list[str]
    last: float


_BURST_PHRASES = 3
_bursts: dict[str, _Burst] = {}
# File handlers run in the thread pool and on the event loop. Held only around
# one short session, never across an await or a file operation.
_bursts_lock = threading.Lock()
# Monotonic clock of the burst window; tests replace it.
_clock = time.monotonic


def _burst_message(count: int, phrases: list[str]) -> str:
    if count == 1:
        return phrases[0]
    text = f"{count} file changes: " + "; ".join(phrases)
    if count > len(phrases):
        text += f" and {count - len(phrases)} more"
    return text


def record_file_change(server_id: str, what: str) -> None:
    """Record one file-manager write (``what`` names it: "Saved config/a.yml").

    While the server's previous ``files_changed`` row is still its newest
    event and its last write is less than ``BURST_WINDOW_S`` old, the write
    joins it: a new row stating the count is inserted, then the old row is
    deleted (never updated, so the merged row's id is greater than every id
    handed out before). Never raises."""
    with _bursts_lock:
        try:
            with Session(engine) as session:
                if not _recording(session, "changes", "files_changed"):
                    _bursts.pop(server_id, None)
                    return
                now = _clock()
                burst = _bursts.get(server_id)
                if burst is not None and (
                    now - burst.last >= BURST_WINDOW_S
                    or burst.row_id != _newest_id(session, server_id)
                ):
                    burst = None
                if burst is None:
                    count, phrases = 1, [what]
                else:
                    count = burst.count + 1
                    phrases = (
                        burst.phrases
                        if len(burst.phrases) >= _BURST_PHRASES
                        else [*burst.phrases, what]
                    )
                row_id = _insert_files_row(session, server_id, _burst_message(count, phrases))
                if burst is not None and _previous_id(session, server_id, row_id) != burst.row_id:
                    # Another event of this server was committed between the
                    # check above and this insert (``record`` does not take
                    # the burst lock). The insert holds the write lock, so
                    # this second look is final: the burst is closed.
                    session.rollback()
                    burst = None
                    count, phrases = 1, [what]
                    row_id = _insert_files_row(session, server_id, what)
                if burst is not None:
                    session.exec(
                        delete(ServerEvent).where(
                            col(ServerEvent.id) == burst.row_id, _not_newest()
                        )
                    )
                session.commit()
            _bursts[server_id] = _Burst(row_id, count, phrases, now)
        except Exception:
            _bursts.pop(server_id, None)
            mark_incomplete()
            log.exception("timeline: could not record a file change for server %s", server_id)
            return
    _count_insert(server_id, "changes")


def _insert_files_row(session: Session, server_id: str, message: str) -> int:
    """Add one ``files_changed`` row and flush it, so it has its id (and the
    transaction its write lock) before anything else is decided."""
    row = ServerEvent(
        server_id=server_id,
        kind="files_changed",
        message=clamp_message(message),
        category="changes",
        touches_files=True,
    )
    session.add(row)
    session.flush()
    assert row.id is not None  # the flushed INSERT assigned it
    return row.id


def _previous_id(session: Session, server_id: str, row_id: int) -> int | None:
    """The server's newest event older than ``row_id``."""
    return session.exec(
        select(func.max(ServerEvent.id)).where(
            ServerEvent.server_id == server_id, col(ServerEvent.id) < row_id
        )
    ).one()


def _newest_id(session: Session, server_id: str) -> int | None:
    return session.exec(
        select(func.max(ServerEvent.id)).where(ServerEvent.server_id == server_id)
    ).one()


# --- changes that failed after writing ---------------------------------------


@dataclass
class WriteProbe:
    """Handed to a change that can fail partway: it sets ``wrote`` just
    before its first write in the server directory (and counts files where
    that means something, e.g. an unzip)."""

    wrote: bool = False
    count: int = 0


@contextmanager
def partial_failure(
    server_id: str,
    what: str,
    probe: WriteProbe,
    shown: tuple[type[BaseException], ...] = (),
) -> Iterator[None]:
    """Record ``change_failed`` when the block raises after ``probe.wrote``
    was set, then re-raise the same exception. ``shown`` lists the exception
    types whose text the request's error response already shows; any other
    is named by its class only (an OSError or HTTP error text carries host
    paths and URLs)."""
    try:
        yield
    except BaseException as exc:
        if probe.wrote:
            reason = str(exc) if isinstance(exc, shown) else type(exc).__name__
            files = ""
            if probe.count:
                files = f" after writing {probe.count} file{'s' if probe.count != 1 else ''}"
            record(
                server_id,
                "change_failed",
                f"{what} failed partway{files}: {reason}",
                touches_files=True,
            )
        raise


# --- retention ---------------------------------------------------------------


def retention_days(session: Session, category: str) -> int:
    """The days kept for a category, clamped to 1..365 whatever is stored or
    set in the environment."""
    value = app_settings.get_int(session, f"timeline_{category}_days")
    return max(DAYS_MIN, min(value, DAYS_MAX))


def sweep() -> None:
    """One retention pass (synchronous; run in a thread). Each step runs in
    its own short transactions and a failing step is logged without stopping
    the others. Never raises. Starts by renewing the record-switch stamp
    while a switch is off, so the stamp keeps moving even if writing it
    failed when the switch was turned off. Expired rows are deleted only once
    the latest cutoff is stored (``SWEPT_BEFORE_KEY``); when that write fails
    they wait for the next pass."""
    stamp_if_recording_off()
    _reset_insert_counts()
    try:
        _delete_batched(
            engine, col(ServerEvent.server_id).not_in(select(Server.id))
        )
    except Exception:
        log.exception("timeline sweep: deleting the events of deleted servers failed")
    cutoffs: dict[str, datetime] = {}
    try:
        with Session(engine) as session:
            now = datetime.now(UTC)
            cutoffs = {
                category: now - timedelta(days=retention_days(session, category))
                for category in CATEGORIES
            }
            _record_swept_before(session, max(cutoffs.values()))
    except Exception:
        log.exception("timeline sweep: storing the retention cutoff failed, nothing expired")
        cutoffs = {}
    for category, cutoff in cutoffs.items():
        try:
            _delete_batched(
                engine,
                _category_condition(category) & (col(ServerEvent.created_at) < cutoff),
            )
        except Exception:
            log.exception("timeline sweep: deleting expired %s events failed", category)
    try:
        _enforce_row_cap()
    except Exception:
        log.exception("timeline sweep: enforcing the row limit failed")


def _enforce_row_cap() -> None:
    with Session(engine) as session:
        crowded = list(
            session.exec(
                select(ServerEvent.server_id, ServerEvent.category)
                .group_by(col(ServerEvent.server_id), col(ServerEvent.category))
                .having(func.count() > ROWS_PER_CATEGORY)
            ).all()
        )
    for server_id, category in crowded:
        pair = (col(ServerEvent.server_id) == server_id) & (
            col(ServerEvent.category).is_(None)
            if category is None
            else col(ServerEvent.category) == category
        )
        with Session(engine) as session:
            threshold = session.exec(
                select(ServerEvent.id)
                .where(pair)
                .order_by(col(ServerEvent.id).desc())
                .offset(ROWS_PER_CATEGORY - 1)
                .limit(1)
            ).first()
        if threshold is not None:
            _delete_batched(engine, pair & (col(ServerEvent.id) < threshold))


def delete_for_server(server_id: str) -> None:
    """Delete a deleted server's events (except the table's newest row,
    which a later sweep removes as an orphan). Never raises."""
    with _bursts_lock:
        _bursts.pop(server_id, None)
    try:
        _delete_batched(engine, col(ServerEvent.server_id) == server_id)
    except Exception:
        log.exception("timeline: deleting the events of server %s failed", server_id)


def backfill_categories(target_engine: Engine | None = None) -> None:
    """Fill ``category`` on rows written before the column existed, from
    their kind (an unknown kind goes to lifecycle). Idempotent, leaves
    ``touches_files`` NULL, and the only UPDATE of event rows. Never raises:
    reads and the sweep tolerate a NULL category."""
    bind = target_engine if target_engine is not None else engine
    category = col(ServerEvent.category)
    try:
        with Session(bind) as session:
            pending = session.exec(
                select(ServerEvent.id).where(category.is_(None)).limit(1)
            ).first()
            if pending is None:
                return
            for kind, value in KINDS.items():
                session.exec(
                    update(ServerEvent)
                    .where(category.is_(None), col(ServerEvent.kind) == kind)
                    .values(category=value)
                )
            session.exec(
                update(ServerEvent).where(category.is_(None)).values(category=_FALLBACK_CATEGORY)
            )
            session.commit()
    except Exception:
        log.exception("timeline: filling the category of older events failed")


# --- early sweep when a category fills up between sweeps ---------------------

# Rows inserted per (server, category) since the last sweep. When one passes
# the row limit the sweeper runs at once instead of within the hour, so a
# flood (a console client in a loop, a bot farm) stays near twice the limit.
_inserts: dict[tuple[str, str], int] = {}
_inserts_lock = threading.Lock()


def _count_insert(server_id: str, category: str) -> None:
    with _inserts_lock:
        count = _inserts.get((server_id, category), 0) + 1
        _inserts[(server_id, category)] = count
    if count == ROWS_PER_CATEGORY:
        sweeper.wake()


def _reset_insert_counts() -> None:
    with _inserts_lock:
        _inserts.clear()


class Sweeper:
    """Runs ``sweep`` in a thread at startup and then every
    ``SWEEP_INTERVAL_S`` (or sooner when woken); shaped like the stats
    sampler (servers/stats_sampler.py)."""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._wake: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def start(self) -> None:
        if self._task is None:
            self._loop = asyncio.get_running_loop()
            self._wake = asyncio.Event()
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            self._wake = None
            self._loop = None

    def wake(self) -> None:
        """Ask for a sweep now; safe from any thread, a no-op when stopped."""
        loop, event = self._loop, self._wake
        if loop is None or event is None:
            return
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            log.debug("timeline sweeper: loop closed, wake ignored")

    async def _run(self) -> None:
        assert self._wake is not None
        while True:
            # Cleared before the pass: a wake that arrives during it asks for
            # the next one.
            self._wake.clear()
            try:
                await asyncio.to_thread(sweep)
            except Exception:
                log.exception("timeline sweep failed")
            try:
                await asyncio.wait_for(self._wake.wait(), SWEEP_INTERVAL_S)
            except TimeoutError:
                pass


# Singleton, started in the app lifespan next to the stats sampler.
sweeper = Sweeper()
