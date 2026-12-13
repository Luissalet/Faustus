"""src/chat_bridges/store.py — what a chat bridge remembers between restarts.

A small sqlite file under the data folder (`DATA_DIR/chat_bridges/telegram.sqlite3`):

* `chats`   — which Faustus conversation a chat is mapped to;
* `refused` — chats that were told once they are not authorised, so a stranger
              who keeps writing is answered once and then ignored;
* `meta`    — the last `getUpdates` offset, so a restart does not hand the same
              messages to the agent twice;
* `people` and `person_notes` — in a group chat, who has written (name,
              username, message count) and what the group asked to remember
              about each person (`/remember`), so each turn knows who is
              speaking and what is known about them.

Nothing secret is stored here (no token, no message text: a note is only what
someone explicitly asked to remember).
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_id    TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    created    REAL NOT NULL,
    updated    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS refused (
    chat_id TEXT PRIMARY KEY,
    title   TEXT NOT NULL DEFAULT '',
    ts      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS people (
    chat_id    TEXT NOT NULL,
    user_id    TEXT NOT NULL,
    name       TEXT NOT NULL DEFAULT '',
    username   TEXT NOT NULL DEFAULT '',
    first_seen REAL NOT NULL,
    last_seen  REAL NOT NULL,
    messages   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS person_notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    TEXT NOT NULL,
    user_id    TEXT NOT NULL,
    text       TEXT NOT NULL,
    by_user_id TEXT NOT NULL DEFAULT '',
    ts         REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS person_notes_who ON person_notes(chat_id, user_id, ts);
"""


def default_path(name: str = "telegram.sqlite3") -> str:
    from src.constants import DATA_DIR
    folder = os.path.join(DATA_DIR, "chat_bridges")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, name)


class BridgeStore:
    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or default_path()
        self._lock = threading.Lock()
        with self._connect() as db:
            db.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def _run(self, sql: str, args: tuple = ()) -> List[sqlite3.Row]:
        with self._lock:
            db = self._connect()
            try:
                rows = db.execute(sql, args).fetchall()
                db.commit()
                return rows
            finally:
                db.close()

    # ── chat → session ──────────────────────────────────────────────────
    def get_session(self, chat_id: str) -> Optional[Dict[str, Any]]:
        rows = self._run("SELECT * FROM chats WHERE chat_id = ?", (str(chat_id),))
        return dict(rows[0]) if rows else None

    def set_session(self, chat_id: str, session_id: str, title: str = "") -> None:
        now = time.time()
        self._run(
            "INSERT INTO chats(chat_id, session_id, title, created, updated) VALUES(?,?,?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET session_id=excluded.session_id, "
            "title=excluded.title, updated=excluded.updated",
            (str(chat_id), session_id, title[:200], now, now),
        )

    def touch(self, chat_id: str) -> None:
        self._run("UPDATE chats SET updated = ? WHERE chat_id = ?", (time.time(), str(chat_id)))

    def list_sessions(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._run("SELECT * FROM chats ORDER BY updated DESC")]

    # ── refused chats ───────────────────────────────────────────────────
    def was_refused(self, chat_id: str) -> bool:
        return bool(self._run("SELECT 1 FROM refused WHERE chat_id = ?", (str(chat_id),)))

    def mark_refused(self, chat_id: str, title: str = "") -> None:
        self._run("INSERT OR REPLACE INTO refused(chat_id, title, ts) VALUES(?,?,?)",
                  (str(chat_id), title[:200], time.time()))

    def list_refused(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._run("SELECT * FROM refused ORDER BY ts DESC")]

    def forget_refused(self, chat_id: str) -> None:
        self._run("DELETE FROM refused WHERE chat_id = ?", (str(chat_id),))

    # ── people in group chats ───────────────────────────────────────────
    def see_person(self, chat_id: str, user_id: str, name: str = "", username: str = "") -> None:
        now = time.time()
        self._run(
            "INSERT INTO people(chat_id, user_id, name, username, first_seen, last_seen, messages) "
            "VALUES(?,?,?,?,?,?,1) ON CONFLICT(chat_id, user_id) DO UPDATE SET "
            "name=CASE WHEN excluded.name != '' THEN excluded.name ELSE people.name END, "
            "username=CASE WHEN excluded.username != '' THEN excluded.username ELSE people.username END, "
            "last_seen=excluded.last_seen, messages=people.messages+1",
            (str(chat_id), str(user_id), name[:120], username[:64], now, now),
        )

    def people(self, chat_id: Optional[str] = None, query: str = "") -> List[Dict[str, Any]]:
        sql, args = "SELECT * FROM people", []
        where = []
        if chat_id:
            where.append("chat_id = ?"); args.append(str(chat_id))
        if query:
            q = f"%{query.strip().lstrip('@').lower()}%"
            where.append("(lower(name) LIKE ? OR lower(username) LIKE ?)"); args += [q, q]
        if where:
            sql += " WHERE " + " AND ".join(where)
        return [dict(r) for r in self._run(sql + " ORDER BY last_seen DESC", tuple(args))]

    def find_person(self, chat_id: str, ref: str) -> Optional[Dict[str, Any]]:
        """`@username`, a user id or (part of) a name, within one chat."""
        ref = (ref or "").strip()
        if not ref:
            return None
        rows = self._run("SELECT * FROM people WHERE chat_id = ? AND (user_id = ? OR lower(username) = ?)",
                         (str(chat_id), ref, ref.lstrip("@").lower()))
        if rows:
            return dict(rows[0])
        matches = self.people(chat_id, ref)
        return matches[0] if len(matches) == 1 else None

    def add_note(self, chat_id: str, user_id: str, text: str, by_user_id: str = "") -> int:
        with self._lock:
            db = self._connect()
            try:
                cur = db.execute("INSERT INTO person_notes(chat_id, user_id, text, by_user_id, ts) VALUES(?,?,?,?,?)",
                                 (str(chat_id), str(user_id), text.strip()[:1000], str(by_user_id), time.time()))
                db.commit()
                return int(cur.lastrowid)
            finally:
                db.close()

    def notes(self, chat_id: str, user_id: str, limit: int = 8) -> List[Dict[str, Any]]:
        rows = self._run("SELECT * FROM person_notes WHERE chat_id = ? AND user_id = ? ORDER BY ts DESC LIMIT ?",
                         (str(chat_id), str(user_id), int(limit)))
        return [dict(r) for r in rows]

    def search_notes(self, query: str = "", chat_id: Optional[str] = None, user_id: Optional[str] = None,
                     limit: int = 50) -> List[Dict[str, Any]]:
        sql = ("SELECT n.*, p.name, p.username FROM person_notes n LEFT JOIN people p "
               "ON p.chat_id = n.chat_id AND p.user_id = n.user_id WHERE 1=1")
        args: list = []
        if chat_id:
            sql += " AND n.chat_id = ?"; args.append(str(chat_id))
        if user_id:
            sql += " AND n.user_id = ?"; args.append(str(user_id))
        if query:
            sql += " AND lower(n.text) LIKE ?"; args.append(f"%{query.strip().lower()}%")
        return [dict(r) for r in self._run(sql + " ORDER BY n.ts DESC LIMIT ?", (*args, int(limit)))]

    def forget_note(self, note_id: int, chat_id: str) -> bool:
        before = self._run("SELECT 1 FROM person_notes WHERE id = ? AND chat_id = ?", (int(note_id), str(chat_id)))
        self._run("DELETE FROM person_notes WHERE id = ? AND chat_id = ?", (int(note_id), str(chat_id)))
        return bool(before)

    # ── meta ────────────────────────────────────────────────────────────
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        rows = self._run("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set_meta(self, key: str, value: str) -> None:
        self._run("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)", (key, str(value)))
