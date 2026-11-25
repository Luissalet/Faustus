"""Metadata-only watch on what a test run must never touch in its own checkout.

The checkout's `data/app.db` can be the database a Faustus the person uses runs
from, and `backups/pre-migration` holds the copies taken before its migrations.
No test may open the one or add to the other. This module records their file
metadata when the session starts (never opens the database) and names what
changed since: `tests/conftest.py` fails the run at the end of the session if
anything did, and `tests/test_repo_data_untouched.py` fails at its own point.

Three things are watched on the database: the file itself and its `-wal` and
`-shm` sidecars (a committed write that has not been checkpointed yet only
shows in the WAL), and any open of those paths made by this Python process
(`sqlite3.connect`, `open`, `os.open`), which leaves no trace in the metadata
when it writes nothing. A write made by a child process shows in the metadata
only.

`sqlite_url_files` is the other half: which files a SQLite `DATABASE_URL` can
open, so that `tests/conftest.py` can drop one that points into the checkout.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_FILE = os.path.join(ROOT, "data", "app.db")
COPIES_DIR = os.path.join(ROOT, "backups", "pre-migration")
SIDECARS = ("", "-wal", "-shm")

_start: Optional[Dict[str, object]] = None
_opened: List[str] = []
_hooked = False


def _stat(path: str) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _snapshot() -> Dict[str, object]:
    try:
        copies = frozenset(os.listdir(COPIES_DIR))
    except OSError:
        copies = frozenset()
    return {"db": {suffix: _stat(DB_FILE + suffix) for suffix in SIDECARS}, "copies": copies}


def _norm(path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _audit(event: str, args: tuple) -> None:
    if event not in ("sqlite3.connect", "open"):
        return
    try:
        path = args[0]
        if isinstance(path, int):  # a file descriptor, not a path
            return
        text = os.fsdecode(path)
        if "app.db" not in text:
            return
        full = _norm(text)
        if any(full == _norm(DB_FILE + suffix) for suffix in SIDECARS):
            _opened.append(f"{event} {full}")
    except Exception:
        pass


def start() -> None:
    """Record the state at the start of the session (the first call wins) and
    begin noting opens of the database made by this process."""
    global _start, _hooked
    if _start is None:
        _start = _snapshot()
    if not _hooked:
        sys.addaudithook(_audit)
        _hooked = True


def changes() -> List[str]:
    """What differs from the start of the session; empty when nothing does."""
    if _start is None:
        return []
    now = _snapshot()
    found: List[str] = []
    new_copies = sorted(now["copies"] - _start["copies"])  # type: ignore[operator]
    if new_copies:
        found.append(f"{len(new_copies)} new file(s) in {COPIES_DIR}: {', '.join(new_copies[:5])}")
    for suffix in SIDECARS:
        before, after = _start["db"][suffix], now["db"][suffix]  # type: ignore[index]
        if before != after:
            found.append(f"{DB_FILE + suffix} changed: {before} -> {after} (mtime_ns, size)")
    if _opened:
        found.append(f"this process opened the checkout's database: {', '.join(sorted(set(_opened))[:5])}")
    return found


def _reads_as_memory_uri(name: str, query) -> bool:
    """Does this `file:` URL open a memory database, with the exact rules of the
    driver and of SQLite (which compare names case-sensitively)?

    SQLAlchemy reads the key `uri` exactly (`URI=true` is ignored, so the name is a
    plain file name) and turns its value into a bool with its own `asbool` (`y`, `t`,
    `on`, `1` are true; anything it cannot read makes the connection fail, opening
    nothing). Only then does SQLite parse the name as a URI, and only a name that
    starts with exactly `file:`; in it the key `mode` with the value `memory`, both
    exact (`MODE=memory` and `mode=Memory` do not make a memory database), or a path
    that is exactly `:memory:`, does. Repeated keys reach SQLite as a tuple's text, never as
    `memory`."""
    from sqlalchemy import util
    try:
        read: dict = {}
        util.coerce_kw_type(dict(query or {}), "uri", bool, dest=read)
    except ValueError:
        return False
    if not read.get("uri", False) or not name.startswith("file:"):
        return False
    mode = (query or {}).get("mode")
    # The special name is the whole path `:memory:` (percent-escapes decoded, a `#fragment`
    # ignored): `file::memory:`, `file::memory:#x`, `file:%3Amemory%3A`. A longer path that
    # merely starts that way (`file::memory:algo`, `file::memory:/../data/app.db`) is a file.
    path = unquote(name[len("file:"):].split("#", 1)[0])
    return path == ":memory:" or (isinstance(mode, str) and mode == "memory")


def sqlite_url_files(url: str, root: str = ROOT, cwd: Optional[str] = None) -> List[str]:
    """Every file path a SQLite `DATABASE_URL` could open, the way `core.database`
    reads it, for any driver (`sqlite`, `sqlite+pysqlite`, `sqlite+aiosqlite`, ...).

    * a plain path is absolute, or relative to the app root (`_normalize_sqlite_url`);
    * `file:` names are returned under both readings, because the same URL opens a
      file literally called `file:...` (relative to the working folder) unless
      `uri=true` makes SQLite read it as a URI (`_sqlite_db_path`);
    * memory databases, other backends and unparsable URLs open no file: `[]`. That
      includes `file::memory:` and `mode=memory` only where `_reads_as_memory_uri` says
      the driver and SQLite really make it one; anywhere else the same URL opens a file.
    """
    from sqlalchemy.engine import make_url
    try:
        parsed = make_url(url)
    except Exception:
        return []
    if parsed.get_backend_name() != "sqlite":
        return []
    name = str(parsed.database or "")
    if not name or name == ":memory:":
        return []
    cwd = cwd or os.getcwd()
    if not name.lower().startswith("file:"):
        return [name if os.path.isabs(name) else os.path.join(root, name)]
    found = [os.path.join(cwd, name)]
    if _reads_as_memory_uri(name, parsed.query):
        return []
    uri = urlparse(name)
    path = unquote(uri.path or "")
    if not path or path == ":memory:":
        return found
    if uri.netloc and uri.netloc.lower() != "localhost":
        path = f"//{uri.netloc}{path}"
    elif re.match(r"^/[A-Za-z]:", path):  # file:///C:/x -> C:/x
        path = path[1:]
    found.append(path if os.path.isabs(path) else os.path.join(cwd, path))
    return found
