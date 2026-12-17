"""Describe observed workspace changes without inferring their author.

Compare path, size and modification time at the start and closing audit.
A concurrent writer can change the same tree. Large trees are skipped.

Why it exists. Several lost tasks had the same shape: the work was right and the state left
behind was not what the request described. A test binary and a cache stayed
in a folder that had to hold one file; a value was replaced in a file outside
the scope of the request; a source tree was unpacked next to the folder it
was asked for. Each was patched with its own sentence in the audit. The
general tool is to show the agent its own footprint: the files created,
modified and deleted since the run began, and let it hold that list against
the request.
"""
from __future__ import annotations

import logging
import os
import subprocess
from collections import OrderedDict
from typing import Dict, FrozenSet, List, Optional, Tuple

logger = logging.getLogger(__name__)

MAX_FILES = 40000
MAX_LISTED = 12
_SKIP_DIRS = frozenset({".git", "node_modules", ".faustus", ".faustus-tmp", ".venv", "venv", ".tox"})
_KEEP = 64

Snapshot = Dict[str, Tuple[int, int]]
_START: "OrderedDict[str, Tuple[str, Snapshot]]" = OrderedDict()
#: Files that already differed from the last commit when the run began (None: not known).
_DIRTY: Dict[str, Optional[FrozenSet[str]]] = {}


def _dirty_paths(root: str, timeout: float = 30.0, quiet: bool = False) -> Optional[FrozenSet[str]]:
    """Paths under root that differ from the last commit, or None when that
    cannot be told. Reads only: it takes no lock another git command would wait on."""
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", root, "diff", "--name-only", "--relative", "-z", "HEAD", "--"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as err:
        logger.info("[harness] start state: what already differed from the last commit is not known (%s)",
                    type(err).__name__)
        return None
    if proc.returncode != 0:
        logger.info("[harness] start state: what already differed from the last commit is not known (git: %s)",
                    (proc.stderr or "").strip().splitlines()[-1][:160] if (proc.stderr or "").strip() else proc.returncode)
        return None
    found = frozenset(p for p in proc.stdout.split("\0") if p)
    if not quiet:
        logger.info("[harness] start state: %d file(s) already differed from the last commit", len(found))
    return found


def scan(root: str) -> Optional[Snapshot]:
    """Relative path -> (size, mtime_ns) for every file under root; None when
    root is missing or holds more than MAX_FILES files."""
    if not root or not os.path.isdir(root):
        return None
    found: Snapshot = {}
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in names:
            full = os.path.join(base, name)
            try:
                st = os.stat(full, follow_symlinks=False)
            except OSError:
                continue
            found[os.path.relpath(full, root).replace(os.sep, "/")] = (st.st_size, st.st_mtime_ns)
            if len(found) > MAX_FILES:
                return None
    return found


def remember(key: Optional[str], root: Optional[str]) -> None:
    """Keep the state of root at the start of the run `key` (first call wins)."""
    if not key or not root or key in _START:
        return
    snap = scan(root)
    if snap is None:
        logger.info("[harness] start state: not kept (no folder, or more than %d files)", MAX_FILES)
        return
    _START[key] = (os.path.abspath(root), snap)
    _DIRTY[key] = _dirty_paths(root)
    while len(_START) > _KEEP:
        _DIRTY.pop(_START.popitem(last=False)[0], None)


def existed(key: Optional[str], path: str) -> bool:
    """Whether `path` (relative to the root) was there when the run began; False when not known."""
    start = _START.get(key) if key else None
    return bool(start) and str(path or "").replace("\\", "/") in start[1]


def own_changes(key: Optional[str], root: Optional[str]) -> Optional[Tuple[List[str], List[str]]]:
    """(own, changed): the files that differ from the last commit now, and of
    those the ones that matched it when the run began, whose difference is
    therefore this run's own. None when either state is not known. It does
    not depend on the scan of the tree: version control answers both."""
    before = _DIRTY.get(key) if key else None
    start = _START.get(key) if key else None
    if before is None or not root or not start or os.path.abspath(root) != start[0]:
        return None
    now = _dirty_paths(root, quiet=True)
    if now is None:
        return None
    changed = sorted(now)
    return [p for p in changed if p not in before], changed


def _collapse(paths: List[str], known_dirs: set) -> List[str]:
    """Group files under the shallowest directory that is not in known_dirs."""
    groups: "OrderedDict[str, int]" = OrderedDict()
    for path in sorted(paths):
        parts = path.split("/")
        label = path
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            if parent not in known_dirs:
                label = parent + "/"
                break
        groups[label] = groups.get(label, 0) + 1
    return [f"{label} ({count} files)" if label.endswith("/") else label for label, count in groups.items()]


def _dirs_of(snapshot: Snapshot) -> set:
    out = set()
    for path in snapshot:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            out.add("/".join(parts[:depth]))
    return out


def changes(key: Optional[str], root: Optional[str]) -> Optional[Tuple[List[str], List[str], List[str]]]:
    """(created, modified, deleted) since remember(key, root), or None without a start state."""
    start = _START.get(key) if key and root else None
    if not start:
        logger.info("[harness] footprint: no state kept from the start of this request")
        return None
    start_root, before = start
    if os.path.abspath(root) != start_root:
        logger.info("[harness] footprint: the folder is not the one the request started in")
        return None
    after = scan(root)
    if after is None:
        logger.info("[harness] footprint: the folder now holds more than %d files (%d at the start)",
                    MAX_FILES, len(before))
        return None
    created = [p for p in after if p not in before]
    deleted = [p for p in before if p not in after]
    modified = sorted(p for p in after if p in before and after[p] != before[p])
    return _collapse(created, _dirs_of(before)), modified, _collapse(deleted, _dirs_of(after))


def _listed(items: List[str]) -> str:
    if not items:
        return "nothing"
    shown = ", ".join(f"`{i}`" for i in items[:MAX_LISTED])
    return shown + (f" and {len(items) - MAX_LISTED} more" if len(items) > MAX_LISTED else "")


def audit_addendum(changed: Optional[Tuple[List[str], List[str], List[str]]], root: str) -> str:
    if not changed or not any(changed):
        return ""
    created, modified, deleted = changed
    return (
        f"\n- Changes observed under `{root}` since this request started (possibly by other writers). "
        f"Created: {_listed(created)}. Modified: {_listed(modified)}. Deleted: {_listed(deleted)}. "
        "Check scope and ownership before cleanup. Preserve unrelated work."
    )
