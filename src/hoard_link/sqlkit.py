"""One SQLite ``Database`` for every Hoard app (replaces 16 copies of the same ~70-line class).

Standard library only. The Node twin is ``openDatabase`` in ``js/hoard-commons/server.js`` (over ``node:sqlite``).

The family convention is kept: **one connection shared by every thread, guarded by one re-entrant lock**, rows as
``sqlite3.Row``, WAL, autocommit mode (``isolation_level=None``) so transactions are explicit. What changes:

* :meth:`Database.tx` is **re-entrant** (a depth counter; the outermost call does ``BEGIN IMMEDIATE`` / ``COMMIT`` /
  ``ROLLBACK``, a nested one is a ``SAVEPOINT`` so an inner failure that the caller catches rolls back only the
  inner part) and it **releases the lock when ``BEGIN`` itself fails**. The old ``_Transaction.__enter__`` took the
  lock and then ran ``BEGIN IMMEDIATE``; one ``database is locked`` error left the lock held forever and every
  other thread hung. That bug was in all 16 copies.
* ``busy_timeout`` is explicit (15 s by default) so a second process (the hub's online backup, Faustus reading)
  waits instead of failing with ``database is locked``.
* Migrations are a list of SQL strings or callables, applied in order, **each in its own transaction** together
  with the ``schema_version`` row. DDL runs statement by statement through the connection (``executescript``
  commits implicitly, so a failure half way used to leave partial DDL with the version not advanced).
* ``backup_to`` (online backup through the sqlite3 backup API), ``check_fts5``, settings with JSON values and the
  ``dumps`` / ``loads`` / ``row_dict`` helpers every ``db.py`` carried.
* :func:`copy_database` is the one way to copy a database that another process may have open.
"""

from __future__ import annotations

import errno
import glob
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence, Union

from .atomic import replace_with_retry, tmp_path_for

__all__ = ["Database", "Migration", "check_fts5", "copy_database", "keep_before", "rewrites", "split_statements", "dumps", "loads", "row_dict",
           "row_dicts"]

log = logging.getLogger("hoard_link.sqlkit")

Migration = Union[str, Callable[[sqlite3.Connection], None]]
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SYNC = {"OFF", "NORMAL", "FULL", "EXTRA", "0", "1", "2", "3"}
_JOURNAL = {"DELETE", "TRUNCATE", "PERSIST", "MEMORY", "WAL", "OFF"}


# ------------------------------------------------------------------ helpers

def dumps(obj: Any) -> str:
    """Compact JSON for a TEXT column (non-ASCII kept, unknown objects as ``str``)."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def loads(value: Any, default: Any = None) -> Any:
    """Parse a JSON TEXT column; ``None``, an empty string or invalid JSON give ``default``."""
    if value is None or value == "":
        return default
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace")
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def row_dict(row: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    """``dict(row)`` that tolerates ``None``."""
    return None if row is None else dict(row)


def row_dicts(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]


def split_statements(script: str) -> list[str]:
    """Split a SQL script into complete statements (``sqlite3.complete_statement`` understands quotes, comments and
    ``CREATE TRIGGER ... BEGIN ... END;`` bodies, so a ``;`` inside any of them does not split). A trailing fragment
    without ``;`` is kept as the last statement; comment-only fragments are dropped."""
    out: list[str] = []
    start = 0
    pos = script.find(";")
    while pos != -1:
        chunk = script[start:pos + 1]
        if sqlite3.complete_statement(chunk):
            if _has_sql(chunk):
                out.append(chunk.strip())
            start = pos + 1
        pos = script.find(";", pos + 1)
    tail = script[start:]
    if _has_sql(tail):
        out.append(tail.strip())
    return out


def _has_sql(fragment: str) -> bool:
    """False for whitespace and ``--`` / ``/* */`` comments only (``;`` alone counts as nothing too)."""
    text = re.sub(r"/\*.*?\*/", "", fragment, flags=re.S)
    return any(line.strip().strip(";").strip() and not line.strip().startswith("--") for line in text.splitlines())


def check_fts5(conn: Any) -> bool:
    """True when this SQLite build has FTS5 (a throwaway virtual table in the ``temp`` schema is created and
    dropped). Accepts a connection or a :class:`Database`."""
    raw = getattr(conn, "conn", conn)
    lock = getattr(conn, "lock", None)
    try:
        if lock is not None:
            lock.acquire()
        try:
            raw.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.__hl_fts5_probe USING fts5(x)")
            raw.execute("DROP TABLE IF EXISTS temp.__hl_fts5_probe")
            return True
        finally:
            if lock is not None:
                lock.release()
    except sqlite3.Error:
        return False


def _open_read_only(path: Path, timeout_s: float) -> sqlite3.Connection:
    """A connection that never creates or changes ``path``. A database left in WAL mode in a folder that cannot be written
    needs ``immutable``, which is only right when no ``-wal`` holds pages of its own."""
    uri = path.absolute().as_uri()
    conn = sqlite3.connect(uri + "?mode=ro", uri=True, timeout=timeout_s, isolation_level=None)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError as exc:
        conn.close()
        wal = path.with_name(path.name + "-wal")
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_CANTOPEN or (wal.exists() and wal.stat().st_size):
            raise
    except BaseException:
        conn.close()
        raise
    return sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True, timeout=timeout_s, isolation_level=None)


def _quick_check(conn: sqlite3.Connection) -> str:
    try:
        return str(conn.execute("PRAGMA quick_check(1)").fetchone()[0])
    except sqlite3.DatabaseError as exc:
        return str(exc)


#: Up to this size a database whose writers wait for the copy (any journal but WAL) is copied in a single step.
_COPY_AT_ONCE = 64 << 20
#: Pages per step above it.
_COPY_PAGES = 2048
#: How often such a copy may start again, because the database keeps being written, before it is done in a single step.
_COPY_RESTARTS = 4


def copy_database(source: Union[str, Path], dest: Union[str, Path], *, timeout_s: float = 30.0, check: bool = True) -> Path:
    """A consistent copy at ``dest`` of a SQLite file that other processes may have open. Returns ``dest``.

    The source is opened read-only and copied with SQLite's own backup API: what is still in its ``-wal`` is in the copy, a
    transaction half way is not, and the copy is one file without sidecars. In WAL mode a single step copies everything and
    nobody waits. With any other journal the writers wait for the copy, so a big database goes a few megabytes at a time; if
    it is written so often that the copy keeps starting again, it is finished in one step.

    ``dest`` appears whole or not at all: the copy is written next to it, checked (``check``) and moved into place. Raises
    ``FileNotFoundError`` without a source, ``TimeoutError`` when somebody holds the database for ``timeout_s``, ``OSError``
    (``ENOSPC``) when the disk fills up and ``sqlite3.DatabaseError`` when the copy is damaged and the source is not, or the
    source cannot be read as a database.
    """
    path, target = Path(source), Path(dest)
    if not path.is_file():
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_path_for(target)
    held: list[float] = []
    seen = {"left": None, "restarts": 0}

    def progress(status: int, remaining: int, _total: int) -> None:
        now = time.monotonic()
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            held.append(now)
            if now - held[0] >= timeout_s:
                raise TimeoutError(f"{path.name} is locked by another process")
            return
        held.clear()
        if seen["left"] is not None and remaining >= seen["left"]:
            seen["restarts"] += 1
            if seen["restarts"] > _COPY_RESTARTS:
                raise _StartsAgain
        seen["left"] = remaining

    try:
        try:
            src = _open_read_only(path, timeout_s)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise TimeoutError(f"{path.name} is locked by another process") from exc
            raise
        try:
            out = sqlite3.connect(str(tmp), isolation_level=None)
            try:
                at_once = (path.stat().st_size <= _COPY_AT_ONCE
                           or str(src.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal")
                try:
                    src.backup(out, pages=-1 if at_once else _COPY_PAGES, progress=progress, sleep=0.1)
                except _StartsAgain:
                    seen.update(left=None)
                    src.backup(out, pages=-1, progress=progress, sleep=0.1)
                if check and (found := _quick_check(out)) != "ok":
                    if _quick_check(src) == "ok":
                        raise sqlite3.DatabaseError(f"the copy of {path.name} is damaged: {found}")
                    log.warning("%s was already damaged when it was copied: %s", path, found)
            finally:
                out.close()
        finally:
            src.close()
        replace_with_retry(tmp, target)
    except BaseException as exc:
        for leftover in (tmp, *(tmp.with_name(tmp.name + end) for end in ("-wal", "-shm", "-journal"))):
            try:
                leftover.unlink()
            except OSError:
                pass
        if getattr(exc, "sqlite_errorcode", 0) == sqlite3.SQLITE_FULL:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(target)) from exc
        raise
    return target


class _StartsAgain(Exception):
    """The source changed under a copy made in steps, again and again."""


#: A database bigger than this is migrated without keeping the old one: the copy would take longer than the migration.
KEEP_BEFORE_MAX_BYTES = 1_000_000_000
_REWRITE = re.compile(r"\b(?:DROP|DELETE|UPDATE|REPLACE|RENAME)\b", re.I)
_CLAUSE = re.compile(r"\bON\s+(?:DELETE|UPDATE)\b", re.I)


def rewrites(step: "Migration") -> bool:
    """Whether a migration can change or remove what is already stored. Code is assumed to; SQL that only creates or adds
    columns does not."""
    if callable(step):
        return True
    return any(_REWRITE.search(_CLAUSE.sub(" ", s)) for s in split_statements(step) if not re.match(r"\s*CREATE\s+(?:TEMP\w*\s+)?TRIGGER\b", s, re.I))


def keep_before(path: Union[str, Path], version: Union[int, str], *, max_bytes: int = KEEP_BEFORE_MAX_BYTES) -> Optional[Path]:
    """Keep the database at ``path`` as it is now, beside it, as ``<name>.before-v<version>``.

    Call it before a migration that rewrites or deletes, outside any transaction (:meth:`Database.migrate` does it by
    itself). It is made once: a copy that is already there is left alone, because after an interrupted migration the file may
    be half way. Only the newest one stays, so the folder does not grow with every version. Returns the copy, or ``None``
    when there is nothing to keep, the file is bigger than ``max_bytes`` or the copy cannot be made; a migration never
    waits for it nor fails because of it."""
    source = Path(path)
    target = source.with_name(f"{source.name}.before-v{version}")
    try:
        if target.is_file():
            return target
        size = sum(p.stat().st_size for p in (source, source.with_name(source.name + "-wal")) if p.is_file())
        if not size or size > max_bytes or shutil.disk_usage(source.parent).free < size * 3:
            if size:
                log.warning("%s (%s MB) is migrated without keeping a copy", source, size // 1_000_000)
            return None
        copy_database(source, target, timeout_s=10.0, check=False)
        for old in source.parent.glob(glob.escape(source.name) + ".before-v*"):
            if old != target:
                old.unlink(missing_ok=True)
        return target
    except (OSError, sqlite3.Error) as error:           # TimeoutError is an OSError
        log.warning("%s: no copy before migrating: %s", source, error)
        return None


def _ident(name: str) -> str:
    if not isinstance(name, str) or not _IDENT.match(name):
        raise ValueError(f"not a valid SQL identifier: {name!r}")
    return name


# ------------------------------------------------------------------ the database

class Database:
    """A SQLite file behind one shared connection and one re-entrant lock.

    ``migrations`` is a sequence of SQL strings (scripts of several statements are fine) or callables that receive
    the connection (already inside the migration's transaction). The 1-based position is the schema version, stored
    in ``schema_version``; existing databases keep working because only the entries after the stored version run.
    ``on_open(conn)`` runs after the pragmas and before the migrations (for ``secure_delete`` and the like).
    ``journal_mode`` overrides ``wal`` (Dorian keeps ``DELETE``).
    """

    def __init__(self, path: Union[str, Path], *, migrations: Sequence[Migration] = (), busy_timeout_ms: int = 15000,
                 wal: bool = True, foreign_keys: bool = True, synchronous: str = "NORMAL", journal_mode: Optional[str] = None,
                 check_same_thread: bool = False, on_open: Optional[Callable[[sqlite3.Connection], None]] = None):
        self.path = Path(path) if str(path) != ":memory:" else Path(":memory:")
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.migrations: list[Migration] = list(migrations)
        self.lock = threading.RLock()
        self._depth = 0
        self._sp = 0
        self._closed = False
        self._settings_ready = False
        sync = str(synchronous).upper()
        if sync not in _SYNC:
            raise ValueError(f"synchronous must be one of {sorted(_SYNC)}")
        mode = (journal_mode or ("WAL" if wal else "")).upper()
        if mode and mode not in _JOURNAL:
            raise ValueError(f"journal_mode must be one of {sorted(_JOURNAL)}")
        timeout_ms = max(0, int(busy_timeout_ms))
        self.conn = sqlite3.connect(str(path), timeout=timeout_ms / 1000.0, check_same_thread=check_same_thread, isolation_level=None)
        try:
            self.conn.row_factory = sqlite3.Row
            self.conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
            if mode and str(path) != ":memory:":
                self._set_journal_mode(mode, timeout_ms)
            self.conn.execute(f"PRAGMA synchronous = {sync}")
            self.conn.execute(f"PRAGMA foreign_keys = {'ON' if foreign_keys else 'OFF'}")
            if on_open is not None:
                on_open(self.conn)
            self.migrate()
        except BaseException:
            self.conn.close()
            raise

    def _set_journal_mode(self, mode: str, timeout_ms: int) -> None:
        """Switch the journal mode, retrying while another connection holds the file: SQLite does not run the busy
        handler for this pragma, so two processes opening a fresh database together got "database is locked"."""
        deadline = time.monotonic() + max(1.0, timeout_ms / 1000.0)
        delay = 0.01
        while True:
            try:
                row = self.conn.execute("PRAGMA journal_mode").fetchone()
                if row and str(row[0]).upper() == mode:
                    return
                self.conn.execute(f"PRAGMA journal_mode = {mode}")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() and "busy" not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(0.2, delay * 2)

    # ------------------------------------------------------------ context manager
    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def closed(self) -> bool:
        return self._closed

    # ------------------------------------------------------------ schema
    @property
    def schema_version(self) -> int:
        """The highest migration applied (0 for a fresh file)."""
        with self.lock:
            return self._current_version()

    def _current_version(self) -> int:
        has = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'").fetchone()
        if not has:
            return 0
        row = self.conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        return int(row["v"] or 0)

    def migrate(self) -> int:
        """Apply the migrations after the stored version, each in its own ``BEGIN IMMEDIATE`` transaction together
        with its ``schema_version`` row; returns the version reached. Safe to call again and safe when two
        processes start together (the version is re-read inside the transaction). Before one that rewrites or deletes,
        the database is kept beside it once (:func:`keep_before`)."""
        with self.lock:
            self.conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL, applied_at TEXT)")
            columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(schema_version)")}
            current = self._current_version()
            if current > len(self.migrations):
                log.warning("%s is at schema version %s but this build only knows %s migrations", self.path, current, len(self.migrations))
            if current and str(self.path) != ":memory:" and any(rewrites(step) for step in self.migrations[current:]):
                keep_before(self.path, current)
            for index, step in enumerate(self.migrations, start=1):
                if index <= current:
                    continue
                with self.tx():
                    if self._current_version() >= index:     # another process got there first
                        continue
                    if callable(step):
                        step(self.conn)
                    else:
                        for statement in split_statements(step):
                            self.conn.execute(statement)
                    if "applied_at" in columns:
                        self.conn.execute("INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                                          (index, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
                    else:
                        self.conn.execute("INSERT INTO schema_version(version) VALUES (?)", (index,))
            return self._current_version()

    # ------------------------------------------------------------ queries
    def query(self, sql: str, params: Union[Sequence[Any], Mapping[str, Any]] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: Union[Sequence[Any], Mapping[str, Any]] = ()) -> Optional[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    def scalar(self, sql: str, params: Union[Sequence[Any], Mapping[str, Any]] = (), default: Any = None) -> Any:
        """The first column of the first row (``default`` when there is no row or it is NULL)."""
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
        return default if row is None or row[0] is None else row[0]

    def execute(self, sql: str, params: Union[Sequence[Any], Mapping[str, Any]] = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    def executemany(self, sql: str, seq: Iterable[Union[Sequence[Any], Mapping[str, Any]]]) -> sqlite3.Cursor:
        """All rows or none: runs inside :meth:`tx` (a savepoint when already in a transaction)."""
        with self.tx():
            return self.conn.executemany(sql, seq)

    def script(self, sql: str) -> None:
        """Run a multi-statement script statement by statement inside one transaction (never ``executescript``)."""
        with self.tx():
            for statement in split_statements(sql):
                self.conn.execute(statement)

    def insert(self, table: str, values: Mapping[str, Any], *, on_conflict: Optional[str] = None) -> int:
        """``INSERT INTO table(cols) VALUES (...)`` from a dict; returns ``lastrowid``. Table and column names are
        checked as identifiers. ``on_conflict`` is ``"replace"`` or ``"ignore"`` (``INSERT OR ...``)."""
        if not values:
            raise ValueError("insert needs at least one column")
        verb = "INSERT"
        if on_conflict:
            if on_conflict.lower() not in ("replace", "ignore"):
                raise ValueError("on_conflict must be 'replace' or 'ignore'")
            verb = f"INSERT OR {on_conflict.upper()}"
        cols = [_ident(c) for c in values]
        sql = f"{verb} INTO {_ident(table)}({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
        with self.lock:
            return int(self.conn.execute(sql, [values[c] for c in values]).lastrowid or 0)

    # ------------------------------------------------------------ transactions
    @contextmanager
    def tx(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        """``with db.tx() as conn:`` an atomic block, re-entrant.

        The outermost call runs ``BEGIN IMMEDIATE`` (``BEGIN`` with ``immediate=False``) and ``COMMIT``; an exception
        rolls back and propagates. A nested call inside the same thread joins it through a ``SAVEPOINT``. If
        ``BEGIN`` itself fails (for example ``database is locked`` past the busy timeout) the lock is released
        before the error propagates, so other threads keep working.
        """
        self.lock.acquire()
        try:
            outermost = self._depth == 0
            if outermost:
                self.conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                savepoint = None
            else:
                self._sp += 1
                savepoint = f"hl_sp_{self._sp}"
                self.conn.execute(f"SAVEPOINT {savepoint}")
            self._depth += 1
        except BaseException:
            self.lock.release()
            raise
        try:
            try:
                yield self.conn
            except BaseException:
                try:
                    if savepoint is None:
                        self.conn.execute("ROLLBACK")
                    else:
                        self.conn.execute(f"ROLLBACK TO {savepoint}")
                        self.conn.execute(f"RELEASE {savepoint}")
                except sqlite3.Error:
                    log.exception("rollback failed")
                raise
            else:
                try:
                    self.conn.execute("COMMIT" if savepoint is None else f"RELEASE {savepoint}")
                except BaseException:
                    if savepoint is None:
                        try:
                            self.conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                    raise
        finally:
            self._depth -= 1
            self.lock.release()

    #: the name the 16 old copies used (``with db.transaction():``)
    def transaction(self) -> Any:
        return self.tx()

    @property
    def in_transaction(self) -> bool:
        return self._depth > 0

    # ------------------------------------------------------------ settings
    def _ensure_settings(self) -> None:
        if not self._settings_ready:
            with self.lock:
                self.conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            self._settings_ready = True

    def get_setting(self, key: str, default: Any = None) -> Any:
        """The setting ``key`` (JSON decoded). A value stored as plain text by an older copy of this class that is
        not valid JSON comes back as that text."""
        self._ensure_settings()
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        if row is None:
            return default
        raw = row["value"]
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return raw

    def set_setting(self, key: str, value: Any) -> None:
        self._ensure_settings()
        self.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, dumps(value)))

    def delete_setting(self, key: str) -> None:
        self._ensure_settings()
        self.execute("DELETE FROM settings WHERE key = ?", (key,))

    # ------------------------------------------------------------ backup / close
    def backup_to(self, dest: Union[str, Path]) -> Path:
        """An online, consistent copy of the database at ``dest`` (the sqlite3 backup API; other processes and
        threads may keep using the file). Written to a temp file first and moved into place, so a failed backup
        never replaces a good one. Returns the destination path."""
        target = Path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = tmp_path_for(target)
        try:
            out = sqlite3.connect(str(tmp), isolation_level=None)
            try:
                with self.lock:
                    self.conn.backup(out)
            finally:
                out.close()
            replace_with_retry(tmp, target)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        return target

    def close(self) -> None:
        """``wal_checkpoint(TRUNCATE)`` then close. Calling it twice is harmless."""
        with self.lock:
            if self._closed:
                return
            self._closed = True
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self.conn.close()
