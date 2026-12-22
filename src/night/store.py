"""What the night turn remembers: marks, nights, pieces, lessons and offers. One SQLite file, one folder per piece."""
from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS marks(id TEXT PRIMARY KEY, owner TEXT, state TEXT, created REAL, doc TEXT);
CREATE TABLE IF NOT EXISTS nights(owner TEXT, day TEXT, state TEXT, updated REAL, doc TEXT, PRIMARY KEY(owner, day));
CREATE TABLE IF NOT EXISTS pieces(id TEXT PRIMARY KEY, owner TEXT, day TEXT, state TEXT, created REAL, doc TEXT);
CREATE TABLE IF NOT EXISTS lessons(id TEXT PRIMARY KEY, owner TEXT, verdict TEXT, key TEXT, created REAL, doc TEXT);
CREATE TABLE IF NOT EXISTS offers(id TEXT PRIMARY KEY, owner TEXT, day TEXT, type TEXT, state TEXT, created REAL, doc TEXT);
CREATE INDEX IF NOT EXISTS pieces_day ON pieces(owner, day);
CREATE INDEX IF NOT EXISTS lessons_owner ON lessons(owner, created);
"""

#: Pieces nobody decided are put away after this many days; their files stay until then.
KEEP_DAYS = 60


def root() -> str:
    from src.constants import DATA_DIR
    return os.path.join(DATA_DIR, "night_shift")


def owner_key(owner: Optional[str]) -> str:
    return str(owner or "")


@contextlib.contextmanager
def _db():
    os.makedirs(root(), exist_ok=True)
    db = sqlite3.connect(os.path.join(root(), "night.db"), timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.executescript(_SCHEMA)
        yield db
        db.commit()
    finally:
        db.close()


def new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:12]


def _dump(doc: Dict[str, Any]) -> str:
    return json.dumps(doc, ensure_ascii=False, default=str)


# -- marks: "do this tonight" --------------------------------------------------

def add_mark(owner: Optional[str], *, title: str, ask: str = "", ref: Optional[Dict[str, Any]] = None,
             source: str = "chat", when: str = "tonight", brief: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Queue something for tonight. The same thing asked again updates the waiting mark instead of adding another."""
    title = re.sub(r"\s+", " ", str(title or "")).strip()[:200]
    ask = str(ask or "").strip()[:4000]
    ref = {k: v for k, v in (ref or {}).items() if v not in (None, "")}
    if not title and not ask and not ref:
        raise ValueError("say what to do tonight: a title, an instruction or the thing itself")
    same = _ref_key(ref)
    for mark in marks(owner, state="queued"):
        if (same and _ref_key(mark.get("ref") or {}) == same) or (not same and mark.get("ask") == ask and mark.get("title") == title):
            mark.update({"title": title or mark["title"], "when": when,
                         "brief": brief or (mark.get("brief") if ask in ("", mark.get("ask")) else None),     # what is asked now, and not what was asked before
                         "ask": ask or ("" if brief else mark.get("ask", ""))})
            return _put_mark(mark)
    return _put_mark({"id": new_id("m_"), "owner": owner_key(owner), "state": "queued", "created": time.time(),
                      "title": title or ask[:80], "ask": ask, "ref": ref, "source": source, "when": when,
                      "brief": brief or None})


def _ref_key(ref: Dict[str, Any]) -> str:
    for field in ("uri", "document_id", "note_id", "assignment_id", "session_id"):
        if ref.get(field):
            return f"{field}:{ref[field]}"
    return ""


def _put_mark(mark: Dict[str, Any]) -> Dict[str, Any]:
    with _db() as db:
        db.execute("INSERT OR REPLACE INTO marks VALUES(?,?,?,?,?)",
                   (mark["id"], mark["owner"], mark["state"], mark["created"], _dump(mark)))
    return mark


def marks(owner: Optional[str], *, state: str = "") -> List[Dict[str, Any]]:
    sql, args = "SELECT doc FROM marks WHERE owner=?", [owner_key(owner)]
    if state:
        sql, args = sql + " AND state=?", [*args, state]
    with _db() as db:
        return [json.loads(r["doc"]) for r in db.execute(sql + " ORDER BY created", args)]


def mark(owner: Optional[str], mark_id: str) -> Optional[Dict[str, Any]]:
    with _db() as db:
        row = db.execute("SELECT doc FROM marks WHERE id=? AND owner=?", (mark_id, owner_key(owner))).fetchone()
    return json.loads(row["doc"]) if row else None


def set_mark(owner: Optional[str], mark_id: str, state: str, **fields: Any) -> Optional[Dict[str, Any]]:
    found = mark(owner, mark_id)
    if found is None:
        return None
    found.update({"state": state, **fields})
    return _put_mark(found)


# -- nights --------------------------------------------------------------------

def night(owner: Optional[str], day: str) -> Optional[Dict[str, Any]]:
    with _db() as db:
        row = db.execute("SELECT doc FROM nights WHERE owner=? AND day=?", (owner_key(owner), day)).fetchone()
    return json.loads(row["doc"]) if row else None


def save_night(doc: Dict[str, Any]) -> Dict[str, Any]:
    doc["updated"] = time.time()
    with _db() as db:
        db.execute("INSERT OR REPLACE INTO nights VALUES(?,?,?,?,?)",
                   (owner_key(doc.get("owner")), doc["day"], doc["state"], doc["updated"], _dump(doc)))
    return doc


def nights(owner: Optional[str], limit: int = 14) -> List[Dict[str, Any]]:
    with _db() as db:
        rows = db.execute("SELECT doc FROM nights WHERE owner=? ORDER BY COALESCE(json_extract(doc, '$.started'), updated) DESC LIMIT ?",
                          (owner_key(owner), max(1, int(limit)))).fetchall()
    return [json.loads(r["doc"]) for r in rows]


# -- pieces --------------------------------------------------------------------

def save_piece(doc: Dict[str, Any]) -> Dict[str, Any]:
    with _db() as db:
        db.execute("INSERT OR REPLACE INTO pieces VALUES(?,?,?,?,?,?)",
                   (doc["id"], owner_key(doc.get("owner")), doc["day"], doc["state"], doc["created"], _dump(doc)))
    return doc


def piece(owner: Optional[str], piece_id: str) -> Optional[Dict[str, Any]]:
    with _db() as db:
        row = db.execute("SELECT doc FROM pieces WHERE id=? AND owner=?", (piece_id, owner_key(owner))).fetchone()
    return json.loads(row["doc"]) if row else None


def pieces(owner: Optional[str], *, day: str = "", states: Iterable[str] = (), limit: int = 60) -> List[Dict[str, Any]]:
    sql, args = "SELECT doc FROM pieces WHERE owner=?", [owner_key(owner)]
    if day:
        sql, args = sql + " AND day=?", [*args, day]
    states = tuple(states)
    if states:
        sql, args = sql + f" AND state IN ({','.join('?' * len(states))})", [*args, *states]
    with _db() as db:
        rows = db.execute(sql + " ORDER BY created DESC LIMIT ?", [*args, max(1, int(limit))]).fetchall()
    return [json.loads(r["doc"]) for r in rows]


def folder(piece_id: str) -> str:
    if not re.fullmatch(r"p_[0-9a-f]{12}", piece_id or ""):
        raise ValueError("unknown piece")
    path = os.path.join(root(), "pieces", piece_id)
    os.makedirs(path, exist_ok=True)
    return path


def write_file(piece_id: str, name: str, text: str) -> str:
    path = os.path.join(folder(piece_id), os.path.basename(name))
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    return path


def read_file(piece_id: str, name: str) -> Optional[str]:
    try:
        with open(os.path.join(folder(piece_id), os.path.basename(name)), encoding="utf-8", newline="") as fh:
            return fh.read()
    except OSError:
        return None


# -- lessons -------------------------------------------------------------------

def add_lesson(owner: Optional[str], *, verdict: str, key: str, title: str, about: str = "", why: str = "",
               source: str = "", kind: str = "", piece_id: str = "") -> Dict[str, Any]:
    doc = {"id": new_id("l_"), "owner": owner_key(owner), "verdict": verdict, "key": key, "created": time.time(),
           "title": title[:200], "about": about[:600], "why": str(why or "").strip()[:400], "source": source,
           "kind": kind, "piece_id": piece_id}
    with _db() as db:
        db.execute("INSERT INTO lessons VALUES(?,?,?,?,?,?)",
                   (doc["id"], doc["owner"], verdict, key, doc["created"], _dump(doc)))
    return doc


def lessons(owner: Optional[str], *, days: int = 90, limit: int = 200) -> List[Dict[str, Any]]:
    with _db() as db:
        rows = db.execute("SELECT doc FROM lessons WHERE owner=? AND created>? ORDER BY created DESC LIMIT ?",
                          (owner_key(owner), time.time() - days * 86400, limit)).fetchall()
    return [json.loads(r["doc"]) for r in rows]


def forget_lesson(owner: Optional[str], *, piece_id: str) -> int:
    """Taking a decision back takes its lesson back too."""
    with _db() as db:
        rows = db.execute("SELECT id, doc FROM lessons WHERE owner=?", (owner_key(owner),)).fetchall()
        gone = [r["id"] for r in rows if json.loads(r["doc"]).get("piece_id") == piece_id]
        db.executemany("DELETE FROM lessons WHERE id=?", [(i,) for i in gone])
    return len(gone)


# -- offers --------------------------------------------------------------------

def save_offer(doc: Dict[str, Any]) -> Dict[str, Any]:
    with _db() as db:
        db.execute("INSERT OR REPLACE INTO offers VALUES(?,?,?,?,?,?,?)",
                   (doc["id"], owner_key(doc.get("owner")), doc["day"], doc["type"], doc["state"], doc["created"], _dump(doc)))
    return doc


def offers(owner: Optional[str], *, day: str = "", limit: int = 100) -> List[Dict[str, Any]]:
    sql, args = "SELECT doc FROM offers WHERE owner=?", [owner_key(owner)]
    if day:
        sql, args = sql + " AND day=?", [*args, day]
    with _db() as db:
        return [json.loads(r["doc"]) for r in db.execute(sql + " ORDER BY created DESC LIMIT ?", [*args, limit])]


def offer(owner: Optional[str], offer_id: str) -> Optional[Dict[str, Any]]:
    with _db() as db:
        row = db.execute("SELECT doc FROM offers WHERE id=? AND owner=?", (offer_id, owner_key(owner))).fetchone()
    return json.loads(row["doc"]) if row else None
