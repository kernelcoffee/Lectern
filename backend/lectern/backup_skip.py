"""Skip a scheduled backup when nothing changed (docs/explanation/backups.md).

A server with ``backup_skip_unchanged`` on lets a recurring backup schedule
write nothing when nothing counted as a change since its newest archive
began. Every archive, whatever its trigger, stores what such a decision needs
(``snapshot``, taken by ``backups._create`` before anything else): when it
began and the table's highest event id at that moment (its *marker*). The
marker is left NULL whenever the archive cannot vouch for the world.

``decide`` then compares against the server's newest Backup row, whatever its
trigger. Back up when in doubt: every missing, unreadable, stale or unknown
signal archives, and so does any exception. That includes a timeline that may
be incomplete since the reference began: a record switch was off, an event
could not be written, or Lectern restarted (``events.RECORDING_OFF_KEY``,
``events.stamp_lost``), or the sweep deleted rows from after it
(``events.SWEPT_BEFORE_KEY``). Players the roster missed are caught by the
stats sampler's Server List Ping (its rows, and its in-memory record of the
last sighting since Lectern started). A run that archives looks exactly like
an ordinary backup; the reason goes to the application log only.

What counts as a change is ``counts``: a closed list of kinds that do not
count, everything else does (an unknown kind included). Lectern cannot see a
file edited on the host or a command typed in game, and a world keeps ticking
with nobody online; ``backup_skip_max_age_days`` (Settings page) bounds how
long that can go unbacked.

This module also holds the ``schedule_ran`` texts the scheduler records, so
the writer and the reader share one definition.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func
from sqlmodel import Session, col, select

from . import app_settings, events
from .models import Backup, Server, ServerEvent, ServerStat
from .servers.playerlists import as_utc
from .servers.stats_sampler import stats_sampler
from .servers.types import is_proxy_type

log = logging.getLogger(__name__)

# What a successful schedule run records (``schedule_ran``); scheduler.py
# returns these, and ``counts`` reads them back.
RAN_START = "Start"
RAN_STOP = "Stop"
RAN_RESTART = "Restart"
RAN_BACKUP = "Backup"
MOD_UPDATE_PREFIX = "Mod update: "
NOTHING_TO_UPDATE = "everything up to date"
SKIP_PREFIX = "Backup skipped: "
# The message of a ``settings_changed`` event (api/servers.py).
SETTINGS_PREFIX = "Settings changed: "
# A ``backup_failed`` with this text is a failed restore (backups.py): the
# server directory may already hold another world, so it counts.
RESTORE_FAILED_PREFIX = "restore of "

MAX_AGE_KEY = "backup_skip_max_age_days"

# Characters of an event message read by the decision. A ``settings_changed``
# message this long may have been cut by the read and counts.
MESSAGE_READ = 512
# Covers an event built just before an archive began and inserted after it,
# for the retention check and the check on ids handed out again.
CLOCK_SLACK = timedelta(minutes=5)
# A console flush (``save-all flush``) is not confirmed: an archive flushed
# that way vouches for the world only when nothing that counts as a change (a
# player joining or leaving, a command, a change made in Lectern) happened in
# this many seconds before it began: it may not be on disk yet.
CONSOLE_FLUSH_QUIET_S = 600

# The only filename shape ``backups._new_filename`` produces.
_FILENAME = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{6}\.zip")
_SKIP_TEXT = re.compile(
    re.escape(SKIP_PREFIX) + r"nothing changed since [0-9]{8}-[0-9]{6}-[0-9]{6}\.zip"
)

# Kinds that never count as a change: the lifecycle of the process and the
# results of backups and of failed schedules.
_NEVER_COUNTED = frozenset(
    {
        "started",
        "stopped",
        "crashed",
        "crash_restart",
        "crash_gave_up",
        "backup_created",
        "backup_failed",
        "schedule_failed",
    }
)
# ``schedule_ran`` texts that are not a change. A command, an applied mod
# update and any other text count.
_RAN_NOT_COUNTED = frozenset(
    {RAN_START, RAN_STOP, RAN_RESTART, RAN_BACKUP, MOD_UPDATE_PREFIX + NOTHING_TO_UPDATE}
)
# What the manager records when a process starts, stops, crashes or is
# restarted after a crash.
_PROCESS_KINDS = tuple(
    kind for kind, category in events.KINDS.items() if category == "lifecycle"
)


@dataclass(frozen=True)
class StartSnapshot:
    """What an archive stores when it begins (``Backup.started_at`` and
    ``Backup.event_marker``)."""

    started_at: datetime
    event_marker: int | None


@dataclass(frozen=True)
class Decision:
    """``skip`` with the ``reference`` filename, or archive for ``reason``
    (a fixed phrase, at most carrying an event kind; never a message)."""

    skip: bool
    reason: str
    reference: str | None = None


def _archive(reason: str) -> Decision:
    return Decision(skip=False, reason=reason)


def _someone_online(server_id: str) -> bool:
    """Anyone (bots included) on the roster of the server's process now.
    Raises when the process has no readable roster: the caller archives."""
    from .servers.manager import manager  # late import (cycle)

    proc = manager.get_process(server_id)
    return proc is not None and bool(proc.roster.online())


def _max_event_id(session: Session) -> int:
    return session.exec(select(func.max(ServerEvent.id))).one() or 0


def snapshot(session: Session, server: Server) -> StartSnapshot:
    """Taken as an archive begins. Never raises.

    The time first, then the table's highest event id, then the conditions
    that void the marker: a record switch off, a lost stamp, someone on the
    roster. The roster is read after the marker, so a join in between has an
    id above it. Reads use a session of their own: a failure must not leave
    the caller's session unusable."""
    started_at = datetime.now(UTC)
    try:
        with Session(session.get_bind()) as fresh:
            marker = _max_event_id(fresh)
            if events.switches_off(fresh) or events.stamp_lost():
                return StartSnapshot(started_at, None)
        if _someone_online(server.id):
            return StartSnapshot(started_at, None)
    except Exception as exc:
        log.warning(
            "backup of %s: no skip marker, its snapshot failed (%s)",
            server.id,
            type(exc).__name__,
            exc_info=True,
        )
        return StartSnapshot(started_at, None)
    return StartSnapshot(started_at, marker)


def event_id_now(session: Session, server_id: str) -> int | None:
    """The table's highest event id now (0 when empty), or None when it
    cannot be read. Never raises; read in a session of its own."""
    try:
        with Session(session.get_bind()) as fresh:
            return _max_event_id(fresh)
    except Exception as exc:
        log.warning(
            "backup of %s: event id unreadable (%s)",
            server_id,
            type(exc).__name__,
            exc_info=True,
        )
        return None


def process_changed_since(session: Session, server_id: str, marker: int | None) -> bool:
    """True when a process of the server started, stopped, crashed or was
    restarted after ``marker`` (an id from ``event_id_now``): a lifecycle event
    of the server has a higher id. A start that crashed, or a crash followed
    by its restart, ends in the state it began in, so comparing the state
    before and after cannot see it. True as well when ``marker`` is None or
    on any error. Never raises; read in a session of its own."""
    if marker is None:
        return True
    try:
        with Session(session.get_bind()) as fresh:
            found = fresh.exec(
                select(ServerEvent.id)
                .where(
                    ServerEvent.server_id == server_id,
                    col(ServerEvent.kind).in_(_PROCESS_KINDS),
                    col(ServerEvent.id) > marker,
                )
                .limit(1)
            ).first()
    except Exception as exc:
        log.warning(
            "backup of %s: process events unreadable (%s)",
            server_id,
            type(exc).__name__,
            exc_info=True,
        )
        return True
    return found is not None


def quiet_before(session: Session, server_id: str, began: datetime) -> bool:
    """True when nothing that ``counts`` as a change happened on the server
    in the ``CONSOLE_FLUSH_QUIET_S`` seconds before ``began`` (or since).
    False on a full page of events (more may follow) and on any error. Read
    in a session of its own, a bounded page of short columns."""
    since = as_utc(began) - timedelta(seconds=CONSOLE_FLUSH_QUIET_S)
    try:
        with Session(session.get_bind()) as fresh:
            rows = fresh.exec(
                select(
                    ServerEvent.kind,
                    ServerEvent.touches_files,
                    func.substr(ServerEvent.message, 1, MESSAGE_READ),
                )
                .where(
                    ServerEvent.server_id == server_id,
                    col(ServerEvent.created_at) >= since,
                )
                .order_by(col(ServerEvent.id))
                .limit(events.ROWS_PER_CATEGORY)
            ).all()
    except Exception as exc:
        log.warning(
            "backup of %s: recent events unreadable (%s)",
            server_id,
            type(exc).__name__,
            exc_info=True,
        )
        return False
    if len(rows) >= events.ROWS_PER_CATEGORY:
        return False
    return not any(counts(kind, touches, message or "") for kind, touches, message in rows)


def counts(kind: str, touches_files: bool | None, message: str) -> bool:
    """Whether one event above the marker counts as a possible change.

    Classified by kind, never by the stored category (which can be NULL or
    one this build does not know). A change whose ``touches_files`` is false
    only changed Lectern's own record of the server; exclusions are compared
    on the Backup row instead (``decide``). A failed restore counts."""
    if kind == "backup_failed" and message.startswith(RESTORE_FAILED_PREFIX):
        return True
    if kind in _NEVER_COUNTED:
        return False
    if kind == "schedule_ran":
        return message not in _RAN_NOT_COUNTED and _SKIP_TEXT.fullmatch(message) is None
    if events.KINDS.get(kind) == "changes" and kind != "change_failed" and touches_files is False:
        if kind == "settings_changed":
            # Only the text api/servers.py writes, whole, is trusted.
            return not message.startswith(SETTINGS_PREFIX) or len(message) >= MESSAGE_READ
        return False
    return True


def _max_age(session: Session) -> timedelta:
    tunable = app_settings.TUNABLES[MAX_AGE_KEY]
    days = app_settings.get_int(session, MAX_AGE_KEY)
    return timedelta(days=max(tunable.minimum, min(days, tunable.maximum)))


def _reference_file_matches(ref: Backup) -> bool:
    """The archive is a regular file (not a symbolic link) of the recorded
    size. Its content is not read: that would block the event loop."""
    from .backups import backup_path  # late import (cycle)

    path = backup_path(ref)
    return (
        not path.is_symlink() and path.is_file() and path.stat().st_size == ref.size_bytes
    )


def decide(session: Session, server: Server, *, now: datetime | None = None) -> Decision:
    """Whether a recurring scheduled backup of ``server`` may skip. Never
    raises: any exception archives (``skip=False``, the exception class as
    reason). Reads in sessions of their own, so nothing the caller's session
    read earlier is served stale."""
    try:
        return _decide(session, server, as_utc(now) if now is not None else datetime.now(UTC))
    except Exception as exc:
        log.warning(
            "backup skip decision failed (%s): archiving", type(exc).__name__, exc_info=True
        )
        return _archive(f"decision failed: {type(exc).__name__}")


def _decide(session: Session, server: Server, now: datetime) -> Decision:
    if not server.backup_skip_unchanged:
        return _archive("option off")
    if not server.path:
        return _archive("server not installed")
    if is_proxy_type(server.type):
        return _archive("proxy")
    if events.stamp_lost():
        return _archive("record-switch stamp lost")
    with Session(session.get_bind()) as fresh:
        if events.switches_off(fresh):
            return _archive("a record switch is off")
        ref = fresh.exec(
            select(Backup)
            .where(Backup.server_id == server.id)
            .order_by(col(Backup.created_at).desc())
            .limit(1)
        ).first()
        max_age = _max_age(fresh)
        retention = timedelta(
            days=min(events.retention_days(fresh, c) for c in events.CATEGORIES)
        )
        try:
            stamp = events.recording_off_at(fresh)
        except ValueError:
            return _archive("record-switch stamp unreadable")
    if ref is None:
        return _archive("no backup yet")
    marker = ref.event_marker
    if marker is None or ref.started_at is None:
        return _archive("newest backup has no marker")
    if ref.excluded is None or ref.excluded != server.backup_excluded:
        return _archive("backup exclusions changed")
    if _FILENAME.fullmatch(ref.filename) is None:
        return _archive("newest backup has an unexpected filename")
    if not _reference_file_matches(ref):
        return _archive("newest backup archive missing or changed")

    started, created = as_utc(ref.started_at), as_utc(ref.created_at)
    began = min(started, created)
    if max(started, created) > now:
        return _archive("newest backup dated in the future")
    age = now - began
    if age >= max_age:
        return _archive("newest backup older than the maximum age")
    if age >= retention - CLOCK_SLACK:
        return _archive("timeline retention shorter than the backup's age")
    if stamp is not None and (stamp > now or stamp >= began):
        return _archive("a record switch was off, or Lectern restarted, since the backup began")
    if _someone_online(server.id):
        return _archive("someone online")

    with Session(session.get_bind()) as fresh:
        if _max_event_id(fresh) < marker:
            return _archive("timeline older than the marker")
        rows = fresh.exec(
            select(
                ServerEvent.kind,
                ServerEvent.touches_files,
                func.substr(ServerEvent.message, 1, MESSAGE_READ),
                ServerEvent.created_at,
            )
            .where(ServerEvent.server_id == server.id, col(ServerEvent.id) > marker)
            .order_by(col(ServerEvent.id))
            .limit(events.ROWS_PER_CATEGORY)
        ).all()
        if len(rows) >= events.ROWS_PER_CATEGORY:
            return _archive("too many events since the backup began")
        for kind, touches_files, message, created_at in rows:
            if as_utc(created_at) < began - CLOCK_SLACK:
                return _archive("event ids handed out again")
            if counts(kind, touches_files, message or ""):
                return _archive(f"change since the backup began: {kind[:100]!r}")
        player_seen = fresh.exec(
            select(ServerStat.id)
            .where(
                ServerStat.server_id == server.id,
                col(ServerStat.created_at) >= began,
                col(ServerStat.players_online) > 0,
            )
            .limit(1)
        ).first()
        if player_seen is not None:
            return _archive("players seen online since the backup began")
    # The rows above are pruned after a day; the sampler's own record of its
    # last sighting reaches back to Lectern's start. A skip needs a reference
    # that began after the newest stamp, which every startup writes (or else
    # remembers as lost), so that record covers the whole span since ``began``.
    seen = stats_sampler.players_seen_at(server.id)
    if seen is not None and as_utc(seen) >= began:
        return _archive("players seen online since the backup began")
    # Read after the page: the sweep stores its cutoff before it deletes, so
    # a page read after a deletion always sees the cutoff that allowed it. A
    # retention shortened and lengthened again since the backup began shows
    # here, not in today's retention.
    with Session(session.get_bind()) as fresh:
        try:
            swept = events.swept_before(fresh)
        except ValueError:
            return _archive("timeline sweep time unreadable")
    if swept is not None and (swept > now or swept >= began - CLOCK_SLACK):
        return _archive("timeline swept past the backup's start")
    return Decision(skip=True, reason="nothing changed", reference=ref.filename)
