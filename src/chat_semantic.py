"""chat_semantic.py — a semantic lane over the literal chat transcripts.

`src/session_search.py` finds messages that contain the words (FTS5 + LIKE).
This finds messages that *mean* the same thing in other words: every user and
assistant message is embedded once and kept in `DATA_DIR/chat_semantic.sqlite3`;
a query is embedded with the same model and compared against those vectors.

* **Which model.** The family's shared embedding model (Borges's Hoard
  through the Hub, `src/hoard_link/fam_embed.py`) when the Hub serves it;
  otherwise Faustus's own embedding lane (the endpoint saved in its settings,
  or the in-process FastEmbed model the memory already uses), so the lane works
  with the rest of the family switched off.
* **One vector space per model.** Rows are keyed by message *and* model and a
  query is only compared with vectors of the model that embedded it, so the
  lane never mixes two spaces and switching model does not throw away the
  other model's index.
* Indexing is incremental and bounded: each semantic search first embeds up to
  `INDEX_PER_CALL` messages that have no vector for the current model yet
  (newest first, up to `MAX_VECTORS`); `index_pending()` can be called on its
  own. Vectors of messages that no longer exist (deleted chats) are pruned.
* Owner, archived and folder scoping, the after/before window and the person
  scope are applied by `session_search` on the main database, exactly as for
  the literal lane.
* Nothing raises: without any embedding model the lane answers nothing and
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
last_model = ""

Embedder = Callable[[Sequence[str], str], dict]


def _db_path() -> str:
    from src.constants import DATA_DIR
    return os.path.join(DATA_DIR, "chat_semantic.sqlite3")


def _connect(path: Optional[str] = None) -> sqlite3.Connection:
    db = sqlite3.connect(path or _db_path(), timeout=10)
    db.execute("CREATE TABLE IF NOT EXISTS vectors (message_id TEXT NOT NULL, session_id TEXT NOT NULL, "
               "model TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL, ts REAL NOT NULL, "
               "PRIMARY KEY (message_id, model))")
    return db


def _family_embed(texts: Sequence[str], kind: str) -> dict:
    from src import family_services
    from src.hoard_link import fam_embed
    family_services.configure()
    # Its own local fallback is another model: this module picks the fallback itself.
    return fam_embed.embed_texts(list(texts), kind=kind, timeout_s=60.0, local_fallback=False)


_local_client: Any = None


def _local_embed(texts: Sequence[str], kind: str) -> dict:
    """Faustus's own lane: the saved embedding endpoint, else in-process FastEmbed."""
    global _local_client
    try:
        if _local_client is None:
            from src import embedding_lanes as lanes
            _local_client = lanes._build_custom_client() or lanes._build_fastembed_client()
        vecs = _local_client.encode(list(texts), normalize_embeddings=True)
        vecs = vecs.tolist() if hasattr(vecs, "tolist") else [list(v) for v in vecs]
        model = "local:" + str(getattr(_local_client, "model", "") or "embedding")
        return {"ok": True, "model": model, "dim": len(vecs[0]) if vecs else 0, "vectors": vecs}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"local embedding: {type(exc).__name__}: {exc}"[:300]}


def _family_available() -> bool:
    try:
        from src import family_services
        from src.hoard_link import fam_embed
        family_services.configure()
        return bool(fam_embed.available(1.0))
    except Exception:  # noqa: BLE001
        return False


def _pick() -> list[Embedder]:
    """Embedders to try, in order: the family's shared model when the Hub serves it, then Faustus's own."""
    return ([_family_embed] if _family_available() else []) + [_local_embed]


def _embed(texts: Sequence[str], kind: str) -> dict:
    global last_error, last_model
    errors = []
    for fn in _pick():
        got = fn(texts, kind)
        if got.get("ok") and got.get("vectors") is not None:
            last_model = str(got.get("model") or "")
            return got
        errors.append(str(got.get("error") or "embedding failed"))
    last_error = "; ".join(errors)[:300] or "no embedding model"
    return {"ok": False, "error": last_error}


def _pack(vec: Sequence[float]) -> bytes:
    import numpy as np
    return np.asarray(vec, dtype=np.float32).tobytes()


def _recent_ids(db_main: Any) -> list[str]:
    from sqlalchemy import func
    from core.database import ChatMessage as M
    rows = (db_main.query(M.id)
            .filter(M.role.in_(("user", "assistant")), func.length(M.content) >= MIN_CHARS)
            .order_by(M.timestamp.desc())
            .limit(MAX_VECTORS).all())
    return [str(r[0]) for r in rows]


def _texts(db_main: Any, ids: list[str]) -> list[tuple[str, str, str]]:
    from core.database import ChatMessage as M
    if not ids:
        return []
    rows = db_main.query(M.id, M.session_id, M.content).filter(M.id.in_(ids)).all()
    by_id = {str(mid): (str(sid), (content or "").strip()) for mid, sid, content in rows}
    out = []
    for mid in ids:
        sid, text = by_id.get(mid, ("", ""))
        if sid and text and text != "Allow this task to continue?":
            out.append((mid, sid, text[:MAX_TEXT]))
    return out


def _count(db: sqlite3.Connection, model: str = "") -> int:
    if model:
        return int(db.execute("SELECT COUNT(*) FROM vectors WHERE model = ?", (model,)).fetchone()[0])
    return int(db.execute("SELECT COUNT(*) FROM vectors").fetchone()[0])


def index_pending(db_main: Any = None, *, budget: int = INDEX_PER_CALL, path: Optional[str] = None) -> dict:
    """Embed up to `budget` messages that have no vector for the current model. Returns {indexed, total, model, error}."""
    global last_error
    own = db_main is None
    if own:
        from core.database import SessionLocal
        db_main = SessionLocal()
    try:
        recent = _recent_ids(db_main)
        with _lock:
            db = _connect(path)
            try:
                # Drop vectors of messages that are gone (deleted chats) or fell out of the window.
                db.execute("CREATE TEMP TABLE IF NOT EXISTS keep_ids (id TEXT PRIMARY KEY)")
                db.execute("DELETE FROM keep_ids")
                db.executemany("INSERT OR IGNORE INTO keep_ids VALUES (?)", [(i,) for i in recent])
                db.execute("DELETE FROM vectors WHERE message_id NOT IN (SELECT id FROM keep_ids)")
                db.commit()
                probe = _embed(["probe"], "document")
                if not probe.get("ok"):
                    return {"indexed": 0, "total": _count(db), "model": "", "error": last_error}
                model = str(probe["model"])
                known = {r[0] for r in db.execute("SELECT message_id FROM vectors WHERE model = ?", (model,))}
                todo = _texts(db_main, [i for i in recent if i not in known][: max(0, int(budget))])
                if not todo:
                    return {"indexed": 0, "total": _count(db, model), "model": model, "error": ""}
                got = _embed([t for _, _, t in todo], "document")
                if not got.get("ok"):
                    return {"indexed": 0, "total": _count(db, model), "model": model, "error": last_error}
                model, dim, now = str(got["model"]), int(got.get("dim") or 0), time.time()
                db.executemany("INSERT OR REPLACE INTO vectors(message_id, session_id, model, dim, vec, ts) VALUES(?,?,?,?,?,?)",
                               [(mid, sid, model, dim, _pack(v), now) for (mid, sid, _), v in zip(todo, got["vectors"])])
                db.commit()
                last_error = ""
                return {"indexed": len(todo), "total": _count(db, model), "model": model, "error": ""}
            finally:
                db.close()
    except Exception as exc:  # noqa: BLE001 - the lane is optional
        last_error = f"{type(exc).__name__}: {exc}"[:300]
        logger.debug("chat semantic index failed: %s", last_error)
        return {"indexed": 0, "total": 0, "model": "", "error": last_error}
    finally:
        if own:
            db_main.close()


def rank(query: str, *, limit: int = 20, allowed_sessions: Optional[set[str]] = None,
         path: Optional[str] = None, min_score: float = MIN_SCORE) -> list[tuple[str, float]]:
    """(message_id, score) of the indexed messages closest in meaning to `query`, best first."""
    global last_error
    try:
        import numpy as np
        got = _embed([query], "query")
        if not got.get("ok"):
            return []
        qmodel = str(got.get("model") or "")
        q = np.asarray(got["vectors"][0], dtype=np.float32)
        with _lock:
            db = _connect(path)
            try:
                rows = db.execute("SELECT message_id, session_id, dim, vec FROM vectors WHERE model = ?", (qmodel,)).fetchall()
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
            models = {m: n for m, n in db.execute("SELECT model, COUNT(*) FROM vectors GROUP BY model")}
            return {"vectors": sum(models.values()), "models": models, "last_model": last_model, "last_error": last_error}
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001
        return {"vectors": 0, "models": {}, "last_model": "", "last_error": f"{type(exc).__name__}: {exc}"[:300]}
