"""Shared session transcript search for UI and agent tools."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

from sqlalchemy import text

from core.database import ChatMessage as DBChatMessage
from core.database import Session as DBSession
from core.database import SessionLocal

logger = logging.getLogger(__name__)

SEARCH_ROLES = ("user", "assistant")
APPROVAL_PLACEHOLDER = "Allow this task to continue?"


@dataclass(frozen=True)
class SessionSearchResult:
    message_id: str
    session_id: str
    session_name: str
    role: str
    content: str
    content_snippet: str
    timestamp: str | None
    context_before: list[dict[str, Any]]
    context_after: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "session_id": self.session_id,
            "session_name": self.session_name,
            "role": self.role,
            "content_snippet": self.content_snippet,
            "timestamp": self.timestamp,
            "context_before": self.context_before,
            "context_after": self.context_after,
        }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def parse_when(value: Any) -> datetime | None:
    """A time bound for transcript search: a datetime, or an ISO date /
    datetime string ("2026-10-01", "2026-10-01T18:00"). Returned naive UTC,
    the way message timestamps are stored; None when empty or unreadable."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if dt.tzinfo is not None:
        from datetime import timezone
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _message_to_context(msg: DBChatMessage) -> dict[str, Any]:
    return {
        "message_id": msg.id,
        "role": msg.role,
        "content": msg.content or "",
        "timestamp": _iso(msg.timestamp),
    }


def _is_approval_placeholder(msg: DBChatMessage) -> bool:
    return msg.role == "assistant" and (msg.content or "").strip() == APPROVAL_PLACEHOLDER


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _snippet(content: str, query: str, radius: int = 60) -> str:
    content = content or ""
    query = query or ""
    if not query:
        return content[: radius * 2]

    idx = content.lower().find(query.lower())
    if idx == -1:
        return content[: radius * 2]

    start = max(0, idx - radius)
    end = min(len(content), idx + len(query) + radius)
    return ("..." if start > 0 else "") + content[start:end] + ("..." if end < len(content) else "")


def _sanitize_fts_query(query: str) -> str | None:
    """Convert free text into a conservative FTS5 MATCH query.

    User input can contain FTS5 operators or punctuation that raises
    sqlite3.OperationalError. For transcript search we do not need advanced
    syntax in v1, so keep only words and balanced quoted phrases.
    """
    parts: list[str] = []
    for match in re.finditer(r'"([^"]+)"|[\w][\w._-]*', query, flags=re.UNICODE):
        phrase = match.group(1)
        if phrase is not None:
            phrase = phrase.strip()
            if phrase:
                parts.append('"' + phrase.replace('"', '""') + '"')
            continue

        token = match.group(0).strip("._-")
        if not token:
            continue
        if any(ch in token for ch in "._-"):
            parts.append('"' + token.replace('"', '""') + '"')
        else:
            parts.append(token)

    if not parts:
        return None
    return " ".join(parts)


def _is_sqlite_session(db) -> bool:
    try:
        bind = db.get_bind()
        return getattr(getattr(bind, "dialect", None), "name", None) == "sqlite"
    except Exception:
        return False


def _has_fts_table(db) -> bool:
    if not _is_sqlite_session(db):
        return False
    try:
        row = db.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_messages_fts' LIMIT 1")
        ).first()
        return row is not None
    except Exception as e:
        logger.debug("chat_messages_fts availability check failed: %s", e)
        return False


def _owner_filter(query, owner: str | None, include_legacy_owner: bool):
    if owner is None:
        return query.filter(DBSession.owner.is_(None))
    if not include_legacy_owner:
        return query.filter(DBSession.owner == owner)
    return query.filter((DBSession.owner == owner) | (DBSession.owner.is_(None)))


def _context_for_message(
    db,
    msg: DBChatMessage,
    count: int,
    after: datetime | None = None,
    before: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Neighbouring turns around a hit. The same `after`/`before` window that
    bounds the hit bounds its context, so an "as of" search never leaks a
    later (or earlier-than-requested) message through the surrounding turns."""
    if count <= 0 or not msg.timestamp:
        return [], []

    def _windowed(q):
        if after is not None:
            q = q.filter(DBChatMessage.timestamp >= after)
        if before is not None:
            q = q.filter(DBChatMessage.timestamp < before)
        return q

    before_rows = (
        _windowed(db.query(DBChatMessage).filter(
            DBChatMessage.session_id == msg.session_id,
            DBChatMessage.role.in_(SEARCH_ROLES),
            DBChatMessage.timestamp < msg.timestamp,
        ))
        .order_by(DBChatMessage.timestamp.desc())
        .limit(count)
        .all()
    )
    after_rows = (
        _windowed(db.query(DBChatMessage).filter(
            DBChatMessage.session_id == msg.session_id,
            DBChatMessage.role.in_(SEARCH_ROLES),
            DBChatMessage.timestamp > msg.timestamp,
        ))
        .order_by(DBChatMessage.timestamp.asc())
        .limit(count)
        .all()
    )
    before = [_message_to_context(row) for row in reversed(before_rows)
              if not _is_approval_placeholder(row)]
    after = [_message_to_context(row) for row in after_rows
             if not _is_approval_placeholder(row)]
    return before, after


def _rows_to_results(
    db,
    rows: Iterable[tuple[DBChatMessage, str, str]],
    query: str,
    context_messages: int,
    window_after: datetime | None = None,
    window_before: datetime | None = None,
) -> list[SessionSearchResult]:
    results: list[SessionSearchResult] = []
    for msg, session_name, snippet in rows:
        if _is_approval_placeholder(msg):
            continue
        before, after = _context_for_message(
            db, msg, context_messages, window_after, window_before)
        content = msg.content or ""
        results.append(
            SessionSearchResult(
                message_id=msg.id,
                session_id=msg.session_id,
                session_name=session_name or "Untitled",
                role=msg.role,
                content=content,
                content_snippet=snippet or _snippet(content, query),
                timestamp=_iso(msg.timestamp),
                context_before=before,
                context_after=after,
            )
        )
    return results


def _search_like(
    db,
    query: str,
    limit: int,
    owner: str | None,
    include_archived: bool,
    context_messages: int,
    restrict_owner: bool,
    include_legacy_owner: bool,
    folder: str | None,
    after: datetime | None = None,
    before: datetime | None = None,
) -> list[SessionSearchResult]:
    safe_q = _escape_like(query)
    q = (
        db.query(DBChatMessage, DBSession.name)
        .join(DBSession, DBChatMessage.session_id == DBSession.id)
        .filter(
            DBChatMessage.content.ilike(f"%{safe_q}%", escape="\\"),
            DBChatMessage.role.in_(SEARCH_ROLES),
        )
    )
    if not include_archived:
        q = q.filter(DBSession.archived == False)
    q = q.filter(~DBSession.name.like("SFT trace batch%"))
    if restrict_owner:
        q = _owner_filter(q, owner, include_legacy_owner)
    if folder:
        q = q.filter(DBSession.folder.ilike(_escape_like(folder), escape="\\"))
    if after is not None:
        q = q.filter(DBChatMessage.timestamp >= after)
    if before is not None:
        q = q.filter(DBChatMessage.timestamp < before)
    rows = q.order_by(DBChatMessage.timestamp.desc()).limit(limit).all()
    shaped = ((msg, session_name, _snippet(msg.content or "", query)) for msg, session_name in rows)
    return _rows_to_results(db, shaped, query, context_messages, after, before)


def _fetch_messages_by_id(db, message_ids):
    """Fetch (message, session_name) for many message ids in a single query.

    The FTS search returns a list of hit ids; fetching each row on its own was an
    N+1 query (one SELECT per hit). Batch them with one IN(...) query and return
    a lookup so the caller can reassemble results in hit (relevance) order.
    """
    if not message_ids:
        return {}
    rows = (
        db.query(DBChatMessage, DBSession.name)
        .join(DBSession, DBChatMessage.session_id == DBSession.id)
        .filter(DBChatMessage.id.in_(message_ids))
        .all()
    )
    return {msg.id: (msg, session_name) for msg, session_name in rows}


def _search_fts(
    db,
    query: str,
    limit: int,
    owner: str | None,
    include_archived: bool,
    context_messages: int,
    restrict_owner: bool,
    include_legacy_owner: bool,
    folder: str | None,
    after: datetime | None = None,
    before: datetime | None = None,
) -> list[SessionSearchResult] | None:
    fts_query = _sanitize_fts_query(query)
    if not fts_query or not _has_fts_table(db):
        return None

    archived_clause = "" if include_archived else "AND s.archived = 0"
    if not restrict_owner:
        owner_clause = ""
    elif owner is None:
        owner_clause = "AND s.owner IS NULL"
    elif not include_legacy_owner:
        owner_clause = "AND s.owner = :owner"
    else:
        owner_clause = "AND (s.owner = :owner OR s.owner IS NULL)"
    params: dict[str, Any] = {"fts_query": fts_query, "limit": limit}
    if restrict_owner and owner is not None:
        params["owner"] = owner
    folder_clause = "AND lower(s.folder) = lower(:folder)" if folder else ""
    if folder:
        params["folder"] = folder
    time_clause = ""
    if after is not None:
        time_clause += " AND m.timestamp >= :after"
        params["after"] = after.strftime("%Y-%m-%d %H:%M:%S")
    if before is not None:
        time_clause += " AND m.timestamp < :before"
        params["before"] = before.strftime("%Y-%m-%d %H:%M:%S")

    sql = text(
        f"""
        SELECT
            m.id AS message_id,
            snippet(chat_messages_fts, 0, '', '', '...', 24) AS content_snippet
        FROM chat_messages_fts
        JOIN chat_messages m ON m.id = chat_messages_fts.message_id
        JOIN sessions s ON s.id = m.session_id
        WHERE chat_messages_fts MATCH :fts_query
          {archived_clause}
          {owner_clause}
          {folder_clause}
          {time_clause}
          AND s.name NOT LIKE 'SFT trace batch%'
          AND m.role IN ('user', 'assistant')
        ORDER BY bm25(chat_messages_fts), m.timestamp DESC
        LIMIT :limit
        """
    )

    try:
        hits = db.execute(sql, params).fetchall()
    except Exception as e:
        logger.debug("FTS session search failed; falling back to LIKE: %s", e)
        return None

    if not hits:
        return None

    by_id = _fetch_messages_by_id(db, [hit[0] for hit in hits])
    rows = []
    for hit in hits:
        found = by_id.get(hit[0])
        if found:
            msg, session_name = found
            rows.append((msg, session_name, hit[1] or ""))
    return _rows_to_results(db, rows, query, context_messages, after, before)


def search_session_messages(
    query: str,
    limit: int = 20,
    owner: str | None = None,
    include_archived: bool = False,
    context_messages: int = 1,
    restrict_owner: bool = True,
    include_legacy_owner: bool = True,
    folder: str | None = None,
    db=None,
    after: Any = None,
    before: Any = None,
    person: str | None = None,
    semantic: Any = False,
) -> list[SessionSearchResult]:
    """Search session transcripts using FTS5 when available.

    `owner=None` is deliberately treated as legacy/null-owner scope rather
    than global access. `after`/`before` bound the message time (ISO date or
    datetime); `before` is the "as of" view: only what had been said by then.

    `person` scopes the search to the conversations where that person is
    named ("Ana", or several spellings separated by `|` or `,`).
    `semantic` adds the meaning lane (src/chat_semantic.py): `"auto"` fills
    up a short literal answer with messages that say the same in other words,
    `"only"` answers with the meaning lane alone, False keeps it literal.
    """
    query = (query or "").strip()
    if not query:
        return []

    limit = max(1, min(int(limit or 20), 100))
    context_messages = max(0, min(int(context_messages or 0), 3))
    after_dt, before_dt = parse_when(after), parse_when(before)
    mode = "only" if semantic == "only" else ("auto" if semantic in (True, "auto", "semantic") else "")

    owns_db = db is None
    if owns_db:
        db = SessionLocal()
    try:
        scope = _person_sessions(db, person) if person else None
        if scope is not None and not scope:
            return []
        literal: list[SessionSearchResult] = []
        if mode != "only":
            wide = limit if scope is None else 100
            literal = [r for r in _search_literal(db, query, wide, owner, include_archived, context_messages,
                                                  restrict_owner, include_legacy_owner, folder, after_dt, before_dt)
                       if scope is None or r.session_id in scope][:limit]
        if not mode or (mode == "auto" and len(literal) >= min(limit, 3)):
            return literal
        meaning = _search_semantic(db, query, limit, owner, include_archived, context_messages, restrict_owner,
                                   include_legacy_owner, folder, after_dt, before_dt, scope)
        seen = {r.message_id for r in literal}
        return (literal + [r for r in meaning if r.message_id not in seen])[:limit]
    finally:
        if owns_db:
            db.close()


def _person_sessions(db, person: str) -> set[str]:
    """Ids of the conversations whose messages name the person (any of the spellings)."""
    names = [n.strip() for n in re.split(r"[|,]", person or "") if len(n.strip()) >= 2]
    if not names:
        return set()
    from sqlalchemy import or_
    clauses = [DBChatMessage.content.ilike(f"%{_escape_like(n)}%", escape="\\") for n in names]
    clauses += [DBSession.name.ilike(f"%{_escape_like(n)}%", escape="\\") for n in names]
    rows = (db.query(DBChatMessage.session_id).join(DBSession, DBChatMessage.session_id == DBSession.id)
            .filter(or_(*clauses)).distinct().limit(5000).all())
    return {str(r[0]) for r in rows}


def _search_semantic(db, query, limit, owner, include_archived, context_messages, restrict_owner,
                     include_legacy_owner, folder, after_dt, before_dt, scope) -> list[SessionSearchResult]:
    """The meaning lane: closest indexed messages, then the same scoping as the literal lane."""
    from src import chat_semantic
    chat_semantic.index_pending(db)
    ranked = chat_semantic.rank(query, limit=limit * 5, allowed_sessions=scope)
    if not ranked:
        return []
    by_id = _fetch_messages_by_id(db, [mid for mid, _ in ranked])
    allowed = None
    if restrict_owner or not include_archived or folder:
        q = db.query(DBSession.id).filter(DBSession.id.in_({m.session_id for m, _ in by_id.values()}))
        if not include_archived:
            q = q.filter(DBSession.archived == False)  # noqa: E712
        if restrict_owner:
            q = _owner_filter(q, owner, include_legacy_owner)
        if folder:
            q = q.filter(DBSession.folder.ilike(_escape_like(folder), escape="\\"))
        allowed = {str(r[0]) for r in q.all()}
    rows = []
    for mid, score in ranked:
        found = by_id.get(mid)
        if not found:
            continue
        msg, session_name = found
        if allowed is not None and str(msg.session_id) not in allowed:
            continue
        if (session_name or "").startswith("SFT trace batch"):
            continue
        if after_dt is not None and (msg.timestamp is None or msg.timestamp < after_dt):
            continue
        if before_dt is not None and (msg.timestamp is None or msg.timestamp >= before_dt):
            continue
        rows.append((msg, session_name, f"[≈{score:.2f}] " + _snippet(msg.content or "", "")))
        if len(rows) >= limit:
            break
    return _rows_to_results(db, rows, query, context_messages, after_dt, before_dt)


def _search_literal(db, query, limit, owner, include_archived, context_messages, restrict_owner,
                    include_legacy_owner, folder, after_dt, before_dt) -> list[SessionSearchResult]:
    """FTS5 hits first, then LIKE matches, deduplicated (LIKE alone without the FTS table)."""
    fts_results = _search_fts(
        db,
        query,
        limit,
        owner,
        include_archived,
        context_messages,
        restrict_owner,
        include_legacy_owner,
        folder,
        after_dt,
        before_dt,
    )
    if fts_results is not None:
        like_results = _search_like(
            db,
            query,
            limit,
            owner,
            include_archived,
            context_messages,
            restrict_owner,
            include_legacy_owner,
            folder,
            after_dt,
            before_dt,
        )
        merged: list[SessionSearchResult] = []
        seen: set[str] = set()
        for result in [*fts_results, *like_results]:
            if result.message_id in seen:
                continue
            seen.add(result.message_id)
            merged.append(result)
            if len(merged) >= limit:
                break
        return merged
    return _search_like(
        db,
        query,
        limit,
        owner,
        include_archived,
        context_messages,
        restrict_owner,
        include_legacy_owner,
        folder,
        after_dt,
        before_dt,
    )
