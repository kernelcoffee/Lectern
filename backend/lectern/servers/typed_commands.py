"""Commands typed into a server's console, read for the timeline
(docs/explanation/timeline.md).

User decision 4: ``whitelist add|remove``, ``op``, ``deop``, ``ban``,
``pardon`` and ``kick`` are Changes whichever channel carried them. Two
channels send free text to a running server's stdin: Lectern's console
(``api/servers.py console_ws``) and command schedules (``scheduler.py``).
Before the text is sent, ``inspect`` reads its lines and the list files they
touch; once the server accepted it:

- a kick of a player online at that moment records ``player_kicked``
  (``record_kicks``); a kick of anyone else, a selector such as ``@a``
  included, stays plain text;
- every list touched is watched (``record_list_changes``) until the server's
  own rewrite of the file has settled, then one ``playerlist_changed`` per
  list names who was added or removed;
- everything else stays plain text: ``console_command`` for the console, the
  ``schedule_ran`` message for a schedule. A list line the server did not
  confirm within ``APPLY_TIMEOUT`` falls back to ``console_command`` when it
  came from the console, so a typed command never vanishes from the timeline.

Best effort, and never in the way of the command: like ``events.py`` every
function here swallows and logs its own errors (never the text, which may
hold a password), so the text is always sent.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from .. import events
from . import playerlists
from .manager import manager

log = logging.getLogger(__name__)

# kind → (added, removed) wording of a list change on the timeline, shared
# with the players API (``api/players.py``).
LIST_WORDS = {
    "whitelist": ("Whitelisted {name}", "Removed {name} from the whitelist"),
    "ops": ("Opped {name}", "De-opped {name}"),
    "banned": ("Banned {name}", "Pardoned {name}"),
}

# (verb, subcommand) of a list command → (list kind, adds). Minecraft's
# command names are case-sensitive, so the match is exact.
_LIST_COMMANDS: dict[tuple[str, str | None], tuple[str, bool]] = {
    ("whitelist", "add"): ("whitelist", True),
    ("whitelist", "remove"): ("whitelist", False),
    ("op", None): ("ops", True),
    ("deop", None): ("ops", False),
    ("ban", None): ("banned", True),
    ("pardon", None): ("banned", False),
}
# Every line break the server's console reader splits a stdin write on.
_LINE_BREAK = re.compile(r"\r\n|\r|\n")

# The server saves a list file in the tick it runs the command, but a lagging
# server or a name it must first look up with Mojang over a slow uplink can
# take seconds. Nothing waits on the watch, so it can afford to be patient.
APPLY_TIMEOUT = 10.0
POLL = 0.1


@dataclass
class _ListWatch:
    """A list file as it was before the line(s) touching it, and the reasons
    typed after ``ban`` (named on the event when exactly one)."""

    before: list[dict]
    reasons: list[str] = field(default_factory=list)


@dataclass
class TypedCommand:
    """What one piece of text sent to a server means for the timeline: the
    plain text (``console_command`` when it came from the console), the
    ``player_kicked`` messages, the list files to watch, and each list line
    with its list kind, in the order sent (the fallback text)."""

    console_text: str
    kicks: list[str] = field(default_factory=list)
    lists: dict[str, _ListWatch] = field(default_factory=dict)
    list_lines: list[tuple[str, str]] = field(default_factory=list)


def _words(line: str) -> list[str]:
    """A console line's words; the console accepts a leading ``/``."""
    return line.strip().removeprefix("/").split(maxsplit=1)


def _parse_kick(line: str) -> tuple[str, str | None] | None:
    """``kick <target> [reason]`` → (target, reason), else None."""
    words = _words(line)
    if len(words) < 2 or words[0] != "kick":
        return None
    target, _, reason = words[1].partition(" ")
    return target, reason.strip() or None


def _parse_list(line: str) -> tuple[str, bool, str | None] | None:
    """A whitelist/op/deop/ban/pardon line → (list kind, adds, ban reason)."""
    words = _words(line)
    if not words:
        return None
    verb, rest = words[0], words[1] if len(words) > 1 else ""
    sub: str | None = None
    if verb == "whitelist":
        sub_words = rest.split(maxsplit=1)
        if not sub_words:
            return None
        sub, rest = sub_words[0], sub_words[1] if len(sub_words) > 1 else ""
    entry = _LIST_COMMANDS.get((verb, sub))
    targets = rest.split(maxsplit=1)
    if entry is None or not targets:
        return None
    kind, adds = entry
    reason = targets[1].strip() if kind == "banned" and adds and len(targets) > 1 else None
    return kind, adds, reason or None


def _kick_message(server_id: str, target: str, reason: str | None) -> str | None:
    """``Kicked X`` for a target online at this moment, as ``kick_player``
    words it; None for anyone else (the server kicks nobody) or a selector,
    whose players the roster cannot name."""
    proc = manager.get_process(server_id)
    if proc is None:
        return None
    wanted = target.lower()
    player = next(
        (p for name, p in proc.roster.players.items() if name.lower() == wanted), None
    )
    if player is None:
        return None
    message = f"Kicked {player.name}"
    if player.bot:
        message += " (bot)"
    return f"{message}: {reason}" if reason else message


def _read(server_dir: Path, kind: str) -> list[dict] | None:
    """A list's members, or None when its file cannot be read or decoded (a
    permission error, bytes that are not UTF-8)."""
    try:
        return playerlists.read_list(server_dir, kind)
    except (OSError, ValueError) as exc:
        log.info("player list %s unreadable (%s)", kind, type(exc).__name__)
        return None


def _inspect(server_id: str, server_dir: Path, command: str) -> TypedCommand:
    lines = _LINE_BREAK.split(command)
    typed = TypedCommand(console_text="")
    plain: list[str] = []
    for line in lines:
        kick = _parse_kick(line)
        if kick is not None:
            message = _kick_message(server_id, *kick)
            if message is None:
                plain.append(line)
            else:
                typed.kicks.append(message)
            continue
        listed = _parse_list(line)
        if listed is None:
            plain.append(line)
            continue
        kind, _, reason = listed
        if kind not in typed.lists:
            before = _read(server_dir, kind)
            if before is None:
                plain.append(line)
                continue
            typed.lists[kind] = _ListWatch(before=before)
        typed.list_lines.append((kind, line))
        if reason is not None:
            typed.lists[kind].reasons.append(reason)
    typed.console_text = command if len(plain) == len(lines) else "\n".join(plain)
    return typed


def inspect(server_id: str, server_dir: Path | None, command: str) -> TypedCommand:
    """Read text before it is sent. Its list and kick lines are Changes; the
    rest stays plain text, as received when no line is a change.
    ``server_dir`` is None for a proxy, a server not installed or an unknown
    id: all of it is plain text. A list file that cannot be read leaves its
    line plain text. Never raises: on any failure all of it is plain text."""
    if server_dir is None:
        return TypedCommand(console_text=command)
    try:
        return _inspect(server_id, server_dir, command)
    except Exception:
        # Never the text (it may hold a password); the traceback names the cause.
        log.exception("typed command for server %s not inspected", server_id)
        return TypedCommand(console_text=command)


def record_kicks(server_id: str, typed: TypedCommand) -> None:
    """Record the kicks, once the running server accepted the text."""
    for message in typed.kicks:
        events.record(server_id, "player_kicked", message, touches_files=False)


def _named(entries: list[dict]) -> str:
    return ", ".join(e["name"] or e["uuid"] for e in entries)


def _change_message(kind: str, watch: _ListWatch, entries: list[dict]) -> str | None:
    before_ids = {e["uuid"] for e in watch.before}
    after_ids = {e["uuid"] for e in entries}
    added = [e for e in entries if e["uuid"] not in before_ids]
    removed = [e for e in watch.before if e["uuid"] not in after_ids]
    phrases: list[str] = []
    if added:
        phrase = LIST_WORDS[kind][0].format(name=_named(added))
        if len(watch.reasons) == 1:
            phrase += f": {watch.reasons[0]}"
        phrases.append(phrase)
    if removed:
        phrases.append(LIST_WORDS[kind][1].format(name=_named(removed)))
    return "; ".join(phrases) if phrases else None


async def _settled_lists(server_dir: Path, typed: TypedCommand) -> dict[str, list[dict]]:
    """Poll each watched list until the server's rewrite has settled: a read
    that differs from before and equals the read just before it. Minecraft
    truncates a list file and then writes it, so one read can land in
    between and see an empty or partial file (read as [] or unreadable); it
    is never taken for the new state on its own."""
    pending = dict(typed.lists)
    candidates: dict[str, list[dict]] = {}
    settled: dict[str, list[dict]] = {}
    for _ in range(max(2, int(APPLY_TIMEOUT / POLL))):
        if not pending:
            break
        await asyncio.sleep(POLL)
        for kind in list(pending):
            entries = _read(server_dir, kind)
            if entries is None or entries == pending[kind].before:
                candidates.pop(kind, None)
            elif candidates.get(kind) == entries:
                settled[kind] = entries
                del pending[kind]
            else:
                candidates[kind] = entries
    return settled


async def record_list_changes(
    server_id: str, server_dir: Path, typed: TypedCommand, *, console_fallback: bool
) -> None:
    """Wait for the server's own rewrite of each list a command touched, then
    record one ``playerlist_changed`` per list naming who was added or
    removed. A list not confirmed within ``APPLY_TIMEOUT`` (a refused
    command, a server too slow to apply it) records no change; with
    ``console_fallback`` its lines are recorded as ``console_command``
    instead. Never raises, except the task's own cancellation."""
    try:
        settled = await _settled_lists(server_dir, typed)
        for kind, entries in settled.items():
            message = _change_message(kind, typed.lists[kind], entries)
            if message is not None:
                events.record(server_id, "playerlist_changed", message, touches_files=True)
        unconfirmed = [line for kind, line in typed.list_lines if kind not in settled]
        if console_fallback and unconfirmed:
            events.record(server_id, "console_command", "\n".join(unconfirmed))
    except Exception:
        log.exception("typed list change for server %s not recorded", server_id)


class ListWatchers:
    """The ``record_list_changes`` tasks of one channel (a console socket, the
    scheduler), tracked so none is dropped unawaited: each runs on its own and
    ends within ``APPLY_TIMEOUT``, and the channel's teardown either waits for
    them (``drain``) or cancels them (``cancel``)."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[None]] = set()

    def __len__(self) -> int:
        return len(self._tasks)

    def watch(
        self, server_id: str, server_dir: Path, typed: TypedCommand, *, console_fallback: bool
    ) -> None:
        """Start watching the lists ``typed`` touched; a no-op when it touched none."""
        if not typed.lists:
            return
        task = asyncio.create_task(
            record_list_changes(server_id, server_dir, typed, console_fallback=console_fallback)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for every running watch to end."""
        if self._tasks:
            await asyncio.wait(set(self._tasks))

    def cancel(self) -> None:
        """Cancel every running watch; its list change goes unrecorded."""
        for task in self._tasks:
            task.cancel()
