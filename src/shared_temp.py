"""What was already in a shared temporary place when a request began.

Why it exists. Runs keep using fixed names in the machine's shared temporary
folder for their scratch work: they clear `/tmp/<name>` recursively before
creating it, redirect output over `/tmp/<name>.txt`, and remove both when
done. On a machine other programs use, a fixed name there may be someone
else's. Nothing tells a run so, and an inventory taken at the end is too
late.

What the harness can establish is narrow and certain: which names were at
the top of the shared temporary folders when the request began. A command
about to delete recursively, or overwrite, something under one of those
names is about to touch what this request did not create. Where nobody is
asked before destructive commands (the guard only observes), the first
attempt of such a command in a run is handed back with that fact; sent
again, it runs -- the request itself may ask for exactly that path.

Nothing is inferred from a `mkdir -p`, from a name looking temporary, or
from what the run did earlier: a name that was not there at the start is the
run's own and is never held. Paths built by expansion (`$VAR`, globs,
command substitution) are not resolved and not held.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shlex
import tempfile
import threading
from collections import OrderedDict
from typing import Dict, FrozenSet, List, Optional, Tuple

logger = logging.getLogger(__name__)

MARK = "[Harness note: not this run's]"
MAX_NAMES = 5000
_KEEP = 128
_AT_START: "OrderedDict[str, Dict[str, FrozenSet[str]]]" = OrderedDict()
_HANDED_BACK: "OrderedDict[str, float]" = OrderedDict()
_lock = threading.Lock()
_TARGET = re.compile(r"\s*(\"[^\"]+\"|'[^']+'|[^\s;&|<>]+)")


def _redirect_targets(part: str) -> List[str]:
    """Where an unquoted `>` sends output. A `>` inside quoted text is text."""
    found: List[str] = []
    quote = ""
    index = 0
    while index < len(part):
        char = part[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == ">":
            before = part[index - 1] if index else ""
            after = part[index + 1] if index + 1 < len(part) else ""
            if before not in ">&" and after not in ">&":
                target = _TARGET.match(part, index + 1)
                if target:
                    found.append(target.group(1))
                    index = target.end()
                    continue
        index += 1
    return found
_RMTREE = re.compile(r"\brmtree\(\s*(?:r|R)?(['\"])(.+?)\1")
_UNRESOLVED = re.compile(r"[$`*?\[\]{}~]")


def roots() -> List[str]:
    """The shared temporary folders of this machine (existing ones, no duplicates)."""
    found = []
    for path in (tempfile.gettempdir(), "/tmp", "/var/tmp"):
        try:
            real = os.path.realpath(path)
        except OSError:
            continue
        if os.path.isdir(real) and real not in found and (os.name != "nt" or path == tempfile.gettempdir()):
            found.append(real)
    return found


def remember(session_id: Optional[str]) -> None:
    """Keep the names at the top of the shared temporary folders as the request of this session begins."""
    if not session_id:
        return
    names: Dict[str, FrozenSet[str]] = {}
    for root in roots():
        try:
            listed = os.listdir(root)
        except OSError:
            continue
        if len(listed) <= MAX_NAMES:
            names[root] = frozenset(listed)
    with _lock:
        _AT_START[str(session_id)] = names
        _AT_START.move_to_end(str(session_id))
        while len(_AT_START) > _KEEP:
            _AT_START.popitem(last=False)


def _command(tool: str, content) -> str:
    if isinstance(content, dict):
        return str(content.get("command") or content.get("code") or "")
    text = str(content or "")
    if text.lstrip().startswith("{"):
        try:
            import json
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return str(parsed.get("command") or parsed.get("code") or text)
        except ValueError:
            pass
    return text


def _words(part: str) -> List[str]:
    # A path written with backslashes is not escaped text: read it as it stands.
    windows = bool(re.search(r"[A-Za-z]:\\|\\\\", part))
    try:
        words = shlex.split(part, posix=not windows)
    except ValueError:
        words = part.split()
    return [w.strip("\"'") for w in words] if windows else words


def targets(command: str) -> List[str]:
    """Literal absolute paths a command would delete recursively or overwrite, as far as it says."""
    out: List[str] = []
    cwd = ""

    def add(raw: str) -> None:
        path = raw.strip().strip("\"'")
        if not path or _UNRESOLVED.search(path):
            return
        if not os.path.isabs(path) and not re.match(r"^[A-Za-z]:[\\/]", path):
            if not cwd:
                return
            path = os.path.join(cwd, path)
        out.append(os.path.normpath(path))

    for found in _RMTREE.finditer(command):
        add(found.group(2))
    from src.agent_harness import split_shell_parts
    # Cut where the shell would: a separator inside quoted text is text. A
    # line whose quoting does not close is not taken apart at all.
    for part in (p.strip() for p in (split_shell_parts(command, pipes=True) or [])):
        if not part:
            continue
        for target in _redirect_targets(part):
            add(target)
        words = _words(part)
        if not words:
            continue
        if words[0] == "cd" and len(words) == 2:
            where = words[1]
            cwd = "" if _UNRESOLVED.search(where) else (where if os.path.isabs(where) else (os.path.join(cwd, where) if cwd else ""))
            continue
        plain = [w for w in words[1:] if not w.startswith("-")]
        flags = [w for w in words[1:] if w.startswith("-")]
        if words[0] == "rm" and any(w == "--recursive" or (not w.startswith("--") and re.search(r"[rR]", w)) for w in flags):
            for item in plain:
                add(item)
        elif words[:3] == ["git", "worktree", "remove"]:
            for item in [w for w in words[3:] if not w.startswith("-")]:
                add(item)
    return out


def preexisting(session_id: Optional[str], command: str) -> List[Tuple[str, str]]:
    """(path, the top-level entry it lies under) for each path the command
    would remove or overwrite that exists now and lies under a name that was
    already at the top of a shared temporary folder when the request of this
    session began. A path that is not there yet has nothing to lose."""
    with _lock:
        at_start = dict(_AT_START.get(str(session_id or ""), {}))
    if not at_start:
        return []
    hits: List[Tuple[str, str]] = []
    for path in targets(command):
        try:
            real = os.path.realpath(path)
        except OSError:
            continue
        if not os.path.lexists(real):
            continue
        for root, names in at_start.items():
            prefix = root.rstrip("\\/") + os.sep
            if not real.startswith(prefix):
                continue
            first = real[len(prefix):].split(os.sep, 1)[0]
            if first and first in names and all(path != seen for seen, _ in hits):
                hits.append((path, os.path.join(root, first)))
    return hits


def first_attempt(tool_name, content, session_id: Optional[str] = "", run_id: str = "") -> Optional[str]:
    """The text to hand back instead of running the command, or None to go on. Never raises."""
    try:
        from src.tool_capabilities import GUARD_SHELL_TOOLS, command_guard_mode
        if command_guard_mode() != "observe" or str(tool_name or "") not in GUARD_SHELL_TOOLS:
            return None
        command = _command(str(tool_name or ""), content)
        hits = preexisting(session_id, command)
        if not hits:
            return None
        key = hashlib.sha256(f"{run_id}\0{tool_name}\0{command}".encode("utf-8", "replace")).hexdigest()
        with _lock:
            if key in _HANDED_BACK:
                return None
            _HANDED_BACK[key] = 1.0
            while len(_HANDED_BACK) > 512:
                _HANDED_BACK.popitem(last=False)
        shown = "; ".join(
            f"`{path}`" + ("" if os.path.normcase(path) == os.path.normcase(top) else f" (inside `{top}`)")
            for path, top in hits[:4])
        logger.info("[gate] a command over %d existing path(s) under entries that were in a shared temporary folder "
                    "before the request was handed back once", len(hits))
        return (
            f"{MARK} This command was not run. It would delete or overwrite {shown}. The entry it names or lies in "
            "was already in a temporary folder shared with other programs when this request began, and nothing "
            "shows that this run created what is there. Keep scratch work in a folder of your own, created under "
            "`$TMPDIR`, which belongs to this run. If the request itself asks for that path to be removed or "
            "replaced, send the same command again."
        )
    except Exception as exc:  # noqa: BLE001 - never break the hot path
        logger.debug("shared_temp.first_attempt skipped: %r", exc)
        return None
