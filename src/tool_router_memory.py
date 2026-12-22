"""What was asked before, and which tools solved it.

A request that looks like one already solved is best served by the tools that
solved it, whatever their descriptions say. This keeps a small index of the
person's own past requests: the vector of each one, the tools that worked, and
nothing of its text (that stays where it was, in the chat). It is filled from
the saved chats, a few at a time, so there is nothing to call at the end of a
turn and an installation that already has months of chats starts knowing them.

Chats opened by apps, tasks and jobs are left out: they repeat one request
thousands of times and would drown the person's.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np

logger = logging.getLogger(__name__)

#: Below this likeness a past request says nothing about this one.
FLOOR = 0.62
NEAREST = 8
REFRESH_S = 300.0
PER_PASS = 400
KEEP = 20000

#: Tools of the turn itself: they go with any request.
ALWAYS = frozenset({"ask_user", "lookup_tools", "update_plan", "todowrite", "read_artifact", "artifact_search", "get_workspace",
                    "criteria_check", "manage_memory"})
_PLAN = re.compile(r"^(plan_|coordination_)")


def _key(owner: str, text: str) -> str:
    return hashlib.sha256((owner + "\n" + " ".join(text.lower().split())).encode("utf-8")).hexdigest()[:32]


def tools_that_worked(metadata: Any) -> List[str]:
    """The tools of a saved turn whose result was a success, in order."""
    try:
        meta = json.loads(metadata) if isinstance(metadata, str) else dict(metadata or {})
    except (TypeError, ValueError):
        return []
    out: List[str] = []
    for event in meta.get("tool_events") or []:
        if not isinstance(event, dict):
            continue
        status = event.get("result_status")
        if status != "succeeded" and not (status is None and event.get("exit_code") in (0, None)):
            continue
        name = str(event.get("tool") or "")
        if name and name not in ALWAYS and not _PLAN.match(name) and name not in out:
            out.append(name)
    return out


class Memory:
    def __init__(self, path: Path, encoder: Any):
        self.path, self.encoder = Path(path), encoder
        self._lock = threading.RLock()
        self._loaded: Dict[str, Tuple[np.ndarray, List[List[str]]]] = {}
        self._next = 0.0
        self._busy = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._db()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS asked (key TEXT PRIMARY KEY, owner TEXT NOT NULL, message_id TEXT NOT NULL, at TEXT NOT NULL,"
                       " tools TEXT NOT NULL, model TEXT NOT NULL, vector BLOB NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    # -- filling it ----------------------------------------------------------

    def remember(self, rows: Iterable[Tuple[str, str, str, str, List[str]]]) -> int:
        """Rows of `(owner, message id, when, text, tools)`; a request asked again keeps its latest answer."""
        rows = [r for r in rows if r[3].strip() and r[4]]
        if not rows:
            return 0
        vectors = self.encoder.encode([r[3].strip()[:700] for r in rows])
        with self._lock, closing(self._db()) as db, db:
            db.executemany("INSERT INTO asked VALUES (?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET message_id=excluded.message_id, at=excluded.at,"
                           " tools=excluded.tools, model=excluded.model, vector=excluded.vector WHERE excluded.at >= asked.at",
                           [(_key(owner, text), owner, mid, at, json.dumps(tools[:12]), self.encoder.model, vec.astype("<f2").tobytes())
                            for (owner, mid, at, text, tools), vec in zip(rows, vectors)])
            db.execute("DELETE FROM asked WHERE key IN (SELECT key FROM asked ORDER BY at DESC LIMIT -1 OFFSET ?)", (KEEP,))
            self._loaded.clear()
        return len(rows)

    def _state(self, name: str, value: Optional[str] = None) -> str:
        with closing(self._db()) as db, db:
            if value is not None:
                db.execute("INSERT INTO state VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value", (name, value))
                return value
            row = db.execute("SELECT value FROM state WHERE name=?", (name,)).fetchone()
            return str(row[0]) if row else ""

    def refresh(self) -> int:
        """Read what was said since the last time. Returns how many requests were kept."""
        if not self._busy.acquire(blocking=False):
            return 0
        try:
            if self._state("model") != self.encoder.model:      # another encoder: its vectors do not compare with the old ones
                with self._lock, closing(self._db()) as db, db:
                    db.execute("DELETE FROM asked")
                self._loaded.clear()
                self._state("model", self.encoder.model)
                self._state("read_to", "")
            kept = 0
            while True:
                rows, last, more = self._saved_turns(self._state("read_to"))
                kept += self.remember(rows)
                if last:
                    self._state("read_to", last)
                if not more:
                    return kept
        finally:
            self._busy.release()

    def _saved_turns(self, after: str) -> Tuple[List[Tuple[str, str, str, str, List[str]]], str, bool]:
        from datetime import datetime

        from core.database import ChatMessage, Session, get_db_session
        with get_db_session() as db:
            query = (db.query(ChatMessage.id, ChatMessage.session_id, ChatMessage.timestamp, ChatMessage.meta_data, Session.owner)
                     .join(Session, Session.id == ChatMessage.session_id)
                     .filter(ChatMessage.role == "assistant", ChatMessage.timestamp.isnot(None),
                             (Session.origin_kind.is_(None)) | (Session.origin_kind == "person")))
            if after:
                query = query.filter(ChatMessage.timestamp > datetime.fromisoformat(after))
            found = query.order_by(ChatMessage.timestamp).limit(PER_PASS).all()
            rows = []
            for _mid, session_id, at, metadata, owner in found:
                tools = tools_that_worked(metadata)
                if not tools:
                    continue
                asked = (db.query(ChatMessage.id, ChatMessage.content)
                         .filter(ChatMessage.session_id == session_id, ChatMessage.role == "user", ChatMessage.timestamp <= at)
                         .order_by(ChatMessage.timestamp.desc()).first())
                text = _said(asked[1]) if asked else ""
                if 2 < len(text) <= 1500:
                    rows.append((str(owner or ""), str(asked[0]), at.isoformat(), text, tools))
            return rows, (found[-1][2].isoformat() if found else ""), len(found) == PER_PASS

    def refresh_soon(self) -> None:
        """Bring it up to date in the background, at most every few minutes."""
        now = time.monotonic()
        if now < self._next:
            return
        self._next = now + REFRESH_S

        def work() -> None:
            try:
                kept = self.refresh()
                if kept:
                    logger.info("tool router: %d solved requests remembered", kept)
            except Exception as e:  # noqa: BLE001 - it is a hint, never a turn's problem
                logger.debug("tool router memory not refreshed: %s", e, exc_info=True)

        threading.Thread(target=work, name="tool-router-memory", daemon=True).start()

    # -- asking it -----------------------------------------------------------

    def _rows(self, owner: str) -> Tuple[np.ndarray, List[List[str]]]:
        with self._lock:
            found = self._loaded.get(owner)
            if found is None:
                with closing(self._db()) as db:
                    rows = db.execute("SELECT vector, tools FROM asked WHERE owner=? AND model=?", (owner, self.encoder.model)).fetchall()
                vectors = np.vstack([np.frombuffer(v, dtype="<f2").astype(np.float32) for v, _ in rows]) if rows else np.zeros((0, 1), np.float32)
                found = self._loaded[owner] = (vectors, [json.loads(t) for _, t in rows])
            return found

    def count(self) -> int:
        with closing(self._db()) as db:
            return int(db.execute("SELECT count(*) FROM asked").fetchone()[0])

    def votes(self, vector: np.ndarray, owner: str = "") -> Dict[str, float]:
        """`{tool: 0..1}` of the tools that solved the past requests closest to this one."""
        vectors, tools = self._rows(owner or "")
        if not len(vectors):
            return {}
        near = vectors @ vector
        top = np.argsort(-near)[:NEAREST]
        return votes_of([(float(near[i]), tools[i]) for i in top])


def votes_of(near: List[Tuple[float, List[str]]], floor: float = FLOOR) -> Dict[str, float]:
    from src.mcp_family import catalog_name
    out: Dict[str, float] = defaultdict(float)
    total = 0.0
    for likeness, names in near:
        weight = max(0.0, (likeness - floor) / (1.0 - floor))
        if weight <= 0:
            continue
        total += weight
        for place, name in enumerate(names):
            out[catalog_name(name)] += weight / (1.0 + 0.25 * place)
    if not total:
        return {}
    # Two that agree say more than one alone, and none says more than 1.
    trust = min(1.0, total)
    return {name: min(1.0, trust * vote / total) for name, vote in out.items()}


_memory: Optional[Memory] = None
_memory_lock = threading.Lock()


def get(router: Any) -> Optional[Memory]:
    """The memory that goes with a router, or None when it cannot be opened."""
    global _memory
    from src import tool_router
    with _memory_lock:
        if _memory is None or _memory.encoder is not router.encoder:
            try:
                _memory = Memory(tool_router.home() / "asked.sqlite3", router.encoder)
            except Exception as e:  # noqa: BLE001
                logger.debug("tool router memory unavailable: %s", e)
                return None
        return _memory


def _said(content: Any) -> str:
    text = str(content or "")
    if text[:1] == "[":
        try:
            parts = json.loads(text)
            if isinstance(parts, list):
                text = " ".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
        except ValueError:
            pass
    return text.strip()
