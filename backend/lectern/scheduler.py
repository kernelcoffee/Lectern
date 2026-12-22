"""Cron scheduling of server actions (M10).

One process-wide ``AsyncIOScheduler``; every **enabled** ``Schedule`` row maps
to one cron job (job id = row id, so DB and scheduler stay in step). The CRUD
endpoints mutate the row first, then call ``sync``/``remove`` here. Design
follows Crafty's cron-only subset (ref docs/explanation/crafty-4.md): no
interval triggers, no chained tasks; ``one_time`` rows delete themselves after
their first firing.

Firing dispatches through the process ``manager`` (start/stop/restart/send)
or ``create_backup`` (trigger="scheduled"). Failures never raise out of the
job — they are published to the server's console hub, so the console shows
*why* a scheduled action didn't happen next to the server's own log lines,
and recorded as ``schedule_failed`` (a mod update in which any item failed
included); every successful run records one ``schedule_ran`` saying what ran.
A command schedule's whitelist, op, deop, ban, pardon and kick lines are also
Changes, as when typed in the console (``servers/typed_commands.py``).

A recurring backup schedule of a server with ``backup_skip_unchanged`` on
asks ``backup_skip.decide`` first: when nothing changed since the newest
archive began it writes nothing and records ``schedule_ran`` "Backup skipped:
nothing changed since <archive>"; otherwise it archives as usual and logs why
it did not skip (docs/explanation/backups.md). One-time schedules always
archive. The ``schedule_ran`` texts are defined in ``backup_skip``.

``next_run`` is computed from the cron trigger directly (not from live job
state) so it works the same under tests, before ``start()``, and for disabled
rows being previewed.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlmodel import Session, select

from . import backup_skip, events
from .db import engine
from .models import Schedule, ScheduleAction
from .servers import typed_commands

log = logging.getLogger(__name__)


def validate_cron(expr: str) -> None:
    """Raise ``ValueError`` unless ``expr`` is a valid 5-field crontab."""
    CronTrigger.from_crontab(expr)


def next_run_time(schedule: Schedule) -> datetime | None:
    """Next firing of a schedule's cron in local time; ``None`` when disabled
    or the expression is invalid/has no future occurrence."""
    if not schedule.enabled:
        return None
    try:
        trigger = CronTrigger.from_crontab(schedule.cron)
    except ValueError:
        return None
    return trigger.get_next_fire_time(None, datetime.now(trigger.timezone))


class ModUpdateFailed(Exception):
    """An update_mods run in which at least one item failed; the message is
    the run's summary (the items applied and the failures)."""


class SchedulerService:
    """Owns the AsyncIOScheduler and keeps its jobs mirroring Schedule rows."""

    def __init__(self) -> None:
        self._scheduler = AsyncIOScheduler()
        # Watches of the list files a command schedule touched, each ending
        # within typed_commands.APPLY_TIMEOUT.
        self._watchers = typed_commands.ListWatchers()

    # --- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Load every enabled schedule and start ticking (app lifespan)."""
        with Session(engine) as session:
            for row in session.exec(select(Schedule)).all():
                self.sync(row)
        self._scheduler.start()

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        self._watchers.cancel()

    # --- row ↔ job sync ------------------------------------------------------

    def sync(self, schedule: Schedule) -> None:
        """Make the scheduler reflect one row: enabled → (re)schedule its job,
        disabled → drop it. Invalid cron rows are skipped (the API validates
        writes; this guards rows edited out of band)."""
        self.remove(schedule.id)
        if not schedule.enabled:
            return
        try:
            trigger = CronTrigger.from_crontab(schedule.cron)
        except ValueError:
            log.warning("schedule %s has invalid cron %r — skipped", schedule.id, schedule.cron)
            return
        self._scheduler.add_job(
            self._fire, trigger, args=[schedule.id], id=schedule.id,
            replace_existing=True,
            # A missed run (backend was down / clock jump) fires once on
            # catch-up if within the hour; stacked misses collapse to one.
            misfire_grace_time=3600, coalesce=True,
        )

    def remove(self, schedule_id: str) -> None:
        if self._scheduler.get_job(schedule_id) is not None:
            self._scheduler.remove_job(schedule_id)

    # --- firing --------------------------------------------------------------

    async def _fire(self, schedule_id: str) -> None:
        """Execute one schedule. Never raises: failures land in the console
        hub and the timeline (``schedule_failed``, recorded whatever the
        Schedules switch says); a successful run records ``schedule_ran``
        saying what ran. ``one_time`` rows are removed after firing, success
        or not — the moment has passed (not a ``schedule_changed``)."""
        with Session(engine) as session:
            schedule = session.get(Schedule, schedule_id)
            if schedule is None or not schedule.enabled:
                self.remove(schedule_id)  # stale job for a deleted/disabled row
                return
            server_id = schedule.server_id
            action = schedule.action
            try:
                what = await self._dispatch(session, schedule)
            except Exception as exc:  # noqa: BLE001 — surfaced, not swallowed
                from .servers.manager import manager

                log.warning("schedule %s (%s) failed: %s", schedule_id, action, exc)
                events.record(server_id, "schedule_failed", f"{action}: {exc}")
                manager.hub.publish(
                    server_id,
                    f"[lectern] scheduled {action} failed: {exc}",
                )
            else:
                events.record(server_id, "schedule_ran", what)
            if schedule.one_time:
                self.remove(schedule_id)
                # Re-fetch: _dispatch may have expired the session's map.
                row = session.get(Schedule, schedule_id)
                if row is not None:
                    session.delete(row)
                    session.commit()

    async def _dispatch(self, session: Session, schedule: Schedule) -> str:
        """Run the schedule's action; returns what ran, for ``schedule_ran``."""
        from .servers.manager import manager

        action = schedule.action
        server_id = schedule.server_id
        if action == ScheduleAction.start.value:
            # Scheduled starts are intentional — grant a fresh set of
            # crash-restart attempts, same as a user-initiated start.
            manager.reset_crash_count(server_id)
            await manager.start(server_id)
            return backup_skip.RAN_START
        if action == ScheduleAction.stop.value:
            await manager.stop(server_id)
            return backup_skip.RAN_STOP
        if action == ScheduleAction.restart.value:
            await manager.restart(server_id)
            return backup_skip.RAN_RESTART
        if action == ScheduleAction.backup.value:
            from .backups import create_backup
            from .models import Server

            server = session.get(Server, server_id)
            if server is None:
                raise ValueError("Server not found")
            # Option off: nothing is read for a decision (today's behaviour).
            if server.backup_skip_unchanged and not schedule.one_time:
                decision = backup_skip.decide(session, server)
                if decision.skip:
                    return f"{backup_skip.SKIP_PREFIX}nothing changed since {decision.reference}"
                log.info("scheduled backup of %s not skipped: %s", server_id, decision.reason)
            await create_backup(session, server, trigger="scheduled")
            return backup_skip.RAN_BACKUP
        if action == ScheduleAction.update_mods.value:
            from .content.manager import apply_updates_all
            from .models import Server

            server = session.get(Server, server_id)
            if server is None or not server.path:
                raise ValueError("Server not found or not installed")
            run = await apply_updates_all(
                session, server_id, Path(server.path), mc_version=server.mc_version
            )
            summary = (
                "; ".join(run.summaries) if run.summaries else backup_skip.NOTHING_TO_UPDATE
            )
            # A change only when files moved: an update applied, or one that
            # failed after removing the old file.
            if run.applied or run.failed_partway:
                events.record(server_id, "mods_updated", summary, touches_files=True)
            if run.failed:
                # A failure keeps its own kind: ``schedule_failed`` is always
                # recorded and on the Dashboard, whatever the switches say.
                raise ModUpdateFailed(summary)
            manager.hub.publish(
                server_id, f"[lectern] scheduled mod update: {summary}"
            )
            return f"{backup_skip.MOD_UPDATE_PREFIX}{summary}"
        if action == ScheduleAction.command.value:
            command = schedule.command or ""
            if not command.strip():
                raise ValueError("Schedule has no command to send")
            from .models import Server
            from .servers.types import is_proxy_type

            server = session.get(Server, server_id)
            # Lines are Changes only on an installed game server, as in the console.
            server_dir = (
                Path(server.path)
                if server is not None and server.path and not is_proxy_type(server.type)
                else None
            )
            typed = typed_commands.inspect(server_id, server_dir, command)
            await manager.send(server_id, command)
            # The whole command stays in schedule_ran; its list and kick lines
            # are Changes as well (user decision 4, whichever channel). The
            # list watch runs in a tracked task so the run and its session do
            # not wait for the server's rewrite.
            typed_commands.record_kicks(server_id, typed)
            if server_dir is not None:
                self._watchers.watch(server_id, server_dir, typed, console_fallback=False)
            return f"Command: {command}"
        raise ValueError(f"Unknown schedule action: {action}")


# Singleton — mirrors the `manager` pattern; wired into the app lifespan.
scheduler_service: SchedulerService = SchedulerService()
