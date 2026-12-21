"""App settings endpoints — the runtime-editable tunables (Settings UI).

``GET`` returns each tunable with its current value + metadata (label, help,
bounds, unit, ``type``: "int" for a whole number, "bool" for a switch whose
value is 0 or 1); ``PATCH`` persists overrides into the ``Setting`` table (an
unknown key or a value outside a tunable's bounds → 422 with a ``detail``
string; a value that is not a JSON integer, booleans, strings and floats such
as ``1.0`` included → 422 with FastAPI's validation body; nothing written). A
record switch of the timeline applies to the next action, a days setting at
the next sweep (startup, then hourly).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import StrictInt
from sqlmodel import Session

from .. import app_settings
from ..db import get_session
from ..models import SettingRead

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _read_all(session: Session) -> list[SettingRead]:
    values = app_settings.all_values(session)
    return [
        SettingRead(
            key=t.key,
            label=t.label,
            help=t.help,
            unit=t.unit,
            value=values[t.key],
            min=t.minimum,
            max=t.maximum,
            category=t.category,
            type=t.type,
        )
        for t in app_settings.TUNABLES.values()
    ]


@router.get("", response_model=list[SettingRead])
def list_settings(session: Session = Depends(get_session)) -> list[SettingRead]:
    return _read_all(session)


@router.patch("", response_model=list[SettingRead])
def update_settings(
    updates: dict[str, StrictInt], session: Session = Depends(get_session)
) -> list[SettingRead]:
    # StrictInt: a JSON boolean, a string or a float such as 1.0 is a 422
    # instead of being coerced to an integer and stored.
    try:
        app_settings.set_values(session, updates)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    return _read_all(session)
