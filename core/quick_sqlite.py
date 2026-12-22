"""Small databases opened many times a turn, without waiting for the disk.

A dozen stores keep their own SQLite file and open it for each read or write.
Opening is cheap; two things around it were not. A commit in the default
journal waits for the disk, and in WAL the last connection to close copies the
log back into the file and waits too, so opening and closing one connection
per call paid it every time. ``tune`` puts the file in WAL and keeps one idle
connection open while the process lives, so nobody is the last to leave.

Not for a store whose rows must survive a power cut the instant they are
written (``effect_outbox``) or whose deletions must leave no trace in a side
file (``memory_journal``).
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
from typing import Dict, Optional, Set, Tuple

_lock = threading.Lock()
_schemas = threading.Lock()
_open: Dict[str, Tuple[Tuple[int, int], sqlite3.Connection]] = {}
_ready: Set[Tuple[str, Tuple[int, int], str]] = set()


def _identity(path: str) -> Optional[Tuple[int, int]]:
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_dev, found.st_ino


def tune(conn: sqlite3.Connection, path: object) -> None:
    """Prepare a connection just opened on ``path``. Never raises: where WAL is
    not possible (a network folder), the file keeps its mode and its waits."""
    name = os.path.abspath(str(path))
    try:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if mode != "wal":
            mode = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
        if mode != "wal":
            return
        conn.execute("PRAGMA synchronous=NORMAL")
        if "pytest" in sys.modules:
            return  # a test removes its folder, and Windows refuses while a file in it is open
        identity = _identity(name)
        with _lock:
            held = _open.get(name)
            if held is not None and held[0] == identity:
                return
            if held is not None:
                held[1].close()
            keeper = sqlite3.connect(name, timeout=5.0, check_same_thread=False)
            keeper.execute("SELECT count(*) FROM sqlite_master").fetchone()
            _open[name] = (identity, keeper)
    except sqlite3.Error:
        pass


def ready(path: object, schema: str) -> bool:
    """Whether this very file already went through that schema in this process.
    A file removed and made again counts as another."""
    identity = _identity(os.path.abspath(str(path)))
    return identity is not None and (os.path.abspath(str(path)), identity, schema) in _ready


def mark_ready(path: object, schema: str) -> None:
    identity = _identity(os.path.abspath(str(path)))
    if identity is not None:
        _ready.add((os.path.abspath(str(path)), identity, schema))


def ensure(conn: sqlite3.Connection, path: object, schema: str, script: str) -> None:
    """Run a CREATE TABLE IF NOT EXISTS script once per file, not once per connection."""
    def done() -> bool:
        # A new file may get the number of one just removed; an empty one says so.
        return ready(path, schema) and conn.execute("PRAGMA schema_version").fetchone()[0] > 0

    if done():
        return
    with _schemas:
        if not done():
            conn.executescript(script)
            mark_ready(path, schema)


def release(path: object = None) -> None:
    """Let go of one file, or of all of them, before replacing or deleting it."""
    with _lock:
        names = list(_open) if path is None else [os.path.abspath(str(path))]
        for name in names:
            held = _open.pop(name, None)
            if held is not None:
                held[1].close()
