"""Where procedures live: their versions, the solved cases they come from and their runs (DATA_DIR/procedures.sqlite3).

A version is never rewritten: an edit or a correction adds one, and going back is choosing an earlier one. A case is one
solved request with the raw arguments and answers of its tools; it is what a version is tested against.
"""
from __future__ import annotations

import json
import sqlite3
import statistics
import time
import uuid
import zlib
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Set

from src import constants
from src.procedures.program import ORIGINS, STATUSES, ProcedureError, fold, normalise
from core import quick_sqlite

LOOSE_CASES = 1000
CASES_KEPT = 12
RUNS_KEPT = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS procedures (id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
    origin TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL, meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS procedures_owner ON procedures(owner, status);
CREATE TABLE IF NOT EXISTS versions (procedure_id TEXT NOT NULL, version INTEGER NOT NULL, doc TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    made_by TEXT NOT NULL DEFAULT '', tested TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, PRIMARY KEY (procedure_id, version));
CREATE TABLE IF NOT EXISTS cases (id TEXT PRIMARY KEY, owner TEXT NOT NULL, procedure_id TEXT NOT NULL DEFAULT '', request TEXT NOT NULL,
    signature TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', at REAL NOT NULL, doc BLOB NOT NULL, session_id TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS cases_loose ON cases(owner, procedure_id, signature, at);
CREATE UNIQUE INDEX IF NOT EXISTS cases_source ON cases(owner, source) WHERE source != '';
CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, owner TEXT NOT NULL, procedure_id TEXT NOT NULL, version INTEGER NOT NULL, mode TEXT NOT NULL,
    state TEXT NOT NULL, trigger TEXT NOT NULL DEFAULT '', model_tokens INTEGER NOT NULL DEFAULT 0, seconds REAL NOT NULL DEFAULT 0,
    started_at REAL NOT NULL, doc BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS runs_of ON runs(procedure_id, started_at);
"""


_READY: Set[str] = set()


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    path = Path(constants.DATA_DIR) / "procedures.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        quick_sqlite.tune(db, path)
        if str(path) not in _READY or db.execute("PRAGMA schema_version").fetchone()[0] == 0:
            db.executescript(_SCHEMA)
            if "session_id" not in {r["name"] for r in db.execute("PRAGMA table_info(cases)")}:
                db.execute("ALTER TABLE cases ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
                for r in db.execute("SELECT id, doc FROM cases").fetchall():
                    db.execute("UPDATE cases SET session_id = ? WHERE id = ?", (str(_unpack(r["doc"]).get("session_id") or ""), r["id"]))
            _READY.add(str(path))
        yield db


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _pack(value: Any) -> bytes:
    return zlib.compress(_dump(value).encode(), 6)


def _unpack(blob: bytes) -> Any:
    return json.loads(zlib.decompress(blob))


# ── procedures and versions ──────────────────────────────────────────────

def _row(db: sqlite3.Connection, owner: str, ref: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM procedures WHERE id = ? AND owner = ?", (ref, owner)).fetchone()
    if row is None:
        wanted = fold(ref)
        rows = [r for r in db.execute("SELECT * FROM procedures WHERE owner = ? ORDER BY status, updated_at DESC", (owner,)) if fold(r["name"]) == wanted]
        row = rows[0] if rows else None
    if row is None:
        raise ProcedureError(f"There is no procedure '{ref}'", "procedures.not_found")
    return row


def _view(db: sqlite3.Connection, row: sqlite3.Row, version: Optional[int] = None) -> Dict[str, Any]:
    number = int(version or row["version"])
    v = db.execute("SELECT * FROM versions WHERE procedure_id = ? AND version = ?", (row["id"], number)).fetchone()
    if v is None:
        raise ProcedureError(f"'{row['name']}' has no version {number}", "procedures.not_found")
    return {"id": row["id"], "status": row["status"], "origin": row["origin"], "source_ref": row["source_ref"], "version": number,
            "current_version": row["version"], "created_at": row["created_at"], "updated_at": row["updated_at"], **json.loads(v["doc"]),
            "note": v["note"], "made_by": v["made_by"], "tested": json.loads(v["tested"]), "meta": json.loads(row["meta"])}


def create(owner: str, doc: Mapping[str, Any], *, origin: str, source_ref: str = "", status: str = "draft", note: str = "",
           made_by: str = "", tested: Optional[Mapping[str, Any]] = None, meta: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    if status not in STATUSES:
        raise ProcedureError(f"status is one of {', '.join(STATUSES)}")
    if origin not in ORIGINS:
        raise ProcedureError(f"origin is one of {', '.join(ORIGINS)}")
    body, now, pid = normalise(doc), time.time(), "proc_" + uuid.uuid4().hex[:12]
    with _db() as db:
        taken = {fold(r["name"]) for r in db.execute("SELECT name FROM procedures WHERE owner = ?", (owner,))}
        base, n = body["name"], 2
        while fold(body["name"]) in taken:
            body["name"], n = f"{base} ({n})", n + 1
        db.execute("INSERT INTO procedures VALUES (?,?,?,?,?,?,?,?,?,?)", (pid, owner, body["name"], status, origin, source_ref, 1, _dump(meta or {}), now, now))
        db.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?)", (pid, 1, _dump(body), note, made_by, _dump(tested or {}), now))
        return _view(db, _row(db, owner, pid))


def get(owner: str, ref: str, version: Optional[int] = None) -> Dict[str, Any]:
    with _db() as db:
        return _view(db, _row(db, owner, ref), version)


def add_version(owner: str, ref: str, doc: Mapping[str, Any], *, note: str = "", made_by: str = "", tested: Optional[Mapping[str, Any]] = None,
                activate: bool = True) -> Dict[str, Any]:
    """A new version. `activate=False` keeps it as a proposal: it is listed, and used only when somebody chooses it."""
    body, now = normalise(doc), time.time()
    with _db() as db:
        row = _row(db, owner, ref)
        number = 1 + db.execute("SELECT MAX(version) FROM versions WHERE procedure_id = ?", (row["id"],)).fetchone()[0]
        db.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?)", (row["id"], number, _dump(body), note, made_by, _dump(tested or {}), now))
        if activate:
            db.execute("UPDATE procedures SET version = ?, name = ?, updated_at = ? WHERE id = ?", (number, body["name"], now, row["id"]))
        return _view(db, _row(db, owner, row["id"]), number)


def use_version(owner: str, ref: str, version: int) -> Dict[str, Any]:
    with _db() as db:
        row = _row(db, owner, ref)
        chosen = _view(db, row, int(version))
        db.execute("UPDATE procedures SET version = ?, name = ?, updated_at = ? WHERE id = ?", (int(version), chosen["name"], time.time(), row["id"]))
        return _view(db, _row(db, owner, row["id"]))


def set_status(owner: str, ref: str, status: str) -> Dict[str, Any]:
    if status not in STATUSES:
        raise ProcedureError(f"status is one of {', '.join(STATUSES)}")
    with _db() as db:
        row = _row(db, owner, ref)
        db.execute("UPDATE procedures SET status = ?, updated_at = ? WHERE id = ?", (status, time.time(), row["id"]))
        return _view(db, _row(db, owner, row["id"]))


def set_meta(owner: str, ref: str, **changes: Any) -> None:
    with _db() as db:
        row = _row(db, owner, ref)
        meta = {k: v for k, v in {**json.loads(row["meta"]), **changes}.items() if v is not None}
        db.execute("UPDATE procedures SET meta = ? WHERE id = ?", (_dump(meta), row["id"]))


def versions(owner: str, ref: str) -> List[Dict[str, Any]]:
    with _db() as db:
        row = _row(db, owner, ref)
        rows = db.execute("SELECT * FROM versions WHERE procedure_id = ? ORDER BY version DESC", (row["id"],)).fetchall()
        return [{"version": v["version"], "note": v["note"], "made_by": v["made_by"], "created_at": v["created_at"],
                 "tested": json.loads(v["tested"]), "current": v["version"] == row["version"]} for v in rows]


def delete(owner: str, ref: str) -> Dict[str, Any]:
    with _db() as db:
        row = _row(db, owner, ref)
        for table in ("versions", "runs"):
            db.execute(f"DELETE FROM {table} WHERE procedure_id = ?", (row["id"],))
        db.execute("DELETE FROM cases WHERE procedure_id = ?", (row["id"],))
        db.execute("DELETE FROM procedures WHERE id = ?", (row["id"],))
        return {"deleted": row["id"], "name": row["name"]}


def every(owner: str, *, status: str = "") -> List[Dict[str, Any]]:
    """The current version of every procedure, the last changed first."""
    with _db() as db:
        rows = db.execute("SELECT * FROM procedures WHERE owner = ?" + (" AND status = ?" if status else "") + " ORDER BY updated_at DESC",
                          (owner, status) if status else (owner,)).fetchall()
        return [_view(db, r) for r in rows]


def numbers(owner: str, pid: str) -> Dict[str, Any]:
    """How often it ran and what that saved, against the median of the cases it was learned from."""
    with _db() as db:
        rows = db.execute("SELECT state, model_tokens, seconds, started_at FROM runs WHERE owner = ? AND procedure_id = ? AND mode = 'run'", (owner, pid)).fetchall()
        meta = json.loads(db.execute("SELECT meta FROM procedures WHERE id = ?", (pid,)).fetchone()["meta"])
    solved = [r for r in rows if r["state"] == "done"]
    free = [r for r in solved if not r["model_tokens"]]
    tokens, seconds = int(meta.get("model_tokens") or 0), float(meta.get("model_seconds") or 0)
    return {"runs": len(rows), "without_model": len(free), "failed": sum(r["state"] == "failed" for r in rows),
            "last_run_at": max((r["started_at"] for r in rows), default=None), "seconds": round(statistics.median(r["seconds"] for r in solved), 2) if solved else None,
            "model_seconds": seconds or None, "tokens_each": tokens or None,
            "tokens_saved": max(0, tokens * len(solved) - sum(r["model_tokens"] for r in rows))}


# ── cases ────────────────────────────────────────────────────────────────

def add_case(owner: str, case: Mapping[str, Any], signature: str, *, procedure_id: str = "", source: str = "") -> str:
    cid = str(case.get("id") or "case_" + uuid.uuid4().hex[:12])
    with _db() as db:
        db.execute("INSERT OR IGNORE INTO cases VALUES (?,?,?,?,?,?,?,?,?)",
                   (cid, owner, procedure_id, str(case.get("request") or "")[:4000], signature, source, float(case.get("at") or time.time()), _pack({**case, "id": cid}),
                    str(case.get("session_id") or "")))
        keep, args = (CASES_KEPT, (owner, procedure_id)) if procedure_id else (LOOSE_CASES, (owner, ""))
        db.execute("DELETE FROM cases WHERE id IN (SELECT id FROM cases WHERE owner = ? AND procedure_id = ? ORDER BY at DESC LIMIT -1 OFFSET ?)", (*args, keep))
    return cid


def cases(owner: str, *, procedure_id: str = "", signature: str = "", ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Cases in full, oldest first. Without ids: the loose ones, or those of a procedure."""
    with _db() as db:
        if ids is not None:
            rows = [db.execute("SELECT doc FROM cases WHERE owner = ? AND id = ?", (owner, i)).fetchone() for i in ids]
            missing = [i for i, r in zip(ids, rows) if r is None]
            if missing:
                raise ProcedureError(f"There is no case {', '.join(missing)}", "procedures.not_found")
        else:
            rows = db.execute("SELECT doc FROM cases WHERE owner = ? AND procedure_id = ?" + (" AND signature = ?" if signature else "") + " ORDER BY at",
                              (owner, procedure_id, signature) if signature else (owner, procedure_id)).fetchall()
        return [_unpack(r["doc"]) for r in rows]


def loose_signatures(owner: str) -> Dict[str, List[Dict[str, Any]]]:
    """Signature -> its loose cases (id, request, at), to see what repeats without reading them whole."""
    out: Dict[str, List[Dict[str, Any]]] = {}
    with _db() as db:
        for r in db.execute("SELECT id, request, signature, at FROM cases WHERE owner = ? AND procedure_id = '' ORDER BY at", (owner,)):
            out.setdefault(r["signature"], []).append({"id": r["id"], "request": r["request"], "at": r["at"]})
    return out


def keep_case(owner: str, pid: str, case: Mapping[str, Any]) -> None:
    """The case as one this procedure is tested against, with the inputs it stands for."""
    cid = str(case.get("id") or "case_" + uuid.uuid4().hex[:12])
    from src.procedures.trace import signature, useful
    with _db() as db:
        old = db.execute("SELECT source FROM cases WHERE id = ?", (cid,)).fetchone()
        db.execute("INSERT OR REPLACE INTO cases VALUES (?,?,?,?,?,?,?,?,?)",
                   (cid, owner, pid, str(case.get("request") or "")[:4000], signature(useful(case)), old["source"] if old else "", float(case.get("at") or time.time()),
                    _pack({**case, "id": cid}), str(case.get("session_id") or "")))
        db.execute("DELETE FROM cases WHERE id IN (SELECT id FROM cases WHERE procedure_id = ? ORDER BY at DESC LIMIT -1 OFFSET ?)", (pid, CASES_KEPT))


def drop_last_case(owner: str, session_id: str) -> None:
    """The last loose case of a conversation whose user has just said it was wrong."""
    with _db() as db:
        db.execute("DELETE FROM cases WHERE id = (SELECT id FROM cases WHERE owner = ? AND procedure_id = '' AND session_id = ? ORDER BY at DESC LIMIT 1)", (owner, session_id))


def forget_session(session_id: str = "") -> None:
    """A deleted conversation takes its loose cases and its waiting runs along (without id: every conversation was deleted)."""
    with _db() as db:
        db.execute("DELETE FROM cases WHERE procedure_id = ''" + (" AND session_id = ?" if session_id else ""), (session_id,) if session_id else ())
        for row in db.execute("SELECT id, doc FROM runs WHERE state = 'paused'").fetchall():
            run = _unpack(row["doc"])
            if run.get("session_id") and session_id in ("", run["session_id"]):
                db.execute("UPDATE runs SET state = 'cancelled', doc = ? WHERE id = ?", (_pack({**run, "state": "cancelled"}), row["id"]))


def has_source(owner: str, source: str) -> bool:
    with _db() as db:
        return db.execute("SELECT 1 FROM cases WHERE owner = ? AND source = ?", (owner, source)).fetchone() is not None


# ── runs ─────────────────────────────────────────────────────────────────

def save_run(owner: str, run: Mapping[str, Any]) -> None:
    with _db() as db:
        db.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (run["run_id"], owner, run["procedure"], int(run["version"]), run["mode"], run["state"], str(run.get("trigger") or ""),
                    int(run.get("model_tokens") or 0), float(run.get("seconds") or 0), float(run["started_at"]), _pack(run)))
        db.execute("DELETE FROM runs WHERE id IN (SELECT id FROM runs WHERE procedure_id = ? ORDER BY started_at DESC LIMIT -1 OFFSET ?)", (run["procedure"], RUNS_KEPT))


def get_run(owner: str, run_id: str) -> Dict[str, Any]:
    with _db() as db:
        row = db.execute("SELECT doc FROM runs WHERE id = ? AND owner = ?", (run_id, owner)).fetchone()
    if row is None:
        raise ProcedureError(f"There is no run '{run_id}'", "procedures.not_found")
    return _unpack(row["doc"])


def runs(owner: str, pid: str, limit: int = 30) -> List[Dict[str, Any]]:
    with _db() as db:
        rows = db.execute("SELECT id, version, mode, state, trigger, model_tokens, seconds, started_at FROM runs WHERE owner = ? AND procedure_id = ? "
                          "ORDER BY started_at DESC LIMIT ?", (owner, pid, max(1, min(RUNS_KEPT, int(limit))))).fetchall()
    return [{"run_id": r["id"], **{k: r[k] for k in ("version", "mode", "state", "trigger", "model_tokens", "seconds", "started_at")}} for r in rows]


def last_run(owner: str, session_id: str) -> Optional[Dict[str, Any]]:
    """The last run of a conversation, among the recent ones."""
    with _db() as db:
        rows = db.execute("SELECT doc FROM runs WHERE owner = ? AND mode = 'run' ORDER BY started_at DESC LIMIT 30", (owner,)).fetchall()
    return next((run for run in (_unpack(r["doc"]) for r in rows) if run.get("session_id") == session_id), None)


def waiting_run(owner: str, *, approval_id: str = "", session_id: str = "") -> Optional[Dict[str, Any]]:
    """The paused run an approval, or an answer in this conversation, belongs to."""
    with _db() as db:
        rows = db.execute("SELECT doc FROM runs WHERE owner = ? AND state = 'paused' ORDER BY started_at DESC LIMIT 40", (owner,)).fetchall()
    for run in (_unpack(r["doc"]) for r in rows):
        if (approval_id and run.get("approval_id") == approval_id) or (session_id and not approval_id and not run.get("approval_id") and run.get("session_id") == session_id):
            return run
    return None
