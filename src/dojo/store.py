"""Owner-scoped Dojo records with serialised changes and reversible writes."""
from __future__ import annotations

from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from src.constants import DATA_DIR
from src.contracts.base import now_iso

from . import images


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


class Missing(ValueError):
    pass


class Conflict(ValueError):
    pass


def _create_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS entries (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, kind TEXT NOT NULL,
        parent TEXT NOT NULL, undo TEXT NOT NULL UNIQUE,
        data TEXT NOT NULL, created TEXT NOT NULL, removed INTEGER DEFAULT 0
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS dojo_owner_kind ON entries(owner, kind, removed)")


@contextmanager
def transaction():
    path = Path(DATA_DIR) / "dojo.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        _create_schema(db)
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    finally:
        db.close()


@contextmanager
def read_transaction():
    """Read one snapshot without initializing or locking the catalogue for writing."""
    path = Path(DATA_DIR) / "dojo.sqlite3"
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'entries'")
            if table.fetchone() is not None:
                yield db
                return
    # Reads before the first save see an empty catalogue without creating a file.
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        _create_schema(db)
        yield db


def exam_count(owner):
    with read_transaction() as db:
        return db.execute(
            "SELECT count(*) FROM entries WHERE owner = ? AND kind = 'exam' AND removed = 0", (owner,),
        ).fetchone()[0]


def _decode(row):
    return {**json.loads(row["data"]), "id": row["id"], "created_at": row["created"], "parent": row["parent"]}


def rows(db, owner, kind, *, parent=None):
    query = "SELECT * FROM entries WHERE owner = ? AND kind = ? AND removed = 0"
    args = [owner, kind]
    if parent is not None:
        query += " AND parent = ?"
        args.append(parent)
    return [_decode(row) for row in db.execute(query + " ORDER BY rowid DESC", args)]


def require(db, owner, kind, ident):
    row = db.execute(
        "SELECT * FROM entries WHERE id = ? AND owner = ? AND kind = ? AND removed = 0",
        (ident, owner, kind),
    ).fetchone()
    if not row:
        raise Missing(f"Dojo {kind} does not exist")
    return _decode(row)


def insert(db, owner, kind, data, *, parent="", ident=None):
    ident, undo = ident or uuid4().hex, uuid4().hex
    created = now_iso()
    db.execute(
        "INSERT INTO entries (id, owner, kind, parent, undo, data, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ident, owner, kind, parent, undo, json.dumps(data, ensure_ascii=False), created),
    )
    return {"record": {**data, "id": ident, "parent": parent, "created_at": created}, "undo": undo}


def update(db, owner, kind, ident, **fields):
    data = require(db, owner, kind, ident)
    for key in ("id", "created_at", "parent"):
        data.pop(key)
    data.update(fields)
    db.execute("UPDATE entries SET data = ? WHERE id = ?", (json.dumps(data, ensure_ascii=False), ident))


def undo_token(db, owner, ident):
    return db.execute("SELECT undo FROM entries WHERE owner = ? AND id = ?", (owner, ident)).fetchone()["undo"]


def undo(db, owner, token, *, withdraw_lesson):
    row = db.execute("SELECT * FROM entries WHERE owner = ? AND undo = ? AND removed = 0", (owner, token)).fetchone()
    if not row:
        raise Missing("Undo token is missing or has already been used")
    ident, kind = row["id"], row["kind"]
    data = _decode(row)
    if db.execute(
        "SELECT 1 FROM entries WHERE owner = ? AND parent = ? AND removed = 0", (owner, ident)
    ).fetchone():
        raise Conflict("Undo the dependent records first")
    if kind == "attempt" and data["status"] == "running":
        raise Conflict("Stop the attempt before undoing it")
    if kind == "mark" and any(ident in proposal["mark_ids"] for proposal in rows(db, owner, "proposal")):
        raise Conflict("Undo the grade proposal that cites this mark first")
    if kind == "grade" and any(newer["station_id"] == data["station_id"] and newer["created_at"] > data["created_at"]
                               for newer in rows(db, owner, "grade")):
        raise Conflict("Undo the newest grade for this station first")
    if kind != "round" and any(ident in receipt["references"] for receipt in rows(db, owner, "round")):
        raise Conflict("Undo the round that references this record first")
    db.execute("UPDATE entries SET removed = 1 WHERE id = ?", (ident,))
    if kind == "round":
        for member in reversed(data["members"]):
            undo(db, owner, undo_token(db, owner, member), withdraw_lesson=withdraw_lesson)
    elif kind == "lesson":
        withdraw_lesson(data)
    return {"undone": ident, "kind": kind}


def lesson_station_ids(lesson):
    return lesson.get("station_ids") or [lesson["station_id"]]


def images_dir():
    return Path(DATA_DIR) / "dojo-images"


def has_image(exam, digest):
    return any(item.get("image", {}).get("sha256") == digest for item in exam["inputs"])


def public_exam(exam):
    """Catalogue metadata excludes teacher guidance and fixed private contents."""
    private = {"checks", "tools", "inputs", "benchmark", "trap", "answer_key"}
    return {
        **{key: value for key, value in exam.items() if key not in private},
        "has_teacher_key": bool(exam.get("trap") or exam.get("answer_key")),
        "inputs": [{**{key: item[key] for key in ("name", "reference", "fingerprint")},
                    **({"image": item["image"]} if item.get("image") else {})} for item in exam["inputs"]],
        "tools": [{"name": tool["name"], "input_names": list(tool["observations"])} for tool in exam["tools"]],
    }


def create_exam(db, owner, body, *, benchmark=None, teacher=None, import_once=False):
    data = body.model_dump()
    previous_id = data.pop("previous_id")
    previous = require(db, owner, "exam", previous_id) if previous_id else None
    if previous and previous["station_id"] != data["station_id"]:
        raise Conflict("A revision must keep the same station")
    if previous and rows(db, owner, "exam", parent=previous_id):
        raise Conflict("Start a revision from the newest version")
    for item in data["inputs"]:
        if item.get("image"):
            item["image"] = images.ingest(item["image"], images_dir())
            item["fingerprint"] = item["image"]["sha256"]
    if len(json.dumps(data, ensure_ascii=False).encode()) > 2_000_000:
        raise Conflict("The exam records exceed 2 MB")
    for item in data["inputs"]:
        item.setdefault("fingerprint", fingerprint(item["content"]))
    if benchmark is not None:
        data["benchmark"] = benchmark
    data["fingerprint"] = fingerprint(data)
    data["version"] = previous["version"] + 1 if previous else 1
    if import_once:
        if previous_id or not data["source"]:
            raise Conflict("A round requires sourced first exam revisions")
        for row in rows(db, owner, "exam", parent=""):
            if row["station_id"] == data["station_id"] and row["source"] == data["source"]:
                if row["fingerprint"] != data["fingerprint"]:
                    raise Conflict("This exam source was already imported with different data")
                return {"record": row, "undo": None}
    return insert(db, owner, "exam", {**data, **(teacher or {})}, parent=previous_id)


def reconcile():
    with transaction() as db:
        for row in db.execute("SELECT * FROM entries WHERE kind = 'attempt' AND removed = 0").fetchall():
            data = _decode(row)
            if data["status"] == "running":
                update(db, row["owner"], "attempt", row["id"], status="interrupted", stop_reason="restart")
