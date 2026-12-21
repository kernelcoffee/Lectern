"""Install/remove/toggle/update content on a server (M6, mods first).

Source of truth is the per-server manifest ``.lectern/manifest.json``
(docs/explanation/architecture.md): every operation edits the manifest's item list, then

1. **reconciles files** against it — replaced/removed filenames are deleted,
   missing files are downloaded (sha512-verified), and
2. **mirrors the items into SQLite** (``ContentItem`` rows, upserted by the
   ``id`` stored *in* the manifest so row ids stay stable across operations).

That makes install/remove/update convergent (re-running never duplicates or
orphans files) and lets a server directory be inspected/re-hydrated without
the database — the pattern borrowed from mc-image-helper (manifest as
reconciliation input, not a log).

Dependency handling follows the same reference: **required** dependencies
install by default, **optional** ones opt-in (the policy applies recursively),
with a processed-projects set guarding cycles/duplicates and one bulk
``/projects`` call resolving all dependency names.

Disabled items live on disk as ``{filename}.disabled`` so the loader ignores
them; the manifest keeps the plain filename plus ``enabled``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlmodel import Session, select

from ..events import WriteProbe
from ..models import ContentItem
from ..providers import modrinth
from ..providers.base import ChecksumMismatch, download_file
from ..servers import properties as props

log = logging.getLogger(__name__)

MANIFEST_PATH = ".lectern/manifest.json"

# Where each content kind lives inside a server directory. Datapacks are
# special-cased in ``kind_dir`` — they are per-world.
KIND_DIRS = {"mod": "mods", "plugin": "plugins", "resourcepack": "resourcepacks"}


def kind_dir(server_dir: Path, kind: str) -> Path:
    """Target directory for a content kind. Datapacks live inside the world
    (``{level-name}/datapacks``, default world name "world")."""
    if kind == "datapack":
        world = props.read_properties(server_dir).get("level-name") or "world"
        return server_dir / world / "datapacks"
    return server_dir / KIND_DIRS.get(kind, kind)

# ``ContentSource`` registry (docs/explanation/architecture.md). Modules exposing:
# search / list_versions / get_project / get_projects / check_update.
SOURCES: dict[str, Any] = {modrinth.key: modrinth}

# One lock per server so concurrent installs can't race the manifest.
_locks: dict[str, asyncio.Lock] = {}


class ContentError(Exception):
    """Invalid content operation (unknown project/version/item…)."""


def get_source(key: str) -> Any:
    try:
        return SOURCES[key]
    except KeyError:
        raise ContentError(f"Unknown content source: {key}") from None


def _lock(server_id: str) -> asyncio.Lock:
    return _locks.setdefault(server_id, asyncio.Lock())


# --- manifest --------------------------------------------------------------


def read_manifest(server_dir: Path) -> list[dict]:
    path = server_dir / MANIFEST_PATH
    if not path.exists():
        return []
    return json.loads(path.read_text()).get("items", [])


def write_manifest(server_dir: Path, items: list[dict]) -> None:
    path = server_dir / MANIFEST_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"items": items}, indent=2))


def confine(server_dir: Path, path: Path) -> Path:
    """Return ``path`` if it resolves (symlinks followed) strictly inside
    ``server_dir``, else raise ``ContentError``. The manifest is untrusted
    input: a restored (possibly uploaded) backup can carry any manifest, so
    every path built from its ``kind``/``filename``/``mrpack_path`` goes
    through here before it is read, written, renamed or deleted."""
    root = server_dir.resolve()
    if root not in path.resolve().parents:
        raise ContentError(f"Content path is outside the server directory: {path}")
    return path


def _item_base(server_dir: Path, item: dict) -> Path:
    name = item.get("filename") or ""
    if name in {".", ".."} or not name or "/" in name or "\\" in name:
        raise ContentError(f"Unsafe filename in manifest: {name!r}")
    return confine(server_dir, kind_dir(server_dir, item["kind"]) / name)


def item_file(server_dir: Path, item: dict) -> Path:
    """On-disk path of an item's file, honouring the ``.disabled`` suffix.
    Raises ``ContentError`` when the manifest entry points outside the server."""
    base = _item_base(server_dir, item)
    if item.get("enabled", True):
        return base
    return confine(server_dir, base.with_name(base.name + ".disabled"))


def _delete_item_file(server_dir: Path, item: dict) -> None:
    """Remove an item's file whichever enabled-variant is on disk. An entry
    that points outside the server dir deletes nothing (so it can still be
    dropped from the manifest)."""
    try:
        base = _item_base(server_dir, item)
    except ContentError:
        return
    for path in (base, base.with_name(base.name + ".disabled")):
        try:
            confine(server_dir, path).unlink(missing_ok=True)
        except ContentError:
            pass


def _sync_rows(session: Session, server_id: str, items: list[dict]) -> None:
    """Mirror manifest items into ``ContentItem`` rows (upsert by manifest id,
    delete rows the manifest no longer contains)."""
    rows = session.exec(
        select(ContentItem).where(ContentItem.server_id == server_id)
    ).all()
    by_id = {row.id: row for row in rows}
    seen: set[str] = set()
    for item in items:
        seen.add(item["id"])
        row = by_id.get(item["id"]) or ContentItem(
            id=item["id"],
            server_id=server_id,
            kind=item["kind"],
            source=item["source"],
            name=item["name"],
            filename=item["filename"],
        )
        row.kind = item["kind"]
        row.source = item["source"]
        row.project_id = item.get("project_id")
        row.version_id = item.get("version_id")
        row.version_number = item.get("version_number")
        row.slug = item.get("slug")
        row.name = item["name"]
        row.filename = item["filename"]
        row.sha512 = item.get("sha512")
        row.channel = item.get("channel", "release")
        row.enabled = item.get("enabled", True)
        row.pinned = item.get("pinned", False)
        session.add(row)
    for row in rows:
        if row.id not in seen:
            session.delete(row)
    session.commit()


def ensure_synced(session: Session, server_id: str, server_dir: Path) -> None:
    """Re-mirror rows from the manifest when the two disagree.

    The manifest is the source of truth; rows can go stale if a past sync
    failed after files were already placed (e.g. the pre-column-migration
    500) or if the server directory was restored/edited out of band. Cheap
    no-op when everything matches — safe to call from the list endpoint.
    """
    items = read_manifest(server_dir)
    rows = session.exec(
        select(ContentItem).where(ContentItem.server_id == server_id)
    ).all()
    manifest_state = {
        (
            i["id"],
            i.get("version_id"),
            i.get("channel", "release"),
            i.get("enabled", True),
            i.get("pinned", False),
            i["filename"],
        )
        for i in items
    }
    row_state = {
        (r.id, r.version_id, r.channel, r.enabled, r.pinned, r.filename) for r in rows
    }
    if manifest_state != row_state:
        _sync_rows(session, server_id, items)


# --- resolution ------------------------------------------------------------


def _loader_chain(loader: str | list[str] | None) -> list[str]:
    if loader is None:
        return []
    return [loader] if isinstance(loader, str) else list(loader)


def _matched_loader(version: dict, chain: list[str]) -> str | None:
    """Which loader in the chain this version actually satisfies — stored on
    the item so update checks re-resolve against the right facet (a Fabric
    build installed on a Quilt server must keep updating as Fabric)."""
    tagged = version.get("loaders") or []
    for candidate in chain:
        if candidate in tagged:
            return candidate
    return chain[0] if chain else None


def _prefer_primary(versions: list[dict], chain: list[str]) -> list[dict]:
    """Stable-partition: versions tagged for the chain's primary loader
    first, fallbacks after — a native Quilt build beats a newer Fabric one."""
    if len(chain) < 2:
        return versions
    primary = chain[0]
    native = [v for v in versions if primary in (v.get("loaders") or [])]
    rest = [v for v in versions if primary not in (v.get("loaders") or [])]
    return native + rest


def _side(project: dict) -> str:
    client = project.get("client_side") != "unsupported"
    server = project.get("server_side") != "unsupported"
    if client and server:
        return "both"
    return "client" if client else "server"


def _build_item(
    project: dict, version: dict, file: dict, *, loader: str | None,
    mc_version: str, channel: str, kind: str | None = None,
) -> dict:
    return {
        "id": uuid.uuid4().hex,
        "kind": kind or project.get("project_type", "mod"),
        "source": "modrinth",
        "project_id": version["project_id"],
        "version_id": version["id"],
        "version_number": version.get("version_number"),
        "slug": project.get("slug"),
        "name": project.get("title") or project.get("slug") or version["project_id"],
        "filename": file["filename"],
        "side": _side(project),
        "sha512": (file.get("hashes") or {}).get("sha512"),
        "game_version": mc_version,
        "loader": loader,
        "channel": channel,
        "enabled": True,
        "pinned": False,
    }


async def _resolve_install_set(
    source: Any,
    project_ref: str,
    *,
    version_id: str | None,
    loader: str | list[str] | None,
    mc_version: str,
    channel: str,
    include_optional: bool,
    skip_projects: set[str],
    kind: str | None = None,
) -> list[tuple[dict, dict]]:
    """The requested project + its dependency closure, as (project, version)
    pairs. ``skip_projects`` (already-installed ids) prune the walk; a
    processed set guards cycles. Dependency names come from one bulk call.

    The loader facet only applies to mods/plugins — resource packs are
    loaderless on Modrinth (only the game version filters them), and a mod
    can't be installed at all without a loader (vanilla server). A requested
    ``kind`` of "datapack" overrides: Modrinth models datapacks as mods whose
    versions carry the pseudo-loader "datapack", so that facet selects the
    datapack build of a project that also ships as a mod."""
    root_project = await source.get_project(project_ref)
    root_id = root_project["id"]

    if kind == "datapack":
        loader = "datapack"
    else:
        project_kind = kind or root_project.get("project_type", "mod")
        if project_kind in ("mod", "plugin"):
            if loader is None:
                raise ContentError(
                    f"{root_project.get('title', project_ref)} is a {project_kind} — "
                    "this server type cannot load it"
                )
        else:
            loader = None

    chain = _loader_chain(loader)
    versions = _prefer_primary(
        await source.list_versions(root_id, loader=loader, mc_version=mc_version),
        chain,
    )
    if version_id is not None:
        root_version = next((v for v in versions if v["id"] == version_id), None)
        if root_version is None:
            raise ContentError(
                f"Version {version_id} not found for {project_ref} "
                f"(loader={loader}, mc={mc_version})"
            )
    else:
        root_version = modrinth.select_version(versions, channel)
        if root_version is None:
            raise ContentError(
                f"No compatible version of {project_ref} for {loader} {mc_version}"
            )

    resolved: list[tuple[dict, dict]] = [(root_project, root_version)]
    processed: set[str] = {root_id} | skip_projects

    # Breadth-first dependency walk; queue holds project ids to resolve.
    queue = [
        pid
        for pid in modrinth.dependency_ids(root_version, include_optional=include_optional)
        if pid not in processed
    ]
    while queue:
        batch, queue = queue, []
        processed.update(batch)
        projects = {p["id"]: p for p in await source.get_projects(batch)}
        for pid in batch:
            project = projects.get(pid)
            if project is None:
                continue  # unavailable dependency — skip, don't fail the batch
            dep_versions = _prefer_primary(
                await source.list_versions(pid, loader=loader, mc_version=mc_version),
                chain,
            )
            dep_version = modrinth.select_version(dep_versions, channel)
            if dep_version is None:
                continue  # no compatible build; surfaceable later, not fatal
            resolved.append((project, dep_version))
            queue.extend(
                dpid
                for dpid in modrinth.dependency_ids(
                    dep_version, include_optional=include_optional
                )
                if dpid not in processed and dpid not in queue
            )
    return resolved


# --- operations ------------------------------------------------------------


async def install(
    session: Session,
    server_id: str,
    server_dir: Path,
    *,
    project_id: str,
    source_key: str = "modrinth",
    version_id: str | None = None,
    loader: str | list[str] | None,
    mc_version: str,
    channel: str = "release",
    include_optional_deps: bool = False,
    kind: str | None = None,
    probe: WriteProbe | None = None,
) -> list[ContentItem]:
    """Install a project (+ dependency closure) and return the affected rows.

    Re-installing an already-present project replaces its file/version in
    place (row id and enabled state survive). ``kind`` forces the content
    kind ("datapack" installs a project's datapack build). ``probe.wrote`` is
    set just before the first file is removed or downloaded.
    """
    source = get_source(source_key)
    async with _lock(server_id):
        items = read_manifest(server_dir)
        installed_projects = {
            i["project_id"] for i in items if i.get("project_id")
        }
        resolved = await _resolve_install_set(
            source,
            project_id,
            version_id=version_id,
            loader=loader,
            mc_version=mc_version,
            channel=channel,
            include_optional=include_optional_deps,
            # The requested project itself may be reinstalled; deps that are
            # already present are skipped.
            skip_projects=installed_projects,
            kind=kind,
        )

        by_project = {i.get("project_id"): i for i in items if i.get("project_id")}
        affected_ids: list[str] = []
        for project, version in resolved:
            file = modrinth.primary_file(version)
            if file is None:
                raise ContentError(f"{project.get('title')}: version has no files")
            # Store the loader the item was actually resolved under — None
            # for loaderless kinds (resource packs), "datapack" for datapack
            # builds, and for mods/plugins the chain entry this version
            # matched (a Fabric build on a Quilt server records "fabric").
            if kind == "datapack":
                item_loader: str | None = "datapack"
            elif project.get("project_type", "mod") in ("mod", "plugin"):
                item_loader = _matched_loader(version, _loader_chain(loader))
            else:
                item_loader = None
            new_item = _build_item(
                project, version, file,
                loader=item_loader, mc_version=mc_version, channel=channel,
                kind=kind,
            )
            # An explicitly chosen build for the requested project is pinned;
            # dependencies and channel-resolved installs follow updates.
            new_item["pinned"] = version_id is not None and project is resolved[0][0]
            old_item = by_project.get(new_item["project_id"])
            if old_item is not None:
                # Replace in place: keep identity + enabled state, drop old file.
                new_item["id"] = old_item["id"]
                new_item["enabled"] = old_item.get("enabled", True)
                new_item["channel"] = channel if project is resolved[0][0] else old_item.get("channel", channel)
                if probe is not None:
                    probe.wrote = True
                _delete_item_file(server_dir, old_item)
                items[items.index(old_item)] = new_item
            else:
                items.append(new_item)
            if probe is not None:
                probe.wrote = True
            await download_file(
                file["url"], item_file(server_dir, new_item),
                expected_hash=new_item["sha512"],
            )
            affected_ids.append(new_item["id"])

        write_manifest(server_dir, items)
        _sync_rows(session, server_id, items)
    rows = session.exec(
        select(ContentItem).where(ContentItem.server_id == server_id)
    ).all()
    return [r for r in rows if r.id in affected_ids]


def _find(items: list[dict], item_id: str) -> dict:
    for item in items:
        if item["id"] == item_id:
            return item
    raise ContentError("Content item not found")


async def patch_item(
    session: Session,
    server_id: str,
    server_dir: Path,
    item_id: str,
    *,
    enabled: bool | None = None,
    channel: str | None = None,
    pinned: bool | None = None,
) -> ContentItem:
    """Enable/disable (rename on disk), change the release channel, and/or
    pin/unpin the current version."""
    async with _lock(server_id):
        items = read_manifest(server_dir)
        item = _find(items, item_id)
        if enabled is not None and enabled != item.get("enabled", True):
            old_path = item_file(server_dir, item)
            item["enabled"] = enabled
            new_path = item_file(server_dir, item)
            if old_path.exists():
                old_path.rename(new_path)
        if channel is not None:
            item["channel"] = channel
        if pinned is not None:
            item["pinned"] = pinned
        write_manifest(server_dir, items)
        _sync_rows(session, server_id, items)
    row = session.get(ContentItem, item_id)
    assert row is not None
    return row


async def remove(
    session: Session, server_id: str, server_dir: Path, item_id: str
) -> None:
    """Uninstall: delete the file (either variant), the manifest entry, the row."""
    async with _lock(server_id):
        items = read_manifest(server_dir)
        item = _find(items, item_id)
        _delete_item_file(server_dir, item)
        items.remove(item)
        write_manifest(server_dir, items)
        _sync_rows(session, server_id, items)


async def check_updates(server_dir: Path, *, mc_version: str) -> list[dict]:
    """Installed items with a newer qualifying version. Returns
    ``[{item, new_version}]`` (manifest item + Modrinth version dict).
    Each item is checked with the loader it was installed under (``None``
    for loaderless kinds like resource packs)."""
    results: list[dict] = []
    for item in read_manifest(server_dir):
        if not item.get("project_id") or not item.get("version_id"):
            continue  # generated/uploaded file — nothing to check against
        if item.get("pinned"):
            continue  # the admin chose this exact build — leave it alone
        source = get_source(item["source"])
        if not hasattr(source, "check_update"):
            continue  # e.g. vanillatweaks — regenerate instead of update
        newest = await source.check_update(
            item["project_id"],
            item["version_id"],
            loader=item.get("loader"),
            mc_version=mc_version,
            channel=item.get("channel", "release"),
        )
        if newest is not None:
            results.append({"item": item, "new_version": newest})
    return results


@dataclass
class UpdateRun:
    """Outcome of ``apply_updates_all``: one human summary per item tried
    ("Sodium 0.9.0 → 0.9.1", or the failure), how many updates applied, how
    many items failed (before or after writing), and how many of those failed
    after already removing the item's old file."""

    summaries: list[str]
    applied: int
    failed_partway: int = 0
    failed: int = 0


def _count_failed(session: Session, run: UpdateRun, probe: WriteProbe, summary: str) -> None:
    """Note one failed item. The session is rolled back first: a failed
    commit of that item's rows must not leave the batch's shared session
    unusable for the next items."""
    session.rollback()
    run.summaries.append(summary)
    run.failed += 1
    if probe.wrote:
        run.failed_partway += 1


async def apply_updates_all(
    session: Session, server_id: str, server_dir: Path, *, mc_version: str
) -> UpdateRun:
    """Apply every qualifying update (per-item channel rules; Modrinth items
    only, like the manual flow). One item failing is reported in the
    summaries and never stops the batch — used by the update_mods schedule
    action. That holds for any failure of an item, a network error or a
    malformed provider answer included: the item may already have lost its
    old file, and a run that escaped here would leave the files it changed
    out of the returned ``UpdateRun`` (and so out of the timeline's Changes)."""
    run = UpdateRun(summaries=[], applied=0)
    for entry in await check_updates(server_dir, mc_version=mc_version):
        item = entry["item"]
        before = item.get("version_number") or item.get("version_id")
        probe = WriteProbe()
        try:
            row = await apply_update(
                session, server_id, server_dir, item["id"], mc_version=mc_version,
                probe=probe,
            )
        except (ContentError, ChecksumMismatch) as exc:
            _count_failed(session, run, probe, f"{item['name']}: update failed ({exc})")
            continue
        except Exception as exc:
            # Class name only: an httpx or OS error text carries URLs and
            # host paths, and the summary is shown on the timeline.
            log.warning("update of %s on %s failed", item["id"], server_id, exc_info=True)
            _count_failed(
                session, run, probe, f"{item['name']}: update failed ({type(exc).__name__})"
            )
            continue
        run.summaries.append(f"{item['name']} {before} → {row.version_number}")
        run.applied += 1
    return run


async def apply_update(
    session: Session,
    server_id: str,
    server_dir: Path,
    item_id: str,
    *,
    mc_version: str,
    version_id: str | None = None,
    probe: WriteProbe | None = None,
) -> ContentItem:
    """Swap an installed item's file for the newest qualifying version
    (checked under the loader the item was installed with) — or, with
    ``version_id``, for that exact build among the ones compatible with the
    server, newer or older (rollback). Choosing a build **pins** the item so
    update checks skip it; a plain update unpins. ``probe.wrote`` is set just
    before the old file is removed."""
    async with _lock(server_id):
        items = read_manifest(server_dir)
        item = _find(items, item_id)
        if not item.get("project_id"):
            raise ContentError("Item has no source project — cannot update")
        source = get_source(item["source"])
        if not hasattr(source, "check_update"):
            raise ContentError("This item is regenerated, not updated")
        if version_id is not None:
            versions = await source.list_versions(
                item["project_id"], loader=item.get("loader"), mc_version=mc_version
            )
            target = next((v for v in versions if v.get("id") == version_id), None)
            if target is None:
                raise ContentError(
                    f"Version {version_id} is not available for {item['name']} "
                    f"on Minecraft {mc_version}"
                )
        else:
            target = await source.check_update(
                item["project_id"],
                item["version_id"] or "",
                loader=item.get("loader"),
                mc_version=mc_version,
                channel=item.get("channel", "release"),
            )
            if target is None:
                raise ContentError("Already up to date")
        item["pinned"] = version_id is not None
        if target["id"] != item.get("version_id"):
            file = modrinth.primary_file(target)
            if file is None:
                raise ContentError("New version has no files")
            if probe is not None:
                probe.wrote = True
            _delete_item_file(server_dir, item)
            item.update(
                version_id=target["id"],
                version_number=target.get("version_number"),
                filename=file["filename"],
                sha512=(file.get("hashes") or {}).get("sha512"),
            )
            await download_file(
                file["url"], item_file(server_dir, item), expected_hash=item["sha512"]
            )
        write_manifest(server_dir, items)
        _sync_rows(session, server_id, items)
    row = session.get(ContentItem, item_id)
    assert row is not None
    return row
