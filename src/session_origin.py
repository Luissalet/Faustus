"""Whose conversation is it: the person's, or one a machine opened.

A chat an app, a scheduled task or an unattended job opens is born marked
(``sessions.origin_kind``, ``origin_name``, ``origin_key``, ``origin_label``),
so lists can keep the person's own chats apart (``GET /api/sessions?origin=mine``)
and count the rest per app (``GET /api/sessions/origins``). When the person
writes in one of those, it becomes theirs and stays theirs.

Callers name themselves with ``origin``, in ``POST /api/session``,
``POST /api/hoard-copilot/conversations`` or the turn itself:
``"app:hermes"`` or ``{"kind": "app", "name": "hermes", "key": "list:12",
"label": "Look at a list"}``. ``key`` names the thing that repeats. An app whose
earlier chat for the same key never found anything gets that chat back, empty,
instead of leaving a new one each time (:func:`reusable`).

A caller that says nothing is still recognised when it can be: an unattended
turn, or a turn with no browser and no panel in a chat an app opened. The
second is a guess (a button in the app's page may be behind it), so the chat
stays the person's and only a long run of equal failures stops it.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional

from src.stalled_requests import KINDS, Caller

logger = logging.getLogger(__name__)

PERSON = "person"


def parse(raw: Any) -> Any:
    """:data:`PERSON`, a :class:`Caller`, or None when nothing usable was said."""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.startswith("{"):
            try:
                raw = json.loads(text)
            except ValueError:
                return None
        elif text.lower() == PERSON:
            return PERSON
        else:
            kind, _, name = text.partition(":")
            raw = {"kind": kind, "name": name} if name and kind in KINDS else {"kind": "app", "name": text}
    if not isinstance(raw, Mapping):
        return None
    kind = str(raw.get("kind") or "app").strip().lower()
    if kind == PERSON:
        return PERSON
    name = str(raw.get("name") or raw.get("app") or raw.get("app_id") or "").strip()
    if kind not in KINDS or not name:
        return None
    return Caller(kind, name, str(raw.get("key") or ""), str(raw.get("label") or "")).clean()


def read(session_id: str) -> Dict[str, Any]:
    """``{kind, name, key, label, turns, useful}`` of a chat; ``{}`` when it is unknown or the person's."""
    try:
        from core.database import Session, get_db_session
        with get_db_session() as db:
            row = (db.query(Session.origin_kind, Session.origin_name, Session.origin_key, Session.origin_label,
                            Session.origin_turns, Session.origin_useful)
                   .filter(Session.id == str(session_id)).first())
        if row is None or not row[0] or row[0] == PERSON:
            return {"kind": PERSON, "name": (row[1] if row else "") or ""} if row is not None and row[0] else {}
        return {"kind": row[0], "name": row[1] or "", "key": row[2] or "", "label": row[3] or "",
                "turns": int(row[4] or 0), "useful": int(row[5] or 0)}
    except Exception:  # noqa: BLE001 - a mark is never worth a turn
        logger.debug("session origin unavailable", exc_info=True)
        return {}


def is_machine(session_id: str) -> bool:
    """An app, a task or a job opened this chat and the person has not written in it."""
    return read(session_id).get("kind") in KINDS


_MACHINE = "'" + "','".join(KINDS) + "'"


def mark(session_id: str, caller: Any) -> None:
    """Write whose chat this is: a new one, or one that was already a machine's. Never one the person wrote in."""
    if not isinstance(caller, Caller) or not caller.sure:
        return
    caller = caller.clean()
    _set(session_id, "origin_kind = :kind, origin_name = :name, origin_key = COALESCE(NULLIF(:key, ''), origin_key), "
                     "origin_label = COALESCE(NULLIF(:label, ''), origin_label)",
         f"(origin_kind IN ({_MACHINE}) OR (origin_kind IS NULL AND COALESCE(message_count, 0) = 0))",
         kind=caller.kind, name=caller.name, key=caller.key, label=caller.label)


def person_wrote(session_id: str) -> None:
    """The person wrote in a chat a machine opened: it is theirs from now on."""
    _set(session_id, "origin_kind = 'person'", f"origin_kind IN ({_MACHINE})")


def note_turn(session_id: str, found_something: bool) -> None:
    """One machine turn ended here, with something to show for it or not."""
    _set(session_id, "origin_turns = COALESCE(origin_turns, 0) + 1, origin_useful = COALESCE(origin_useful, 0) + :found",
         f"origin_kind IN ({_MACHINE})", found=1 if found_something else 0)


def _set(session_id: str, change: str, only: str, **values: Any) -> None:
    """Plain SQL on purpose: marking a chat is not activity, and the model's ``onupdate`` would move its date."""
    try:
        from sqlalchemy import text

        from core.database import get_db_session
        with get_db_session() as db:
            db.execute(text(f"UPDATE sessions SET {change} WHERE id = :id AND {only}"), {**values, "id": str(session_id)})
    except Exception:  # noqa: BLE001 - a mark is never worth a turn
        logger.debug("session origin not saved", exc_info=True)


def turn_caller(request: Any, session_id: str, *, origin: Any = None, panel: bool = False,
                unattended: bool = False) -> Optional[Caller]:
    """Who sends this turn: None = the person."""
    said = parse(origin)
    if said == PERSON:
        return None
    if isinstance(said, Caller):
        return said
    if panel:
        return None                     # typed in an app's panel: the panel always sends its context
    agent = str(getattr(request, "headers", {}).get("user-agent") or "").lower()
    if "mozilla" in agent and not unattended:
        return None
    known = read(session_id)
    if known.get("kind") in KINDS:
        return Caller(known["kind"], known["name"], known["key"], known["label"])
    if known.get("kind") == PERSON:
        return Caller("job", "api") if unattended else None
    try:
        from services.hoard_copilot import get_store
        opened = get_store().app_of(session_id)
    except Exception:  # noqa: BLE001
        opened = ""
    if opened:
        return Caller("app", opened, sure=False)
    return Caller("job", "api") if unattended else None


# -- lists -------------------------------------------------------------------

def public(kind: Any, name: Any, label: Any = "") -> Optional[Dict[str, str]]:
    """The ``origin`` field of a chat in lists; None = the person's."""
    if kind not in KINDS:
        return None
    return {"kind": str(kind), "name": str(name or ""), "label": str(label or "")}


def keep(rows: Iterable[Dict[str, Any]], origin: str = "", app: str = "") -> List[Dict[str, Any]]:
    """The ``origin`` filter of the chat list: ``mine``, ``apps``, or everything."""
    origin, app = str(origin or "").strip().lower(), str(app or "").strip().lower()
    out = []
    for row in rows:
        machine = row.get("origin")
        if (origin == "mine" and machine) or (origin in ("apps", "app") and not machine):
            continue
        if app and (not machine or machine["name"].lower() != app):
            continue
        out.append(row)
    return out


def count(rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """``{mine, apps, by_app: [{kind, name, count, last_message_at}]}``, the busiest first."""
    mine, groups = 0, {}
    for row in rows:
        machine = row.get("origin")
        if not machine:
            mine += 1
            continue
        # Scheduled tasks count together: each has its own chat and its own name.
        name = machine["name"] if machine["kind"] == "app" else ""
        group = groups.setdefault((machine["kind"], name), {
            "kind": machine["kind"], "name": name, "count": 0, "last_message_at": None})
        group["count"] += 1
        group["last_message_at"] = max(filter(None, (group["last_message_at"], row.get("last_message_at"))), default=None)
    by_app = sorted(groups.values(), key=lambda g: (-g["count"], g["name"]))
    return {"mine": mine, "apps": sum(g["count"] for g in by_app), "by_app": by_app}


# -- one chat for what keeps finding nothing ---------------------------------

def reusable(caller: Any, owner: Optional[str]) -> str:
    """The id of this caller's earlier chat for the same thing, when nothing in it was worth keeping."""
    if not isinstance(caller, Caller) or not (caller.key or caller.label):
        return ""
    caller = caller.clean()
    try:
        from core.database import Session, get_db_session
        with get_db_session() as db:
            query = db.query(Session.id, Session.origin_useful, Session.origin_turns, Session.is_important).filter(
                Session.origin_kind == caller.kind, Session.origin_name == caller.name, Session.archived == False)  # noqa: E712
            query = query.filter(Session.owner == owner) if owner else query
            query = (query.filter(Session.origin_key == caller.key) if caller.key
                     else query.filter(Session.origin_label == caller.label))
            row = query.order_by(Session.created_at.desc()).first()
        # Without a key two different requests may share the label: only a chat that already had its turn is free.
        if row is None or row[1] or row[3] or not (caller.key or row[2]):
            return ""
        from src import agent_runs
        return "" if agent_runs.is_active(row[0]) else str(row[0])
    except Exception:  # noqa: BLE001
        logger.debug("no chat to reuse", exc_info=True)
        return ""


def reuse(session_manager: Any, caller: Any, owner: Optional[str], name: str = "") -> Any:
    """That earlier chat, emptied and ready for a new try, or None."""
    session_id = reusable(caller, owner)
    if not session_id:
        return None
    try:
        session = session_manager.get_session(session_id)
        if not session_manager.replace_messages(session_id, []):
            return None
        if name:
            session_manager.update_session_name(session_id, name)
        _set(session_id, "origin_turns = 0", "1 = 1")
        return session_manager.get_session(session_id) or session
    except Exception:  # noqa: BLE001
        logger.debug("chat not reused", exc_info=True)
        return None


#: Surfaces that apps declared when they opened chats by themselves, before callers named themselves.
_MACHINE_SURFACES = ("open-window-watch",)


def backfill(connection: Any, copilot_db: str = "") -> int:
    """Mark the chats machines opened before the columns existed (once, with the migration)."""
    from sqlalchemy import text
    marked = 0
    for kind, name, where in (
        ("schedule", "", "name LIKE '[Task] %'"),
        ("job", "workers", "folder = 'Agents'"),
        ("job", "faustus-run", "name = 'faustus run'"),
        ("app", "agora", "name LIKE 'Agora worker %'"),
        ("app", "api", "name = 'API Chat'"),
    ):
        done = connection.execute(text(
            "UPDATE sessions SET origin_kind = :kind, "
            "origin_name = CASE WHEN :name = '' THEN substr(name, 8) ELSE :name END "
            f"WHERE origin_kind IS NULL AND {where}"), {"kind": kind, "name": name})
        marked += done.rowcount or 0
    for session_id, app, surface in _opened_by_apps(copilot_db):
        done = connection.execute(text(
            "UPDATE sessions SET origin_kind = 'app', origin_name = :app, origin_label = :surface "
            "WHERE origin_kind IS NULL AND id = :id"), {"app": app, "surface": surface, "id": session_id})
        marked += done.rowcount or 0
    return marked


def _opened_by_apps(path: str) -> List[tuple]:
    import os
    import sqlite3
    if not path or not os.path.isfile(path):
        return []
    try:
        db = sqlite3.connect(path, timeout=10)
        try:
            rows = db.execute("SELECT session_id, origin FROM conversations").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return []
    out = []
    for session_id, raw in rows:
        try:
            origin = json.loads(raw)
        except ValueError:
            continue
        if origin.get("surface") in _MACHINE_SURFACES and origin.get("app_id"):
            out.append((session_id, str(origin["app_id"]), str(origin["surface"])))
    return out
