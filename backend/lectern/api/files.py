"""File-manager endpoints (M12): browse/edit/upload/download inside a server.

Every path is confined to the server directory by ``servers/files.py``
(``safe_path``); this layer only maps ``FileManagerError`` to HTTP and streams
uploads/downloads. Edits are allowed while the server runs (they apply at the
next start, same as Properties) — only the delete/rename/write guards on the
root and ``.lectern/`` restrict what can change.

Every write that changed something is recorded on the timeline once it
succeeded (``events.record_file_change``, which merges a burst of them into
one event), named by its path relative to the server directory. A save of
identical content changes nothing and records nothing.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse
from sqlmodel import Session

from .. import app_settings, events
from ..db import get_session
from ..models import (
    DirListingRead,
    FileContentRead,
    FileEntryRead,
    MkdirRequest,
    RenameRequest,
    Server,
    UnzipRequest,
    WriteFileRequest,
)
from ..servers import files as fm
from .upload import multipart_body, receive_upload

router = APIRouter(prefix="/api/servers/{server_id}/files", tags=["files"])


def _server_dir(server_id: str, session: Session) -> Path:
    server = session.get(Server, server_id)
    if server is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Server not found")
    if not server.path:
        raise HTTPException(status.HTTP_409_CONFLICT, "Server is not installed yet")
    return Path(server.path)


def _handle(exc: fm.FileManagerError) -> HTTPException:
    return HTTPException(exc.status_code, str(exc))


# A path in a timeline message is cut to this many characters.
_PATH_SHOWN = 200


def _shown(server_dir: Path, target: Path) -> str:
    """A confined, resolved target as the timeline shows it: relative to the
    server directory, POSIX separators, cut to ``_PATH_SHOWN``."""
    rel = target.relative_to(server_dir.resolve()).as_posix()
    return rel if len(rel) <= _PATH_SHOWN else f"{rel[:_PATH_SHOWN]}…"


@router.get("", response_model=DirListingRead)
def list_files(
    server_id: str, path: str = "", session: Session = Depends(get_session)
) -> DirListingRead:
    server_dir = _server_dir(server_id, session)
    try:
        entries = fm.list_dir(server_dir, path)
    except fm.FileManagerError as exc:
        raise _handle(exc)
    return DirListingRead(
        path=path,
        entries=[FileEntryRead(**e.__dict__) for e in entries],
    )


@router.get("/content", response_model=FileContentRead)
def read_content(
    server_id: str, path: str, session: Session = Depends(get_session)
) -> FileContentRead:
    server_dir = _server_dir(server_id, session)
    try:
        data = fm.read_file(server_dir, path)
    except fm.FileManagerError as exc:
        raise _handle(exc)
    return FileContentRead(path=path, **data)


@router.put("/content", status_code=status.HTTP_204_NO_CONTENT)
def write_content(
    server_id: str,
    path: str,
    payload: WriteFileRequest,
    session: Session = Depends(get_session),
) -> None:
    server_dir = _server_dir(server_id, session)
    try:
        target = fm.safe_path(server_dir, path)
        changed = fm.write_file(server_dir, path, payload.content)
    except fm.FileManagerError as exc:
        raise _handle(exc)
    if changed:
        events.record_file_change(server_id, f"Saved {_shown(server_dir, target)}")


@router.post("/dir", status_code=status.HTTP_201_CREATED)
def make_dir(
    server_id: str, payload: MkdirRequest, session: Session = Depends(get_session)
) -> dict:
    server_dir = _server_dir(server_id, session)
    try:
        target = fm.safe_path(server_dir, payload.path)
        fm.make_dir(server_dir, payload.path)
    except fm.FileManagerError as exc:
        raise _handle(exc)
    events.record_file_change(server_id, f"Created directory {_shown(server_dir, target)}")
    return {"path": payload.path}


@router.post("/rename", status_code=status.HTTP_204_NO_CONTENT)
def rename(
    server_id: str, payload: RenameRequest, session: Session = Depends(get_session)
) -> None:
    server_dir = _server_dir(server_id, session)
    try:
        src = fm.safe_path(server_dir, payload.path)
        dst = fm.safe_path(server_dir, payload.to)
        fm.rename(server_dir, payload.path, payload.to)
    except fm.FileManagerError as exc:
        raise _handle(exc)
    events.record_file_change(
        server_id, f"Renamed {_shown(server_dir, src)} to {_shown(server_dir, dst)}"
    )


@router.post("/unzip", status_code=status.HTTP_201_CREATED)
async def unzip(
    server_id: str, payload: UnzipRequest, session: Session = Depends(get_session)
) -> dict:
    """Extract a zip file in place (into its own directory). One that fails
    after extracting some files records ``change_failed``."""
    server_dir = _server_dir(server_id, session)
    probe = events.WriteProbe()
    try:
        archive = fm.safe_path(server_dir, payload.path)
        label = _shown(server_dir, archive)
        with events.partial_failure(
            server_id, f"Unzip of {label}", probe, shown=(fm.FileManagerError,)
        ):
            written = await asyncio.to_thread(fm.unzip, server_dir, payload.path, probe)
    except fm.FileManagerError as exc:
        raise _handle(exc)
    if written:
        plural = "file" if written == 1 else "files"
        events.record_file_change(server_id, f"Unzipped {label} ({written} {plural})")
    return {"extracted": written}


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def delete(
    server_id: str, path: str, session: Session = Depends(get_session)
) -> None:
    server_dir = _server_dir(server_id, session)
    try:
        target = fm.safe_path(server_dir, path)
        fm.delete(server_dir, path)
    except fm.FileManagerError as exc:
        raise _handle(exc)
    events.record_file_change(server_id, f"Deleted {_shown(server_dir, target)}")


@router.get("/download")
def download(
    server_id: str, path: str, session: Session = Depends(get_session)
) -> FileResponse:
    server_dir = _server_dir(server_id, session)
    try:
        target = fm.safe_path(server_dir, path)
    except fm.FileManagerError as exc:
        raise _handle(exc)
    if not target.is_file():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Not a file")
    return FileResponse(target, filename=target.name)


@router.post(
    "/upload", status_code=status.HTTP_201_CREATED, openapi_extra=multipart_body(["path"])
)
async def upload(
    server_id: str, request: Request, session: Session = Depends(get_session)
) -> dict:
    """Upload a file (multipart ``file``) into directory ``path`` (text field,
    default the server root).

    Staged under the server's ``.lectern/`` — same filesystem as every
    destination, hidden from listings and guarded against delete/rename — since
    ``path`` may arrive after the file bytes, so the destination is only known
    once the body has been read. Then renamed into place."""
    server_dir = _server_dir(server_id, session)
    try:
        staging = fm.safe_path(server_dir, fm.PROTECTED)  # confined, even if a symlink
    except fm.FileManagerError as exc:
        raise _handle(exc)
    max_bytes = app_settings.get_int(session, "max_file_upload_mb") * 1024 * 1024
    async with receive_upload(
        request,
        staging,
        max_bytes=max_bytes,
        too_large_detail="File is too large",
    ) as up:
        try:
            dest = fm.upload_dest(server_dir, up.fields.get("path", ""), up.filename or "upload")
        except fm.FileManagerError as exc:
            raise _handle(exc)
        up.path.replace(dest)
    events.record_file_change(server_id, f"Uploaded {_shown(server_dir, dest)}")
    return {"name": dest.name, "size": up.size}
