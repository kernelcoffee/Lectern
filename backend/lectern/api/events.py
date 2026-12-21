"""Event timeline: per-server history + a cross-server recent feed
(docs/explanation/timeline.md).

Read-only: rows are written through ``lectern.events``. Both endpoints order
by id, newest first: the id is the insertion order, ``created_at`` is for
display only. ``limit`` is silently clamped to 1..``MAX_PAGE``.

- ``GET /api/servers/{server_id}/events`` pages backwards with ``before_id``
  (only rows with a smaller id) and filters on the repeatable ``category``.
  A page shorter than ``limit`` means no older matching row exists.
- ``GET /api/events`` is the Dashboard feed: only ``events.DASHBOARD_KINDS``,
  only servers that still exist.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import ColumnElement, or_, union_all
from sqlmodel import Session, col, select
from sqlmodel.sql.expression import Select

from ..db import get_session
from ..events import CATEGORIES, DASHBOARD_KINDS
from ..models import (
    EventCategory,
    EventWithServerRead,
    Server,
    ServerEvent,
    ServerEventRead,
)

router = APIRouter(tags=["events"])

MAX_PAGE = 300
# SQLite integers are signed 64-bit; a larger before_id excludes nothing.
_SQLITE_MAX_INT = 2**63 - 1


def _clamp(limit: int) -> int:
    return max(1, min(limit, MAX_PAGE))


def _in_categories(wanted: set[str]) -> ColumnElement[bool]:
    column = col(ServerEvent.category)
    condition = column.in_(wanted)
    if EventCategory.lifecycle.value in wanted:
        # Rows the response shows as lifecycle: no category stored (an older
        # build, a failed backfill) or one this build does not know.
        condition = or_(condition, column.is_(None), column.not_in(CATEGORIES))
    return condition


@router.get(
    "/api/servers/{server_id}/events", response_model=list[ServerEventRead]
)
def server_events(
    server_id: str,
    limit: int = 50,
    before_id: int | None = Query(default=None, ge=1),
    category: list[EventCategory] | None = Query(default=None),
    session: Session = Depends(get_session),
) -> list[ServerEvent]:
    if session.get(Server, server_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    statement = select(ServerEvent).where(ServerEvent.server_id == server_id)
    if before_id is not None and before_id <= _SQLITE_MAX_INT:
        statement = statement.where(col(ServerEvent.id) < before_id)
    if category:
        statement = statement.where(_in_categories({c.value for c in category}))
    return list(
        session.exec(
            statement.order_by(col(ServerEvent.id).desc()).limit(_clamp(limit))
        ).all()
    )


def _dashboard_statement(limit: int) -> Select[tuple[ServerEvent, str]]:
    """The newest ``limit`` rows of the Dashboard kinds, with the server name.

    The table is mostly player, change and console rows, so the candidates
    are picked kind by kind: each subquery walks ``ix_serverevent_kind_id``
    (created in ``db._add_missing_indexes``) backwards and stops after
    ``limit`` rows, whatever the size of the table. One ``kind IN (…)``
    would either scan the table or read and sort every row of those kinds.
    """
    newest_of_kind = [
        select(col(ServerEvent.id).label("id"))
        .join(Server, col(Server.id) == col(ServerEvent.server_id))
        .where(ServerEvent.kind == kind)
        .order_by(col(ServerEvent.id).desc())
        .limit(limit)
        .subquery()
        for kind in DASHBOARD_KINDS
    ]
    candidates = union_all(*(select(sub.c.id) for sub in newest_of_kind))
    return (
        select(ServerEvent, Server.name)
        .join(Server, col(Server.id) == col(ServerEvent.server_id))
        .where(col(ServerEvent.id).in_(candidates))
        .order_by(col(ServerEvent.id).desc())
        .limit(limit)
    )


@router.get("/api/events", response_model=list[EventWithServerRead])
def recent_events(
    limit: int = 50, session: Session = Depends(get_session)
) -> list[EventWithServerRead]:
    """Recent events across all servers — the dashboard's activity feed."""
    rows = session.exec(_dashboard_statement(_clamp(limit))).all()
    return [
        EventWithServerRead(**event.model_dump(), server_name=name)
        for event, name in rows
    ]
