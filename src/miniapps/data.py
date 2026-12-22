"""src/miniapps/data.py -- what a mini app keeps: named lists of items and single values, in the app's own database.

Everything lives in the `panel.db` of the app's folder (DATA_DIR/panels/<id>/), in two tables of plain JSON:

    miniapp_items(list, id, v, seq, updated)    one row per item; a single value is an item of the list ''
    miniapp_log(seq, ts, who, list, id, before, after)   every change, so the data can be read as it was on any day

`seq` grows with every change: a page asks for what came after the last one it saw, sends its own changes as
operations (`put` the whole item, `set` some fields, `del`), and two devices working at once keep both changes.
The code of the app never touches this file; an app that no longer opens still has all its data here.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from src import panels

SCHEMA = """
CREATE TABLE IF NOT EXISTS miniapp_items (list TEXT NOT NULL, id TEXT NOT NULL, v TEXT, seq INTEGER NOT NULL, updated TEXT, PRIMARY KEY (list, id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS miniapp_items_seq ON miniapp_items(seq);
CREATE TABLE IF NOT EXISTS miniapp_log (seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, who TEXT NOT NULL, list TEXT NOT NULL, id TEXT NOT NULL, before TEXT, after TEXT);
CREATE INDEX IF NOT EXISTS miniapp_log_ts ON miniapp_log(ts);
"""
MAX_ITEM = 400_000
MAX_OPS = 5_000
KEEP_LOG = 50_000
CACHED = ("things:",)          # answers of other apps an app keeps to open at once: not the person's data
_locks: Dict[str, threading.RLock] = {}
_guard = threading.Lock()


def _err(detail: str, cls: str = "miniapp.bad_data") -> panels.PanelError:
    return panels.PanelError(detail, cls)


def path(app_id: str) -> Path:
    return panels._existing(app_id) / "panel.db"  # noqa: SLF001 - the panel's own database


@contextmanager
def _open(app_id: str, write: bool = False) -> Iterator[sqlite3.Connection]:
    with _guard:
        lock = _locks.setdefault(app_id, threading.RLock())
    with lock:
        con = sqlite3.connect(str(path(app_id)), timeout=15, isolation_level=None)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            if con.execute("SELECT 1 FROM sqlite_master WHERE name='miniapp_items'").fetchone() is None:
                con.executescript(SCHEMA)
            if write:
                con.execute("BEGIN IMMEDIATE")
            yield con
            if write:
                con.execute("COMMIT")
        except BaseException:
            if write and con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()


def _j(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _shape(rows: Iterable[Tuple[str, str, Optional[str]]], seq: int, *, since: int = 0) -> Dict[str, Any]:
    out: Dict[str, Any] = {"seq": seq, "lists": {}, "gone": {}, "values": {}, "changed": False}
    for name, key, v in rows:
        out["changed"] = True
        if name:
            if v is None:
                if since:
                    out["gone"].setdefault(name, []).append(key)
            else:
                out["lists"].setdefault(name, []).append(json.loads(v))
        elif v is not None:
            out["values"][key] = json.loads(v)
        elif since:
            out["values"][key] = None
    return out


def _seq(con: sqlite3.Connection) -> int:
    return int(con.execute("SELECT COALESCE(MAX(seq), 0) FROM miniapp_log").fetchone()[0])


def read(app_id: str, since: int = 0) -> Dict[str, Any]:
    """Everything, or what changed after `since`: `{seq, lists: {name: [items]}, gone: {name: [ids]}, values: {key: value}}`."""
    with _open(app_id) as con:
        rows = con.execute("SELECT list, id, v FROM miniapp_items WHERE seq > ? ORDER BY seq", (int(since or 0),)).fetchall()
        return _shape(rows, _seq(con), since=int(since or 0))


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def write(app_id: str, ops: List[Dict[str, Any]], *, who: str = "person") -> int:
    """Apply operations `{l, k, t: put|set|del, v}` in one transaction; the last `seq`."""
    if not isinstance(ops, list) or len(ops) > MAX_OPS:
        raise _err(f"`ops` must be a list of at most {MAX_OPS}")
    clean = []
    for op in ops:
        name, key, kind = str(op.get("l") or ""), str(op.get("k") if op.get("k") is not None else ""), op.get("t")
        if not key or kind not in ("put", "set", "del") or len(name) > 200 or len(key) > 400:
            raise _err(f"not an operation: {str(op)[:200]}")
        if name and kind != "del" and not isinstance(op.get("v"), dict):
            raise _err(f"an item of the list {name!r} must be an object")
        clean.append((name, key, kind, op.get("v")))
    now, ts, real = _stamp(), time.time(), False
    with _open(app_id, write=True) as con:
        for name, key, kind, value in clean:
            row = con.execute("SELECT v FROM miniapp_items WHERE list=? AND id=?", (name, key)).fetchone()
            before = row[0] if row else None
            if kind == "del":
                if before is None:
                    continue
                after = None
            elif kind == "set" and name:
                if before is None:          # it was removed meanwhile from another device: that wins
                    continue
                after = _j({**json.loads(before), **value, "id": key})
            else:
                after = _j({**value, "id": key} if name else value)
            if after == before:
                continue
            if after is not None and len(after) > MAX_ITEM:
                raise _err(f"one item takes more than {MAX_ITEM // 1000} KB", "miniapp.too_large")
            cached = not name and key.startswith(CACHED)
            real = real or not cached
            seq = con.execute("INSERT INTO miniapp_log (ts, who, list, id, before, after) VALUES (?,?,?,?,?,?)",
                              (ts, who[:60], name, key, None if cached else before, None if cached else after)).lastrowid
            con.execute("INSERT INTO miniapp_items (list, id, v, seq, updated) VALUES (?,?,?,?,?) "
                        "ON CONFLICT (list, id) DO UPDATE SET v=excluded.v, seq=excluded.seq, updated=excluded.updated", (name, key, after, seq, now))
        last = _seq(con)
        if last > KEEP_LOG and last % 500 < len(clean):
            con.execute("DELETE FROM miniapp_log WHERE seq <= ?", (last - KEEP_LOG,))
    if real:
        from . import store
        store.touched(app_id)
    return last


def at(app_id: str, ts: float) -> Dict[str, Any]:
    """The data as it was at an instant, walking the log back from today."""
    with _open(app_id) as con:
        rows = {(n, k): v for n, k, v in con.execute("SELECT list, id, v FROM miniapp_items")}
        for n, k, before in con.execute("SELECT list, id, before FROM miniapp_log WHERE ts > ? ORDER BY seq DESC", (float(ts),)):
            rows[(n, k)] = before
        return _shape(((n, k, v) for (n, k), v in rows.items() if v is not None), _seq(con))


def put_back(app_id: str, wanted: Dict[str, Any], *, who: str = "person") -> int:
    """Make the data equal to `wanted` (the shape `read` gives) with ordinary changes, so it can be undone in turn."""
    have, ops = read(app_id), []
    for name in {**have["lists"], **(wanted.get("lists") or {})}:
        old = {i["id"]: i for i in have["lists"].get(name, [])}
        new = {str(i.get("id") or n): i for n, i in enumerate((wanted.get("lists") or {}).get(name, [])) if isinstance(i, dict)}
        ops += [{"l": name, "k": k, "t": "del"} for k in old if k not in new]
        ops += [{"l": name, "k": k, "t": "put", "v": v} for k, v in new.items() if old.get(k) != v]
    values = wanted.get("values") or {}
    ops += [{"k": k, "t": "del"} for k in have["values"] if k not in values and not k.startswith(CACHED)]
    ops += [{"k": k, "t": "put", "v": v} for k, v in values.items() if have["values"].get(k) != v]
    last = have["seq"]
    for i in range(0, len(ops), MAX_OPS):
        last = write(app_id, ops[i:i + MAX_OPS], who=who)
    return last


def lists(app_id: str) -> List[Dict[str, Any]]:
    """`[{name, items, fields, updated}]`, for a person or a model that wants to know what there is."""
    with _open(app_id) as con:
        out = []
        for name, n, updated in con.execute("SELECT list, COUNT(*), MAX(updated) FROM miniapp_items WHERE v IS NOT NULL AND list <> '' GROUP BY list ORDER BY list").fetchall():
            fields: List[str] = []
            for (v,) in con.execute("SELECT v FROM miniapp_items WHERE list=? AND v IS NOT NULL ORDER BY seq DESC LIMIT 20", (name,)):
                fields += [f for f in json.loads(v) if f not in fields]
            out.append({"name": name, "items": n, "fields": fields, "updated": updated})
        return out


def history(app_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    with _open(app_id) as con:
        rows = con.execute("SELECT seq, ts, who, list, id, before, after FROM miniapp_log WHERE NOT (list='' AND (id LIKE 'things:%' OR id LIKE 'seed:%')) "
                           "ORDER BY seq DESC LIMIT ?", (max(1, min(int(limit or 200), 2000)),)).fetchall()
    return [{"seq": s, "at": t, "who": w, "list": n, "id": k, "before": json.loads(b) if b else None, "after": json.loads(a) if a else None}
            for s, t, w, n, k, b, a in rows]


def size(app_id: str) -> int:
    p = path(app_id)
    return sum(f.stat().st_size for f in (p, p.with_name(p.name + "-wal")) if f.is_file())
