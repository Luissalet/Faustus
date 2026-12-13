"""chat_semantic.py — a semantic lane over the literal chat transcripts.

`src/session_search.py` finds messages that contain the words (FTS5 + LIKE).
This finds messages that *mean* the same thing in other words: every user and
assistant message is embedded once with the family's shared embedding model
(Borges's Hoard through the Hub, `src/hoard_link/fam_embed.py`, with its own
local fallback) and kept in `DATA_DIR/chat_semantic.sqlite3`; a query is
embedded and compared against those vectors.

* Indexing is incremental and bounded: each search first embeds up to
  `INDEX_PER_CALL` messages that have no vector yet (newest first), so the lane
  fills as it is used; `index_pending()` can be called on its own.
* Vectors from two models are never compared: rows are tagged with the model
  and, when the model changes, the old rows are dropped and re-embedded.
* Owner, archived and folder scoping, the after/before window and the person
  scope are applied by `session_search` on the main database, exactly as for
  the literal lane.
* Nothing raises: without an embedding model the lane answers nothing and
  says why (`last_error`).
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from typing import Any, Callable, Optional, Sequence

logger = logging.getLogger(__name__)

INDEX_PER_CALL = 256
MAX_TEXT = 2000
MIN_CHARS = 12
MAX_VECTORS = 30000
MIN_SCORE = 0.35

_lock = threading.Lock()
last_error = ""

Embedder = Callable[[Sequence[str], str], dict]


def _db_path() -> str:
    from src.constants import DATA_DIR
    return os.path.join(DATA_DIR, "chat_semantic.sqlite3")


def _connect(path: Optional[str] = None) -> sqlite3.Connection:
    db = sqlite3.connect(path or _db_path(), timeout=10)
    db.execute("CREATE TABLE IF NOT EXISTS vecs (message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
               "model TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL, ts REAL NOT NULL)")
    return db


def _family_embed(texts: Sequence[str], kind: str) -> dict:
    from src import family_services
    from src.hoard_link import fam_embed
    family_services.configure()
    # No local fallback: it is another model, and one index must stay in one vector space.
    return fam_embed.embed_texts(list(texts), kind=kind, timeout_s=60.0, local_fallback=False)


def _pack(vec: Sequence[float]) -> bytes:
    import numpy as np
    return np.asarray(vec, dtype=np.float32).tobytes()


def _candidates(db_main: Any, known: set[str], limit: int) -> list[tuple[str, str, str]]:
    """(message_id, session_id, text) of recent user/assistant messages with no vector yet."""
    from sqlalchemy import func
    from core.database import ChatMessage as M
    ids = (db_main.query(M.id)
           .filter(M.role.in_(("user", "assistant")), func.length(M.content) >= MIN_CHARS)
           .order_by(M.timestamp.desc())
           .limit(MAX_VECTORS).all())
    wanted = [str(r[0]) for r in ids if str(r[0]) not in known][: max(0, int(limit))]
    if not wanted:
        return []
    rows = db_main.query(M.id, M.session_id, M.content).filter(M.id.in_(wanted)).all()
    by_id = {str(mid): (str(sid), (content or "").strip()) for mid, sid, content in rows}
    out: list[tuple[str, str, str]] = []
    for mid in wanted:
        sid, text = by_id.get(mid, ("", ""))
        if sid and text and text != "Allow this task to continue?":
            out.append((mid, sid, text[:MAX_TEXT]))
    return out


def index_pending(db_main: Any = None, *, budget: int = INDEX_PER_CALL, embed: Optional[Embedder] = None,
                  path: Optional[str] = None) -> dict:
    """Embed up to `budget` messages that have no vector yet. Returns {indexed, model, total, error}."""
    global last_error
    embed = embed or _family_embed
    own = db_main is None
    if own:
        from core.database import SessionLocal
        db_main = SessionLocal()
    try:
        with _lock:
            db = _connect(path)
            try:
                known = {r[0] for r in db.execute("SELECT message_id FROM vecs")}
                todo = _candidates(db_main, known, max(0, int(budget)))
                if not todo:
                    return {"indexed": 0, "total": len(known), "model": _model(db), "error": ""}
                got = embed([t for _, _, t in todo], "document")
                if not got.get("ok"):
                    last_error = str(got.get("error") or "embedding failed")
                    return {"indexed": 0, "total": len(known), "model": _model(db), "error": last_error}
                model, dim = str(got.get("model") or ""), int(got.get("dim") or 0)
                if _model(db) not in ("", model):
                    db.execute("DELETE FROM vecs")          # another vector space: start again
                now = time.time()
                db.executemany("INSERT OR REPLACE INTO vecs(message_id, session_id, model, dim, vec, ts) VALUES(?,?,?,?,?,?)",
                               [(mid, sid, model, dim, _pack(v), now) for (mid, sid, _), v in zip(todo, got["vectors"])])
                db.commit()
                last_error = ""
                total = db.execute("SELECT COUNT(*) FROM vecs").fetchone()[0]
                return {"indexed": len(todo), "total": total, "model": model, "error": ""}
            finally:
                db.close()
    except Exception as exc:  # noqa: BLE001 - the lane is optional
        last_error = f"{type(exc).__name__}: {exc}"[:300]
        logger.debug("chat semantic index failed: %s", last_error)
        return {"indexed": 0, "total": 0, "model": "", "error": last_error}
    finally:
        if own:
            db_main.close()


def _model(db: sqlite3.Connection) -> str:
    row = db.execute("SELECT model FROM vecs LIMIT 1").fetchone()
    return str(row[0]) if row else ""


def rank(query: str, *, limit: int = 20, allowed_sessions: Optional[set[str]] = None, embed: Optional[Embedder] = None,
         path: Optional[str] = None, min_score: float = MIN_SCORE) -> list[tuple[str, float]]:
    """(message_id, score) of the indexed messages closest in meaning to `query`, best first."""
    global last_error
    embed = embed or _family_embed
    try:
        import numpy as np
        got = embed([query], "query")
        if not got.get("ok"):
            last_error = str(got.get("error") or "embedding failed")
            return []
        qmodel = str(got.get("model") or "")
        q = np.asarray(got["vectors"][0], dtype=np.float32)
        with _lock:
            db = _connect(path)
            try:
                rows = db.execute("SELECT message_id, session_id, dim, vec FROM vecs WHERE model = ?", (qmodel,)).fetchall()
            finally:
                db.close()
        if allowed_sessions is not None:
            rows = [r for r in rows if r[1] in allowed_sessions]
        rows = [r for r in rows if int(r[2]) == q.shape[0]]
        if not rows:
            return []
        mat = np.frombuffer(b"".join(r[3] for r in rows), dtype=np.float32).reshape(len(rows), q.shape[0])
        norms = np.linalg.norm(mat, axis=1) * (np.linalg.norm(q) or 1.0)
        scores = (mat @ q) / np.where(norms == 0, 1.0, norms)
        order = np.argsort(-scores)[: max(1, int(limit))]
        return [(rows[i][0], float(scores[i])) for i in order if scores[i] >= min_score]
    except Exception as exc:  # noqa: BLE001
        last_error = f"{type(exc).__name__}: {exc}"[:300]
        logger.debug("chat semantic search failed: %s", last_error)
        return []


def status(path: Optional[str] = None) -> dict:
    try:
        db = _connect(path)
        try:
            total = db.execute("SELECT COUNT(*) FROM vecs").fetchone()[0]
            return {"vectors": total, "model": _model(db), "last_error": last_error}
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001
        return {"vectors": 0, "model": "", "last_error": f"{type(exc).__name__}: {exc}"[:300]}
