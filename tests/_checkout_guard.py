"""Metadata-only watch on what a test run must never touch in its own checkout.

The checkout's `data/app.db` can be the database a Faustus the person uses runs
from, and `backups/pre-migration` holds the copies taken before its migrations.
No test may open the one or add to the other. This module records their file
metadata when the session starts (never opens the database) and names what
changed since: `tests/conftest.py` fails the run at the end of the session if
anything did, and `tests/test_repo_data_untouched.py` fails at its own point.
"""
from __future__ import annotations

import os
from typing import Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_FILE = os.path.join(ROOT, "data", "app.db")
COPIES_DIR = os.path.join(ROOT, "backups", "pre-migration")

_start: Optional[Dict[str, object]] = None


def _snapshot() -> Dict[str, object]:
    try:
        st = os.stat(DB_FILE)
        db: Optional[Tuple[int, int]] = (st.st_mtime_ns, st.st_size)
    except OSError:
        db = None
    try:
        copies = frozenset(os.listdir(COPIES_DIR))
    except OSError:
        copies = frozenset()
    return {"db": db, "copies": copies}


def start() -> None:
    """Record the state at the start of the session (the first call wins)."""
    global _start
    if _start is None:
        _start = _snapshot()


def changes() -> List[str]:
    """What differs from the start of the session; empty when nothing does."""
    if _start is None:
        return []
    now = _snapshot()
    found: List[str] = []
    new_copies = sorted(now["copies"] - _start["copies"])  # type: ignore[operator]
    if new_copies:
        found.append(f"{len(new_copies)} new file(s) in {COPIES_DIR}: {', '.join(new_copies[:5])}")
    if now["db"] != _start["db"]:
        found.append(f"{DB_FILE} changed: {_start['db']} -> {now['db']} (mtime_ns, size)")
    return found
