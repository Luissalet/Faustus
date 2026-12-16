"""What a run actually changed in its workspace, shown at the closing audit.

Several lost tasks had the same shape: the work was right and the state left
behind was not what the request described. A test binary and a cache stayed
in a folder that had to hold one file; a value was replaced in a file outside
the scope of the request; a source tree was unpacked next to the folder it
was asked for. Each was patched with its own sentence in the audit. The
general tool is to show the agent its own footprint: the files created,
modified and deleted since the run began, and let it hold that list against
the request.

The workspace is scanned once when an unattended run starts (path, size and
modification time; nothing is read) and once at the audit. Large trees are
left out rather than scanned slowly.
"""
from __future__ import annotations

import os
from collections import OrderedDict
from typing import Dict, List, Optional, Tuple

MAX_FILES = 40000
MAX_LISTED = 12
_SKIP_DIRS = frozenset({".git", "node_modules", ".faustus", ".faustus-tmp", ".venv", "venv", ".tox"})
_KEEP = 64

Snapshot = Dict[str, Tuple[int, int]]
_START: "OrderedDict[str, Tuple[str, Snapshot]]" = OrderedDict()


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
                st = os.stat(full)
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
        return
    _START[key] = (os.path.abspath(root), snap)
    while len(_START) > _KEEP:
        _START.popitem(last=False)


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
    if not key or key not in _START or not root:
        return None
    start_root, before = _START[key]
    if os.path.abspath(root) != start_root:
        return None
    after = scan(root)
    if after is None:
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
        f"\n11. What this run changed under `{root}` since it started. Created: {_listed(created)}. Modified: "
        f"{_listed(modified)}. Deleted: {_listed(deleted)}. Hold this list against the request: everything it asks "
        "for is there, in the place and form it names; nothing it did not ask for was changed or removed; and what "
        "you made only for your own use (test scripts and builds, caches, logs) is gone from where results are "
        "delivered. Undo what does not belong."
    )