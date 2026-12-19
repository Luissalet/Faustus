"""Unified search across every kind of thing the owner owns.

Ctrl+K only searches conversations today (``src.session_search`` /
``GET /api/search``). That leaves brain notes, quick notes, documents,
gallery photos, skills and board issues each behind their own search box,
so finding "that thing about X" means guessing which screen it lives on
first. This module fans one query out to every source's *existing* internal
search/list function (never an HTTP round trip), runs them concurrently
with a shared deadline so one slow or broken source can't stall the
rest, and mixes the results into a single ranked list.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import re
import time
import urllib.parse
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

SOURCES: Tuple[str, ...] = (
    "chats", "brain", "notes", "documents", "gallery", "skills", "board",
    "projects", "settings",
)

_DEFAULT_TIME_BUDGET = 3.0
_BOARD_PROJECT_CAP = 5


# ---------------------------------------------------------------------------
# Shaping helpers
# ---------------------------------------------------------------------------

def _snippet(text: str, limit: int = 240) -> str:
    """Whitespace-collapsed, hard-capped preview text."""
    collapsed = re.sub(r"\s+", " ", text or "").strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)].rstrip() + "…"


def _result(*, source: str, id_: Any, title: str, snippet: str, url: str,
            when: Optional[str]) -> Dict[str, Any]:
    return {
        "type": source,
        "id": str(id_ if id_ is not None else ""),
        "title": title or "",
        "snippet": _snippet(snippet),
        "url": url,
        "when": when,
        "score": 0.0,  # filled in by `_mix`
    }


# ---------------------------------------------------------------------------
# Per-source adapters — each calls straight into the existing internal
# function its own route uses, owner-scoped exactly the same way.
# ---------------------------------------------------------------------------

def _chats(owner: Optional[str], q: str, limit: int, *, after: str = "",
           before: str = "") -> List[Dict[str, Any]]:
    """`routes/chat_routes.py` GET /api/search -> `src.session_search`.
    `after`/`before` bound the message time (verbatim transcripts as of a date)."""
    from src.session_search import search_session_messages

    bounds = {k: v for k, v in (("after", after), ("before", before)) if v}
    hits = search_session_messages(
        q, limit=limit, owner=owner, restrict_owner=owner is not None,
        include_legacy_owner=False, **bounds,
    )
    out: List[Dict[str, Any]] = []
    for hit in hits:
        row = hit.to_dict()
        session_id = str(row.get("session_id") or "")
        message_id = str(row.get("message_id") or "")
        url = f"/studio?s={urllib.parse.quote(session_id, safe='')}"
        if message_id:
            url += f"&m={urllib.parse.quote(message_id, safe='')}"
        out.append(_result(
            source="chats", id_=message_id,
            title=row.get("session_name") or "Untitled",
            snippet=row.get("content_snippet") or "",
            url=url, when=row.get("timestamp"),
        ))
    return out


def _clean_brain_snippet(text: str) -> str:
    """The brain's snippets carry its own markup: `[match]` highlights and
    `%% faustus:generated ... %%` sync comments. A search row wants text."""
    text = re.sub(r"%%.*?(?:%%|$)", " ", text or "", flags=re.S)
    return re.sub(r"\[([^\[\]]{1,120})\]", r"\1", text)


def _brain(owner: Optional[str], q: str, limit: int) -> List[Dict[str, Any]]:
    """`routes/brain_routes.py` GET /api/brain/search -> `src.brain.notes.search`."""
    from src.brain import notes

    rows = notes.search(owner or "", q, limit=limit)
    out: List[Dict[str, Any]] = []
    for row in rows:
        path = str(row.get("path") or "")
        title = row.get("title") or path or "Note"
        url = f"/brain?note={urllib.parse.quote(path, safe='')}"
        out.append(_result(
            source="brain", id_=path, title=title,
            snippet=_clean_brain_snippet(row.get("snippet") or ""), url=url, when=None,
        ))
    return out


def _match_excerpt(text: str, folded: str, match: str, limit: int = 240) -> str:
    """Keep a late hit visible in the compact card, preserving original spelling."""
    offset = folded.find(match)
    if len(folded) != len(text) and offset > 0:
        # Case folding can expand a single character (e.g. ß → ss).
        consumed = 0
        for index, char in enumerate(text):
            consumed += len(char.casefold())
            if consumed > offset:
                offset = index
                break
    start = max(0, offset - min(24, max(0, limit - len(match))))
    end = start + limit
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def _notes(owner: Optional[str], q: str, limit: int) -> List[Dict[str, Any]]:
    """Match all words across the note's visible fields in the list's order."""
    from core.database import Note, SessionLocal

    terms = tuple(dict.fromkeys(q.casefold().split()))
    db = SessionLocal()
    try:
        query = db.query(
            Note.id, Note.title, Note.content, Note.items, Note.label, Note.updated_at
        ).filter(Note.archived == False)  # noqa: E712
        if owner is not None:
            query = query.filter(Note.owner == owner)
        rows = query.order_by(
            Note.pinned.desc(), Note.sort_order.asc(), Note.updated_at.desc(), Note.id.asc()
        ).yield_per(32)

        out: List[Dict[str, Any]] = []
        for note in rows:
            title = note.title or ""
            item_texts: List[str] = []
            if note.items:
                try:
                    items = json.loads(note.items)
                    if isinstance(items, list):
                        item_texts = [
                            str(it.get("text") or "") for it in items
                            if isinstance(it, dict)
                        ]
                except (TypeError, ValueError):
                    item_texts = []
            folded_title = title.casefold()
            needed = [term for term in terms if term not in folded_title]
            # Prefer a matching list item over a long goal description.
            # Only visible text participates, never JSON keys or item IDs.
            fields = [*item_texts, note.content or "", note.label or ""]
            snippet = ""
            best = 0
            remaining = set(needed)
            for field in fields:
                if best == len(needed):
                    break
                folded = field.casefold()
                matches = [term for term in needed if term in folded]
                remaining.difference_update(matches)
                if len(matches) > best:
                    best = len(matches)
                    snippet = _match_excerpt(field, folded, max(matches, key=len))
            if remaining:
                continue
            if not needed:
                snippet = note.content or " ".join(item_texts) or note.label or ""
            out.append(_result(
                source="notes", id_=note.id, title=title or "(untitled note)",
                snippet=snippet, url=f"/notes?n={urllib.parse.quote(note.id, safe='')}",
                when=note.updated_at.isoformat() if note.updated_at else None,
            ))
            if len(out) >= limit:
                break
        return out
    finally:
        db.close()


def _documents(owner: Optional[str], q: str, limit: int) -> List[Dict[str, Any]]:
    """`routes/document/document_routes.py` GET /api/documents/library
    (search param), scoped with the same `_owner_session_filter`."""
    from src.document_search import document_preview, filter_document_terms
    from core.database import Document, SessionLocal
    from routes.document.document_helpers import _owner_session_filter

    db = SessionLocal()
    try:
        query = db.query(Document).filter(Document.is_active == True)  # noqa: E712
        query = query.filter(
            (Document.archived == False) | (Document.archived.is_(None))  # noqa: E712
        )
        query = _owner_session_filter(query, owner)
        query = filter_document_terms(query, q)
        rows = query.order_by(Document.updated_at.desc(), Document.id.asc()).limit(limit).all()
        out: List[Dict[str, Any]] = []
        for doc in rows:
            out.append(_result(
                source="documents", id_=doc.id, title=doc.title or "Untitled document",
                snippet=document_preview(doc.current_content, q, title=doc.title, limit=240),
                url=f"/studio?doc={doc.id}",
                when=doc.updated_at.isoformat() if doc.updated_at else None,
            ))
        return out
    finally:
        db.close()


def _gallery_excerpt(img, title: str, terms: tuple[str, ...]) -> str:
    """Show matching tags and context for terms not visible in the title."""
    visible = title[:80].casefold()
    needed = {term.casefold() for term in terms if term.casefold() not in visible}
    excerpts = []
    # Reserve room for separators and ellipses within the 240 character preview.
    width = 224 // max(1, min(len(needed), 5))
    for key in ("tags", "ai_tags", "caption", "filename", "prompt"):
        if not needed:
            break
        field = getattr(img, key)
        if not field:
            continue
        folded = field.casefold()
        matches = [term for term in needed if term in folded]
        if not matches:
            continue
        if key in ("tags", "ai_tags") and not any("," in term for term in matches):
            field = ", ".join(tag.strip() for tag in field.split(",")
                              if any(term in tag.casefold() for term in matches))
            folded = field.casefold()
        match = max(matches, key=lambda term: (len(term), term))
        excerpts.append(_match_excerpt(field, folded, match, limit=width))
        needed.difference_update(matches)
    return " · ".join(excerpts) or img.filename or img.tags or ""


def _gallery(owner: Optional[str], q: str, limit: int) -> List[Dict[str, Any]]:
    """Use the same visible fields, scope and ordering as the gallery grid."""
    from core.database import GalleryImage, SessionLocal
    from routes.gallery.gallery_helpers import _filter_gallery_terms, _gallery_terms, _owner_filter

    terms = _gallery_terms(q)
    db = SessionLocal()
    try:
        query = db.query(
            GalleryImage.id, GalleryImage.caption, GalleryImage.filename, GalleryImage.prompt,
            GalleryImage.tags, GalleryImage.ai_tags, GalleryImage.created_at,
        ).filter(GalleryImage.is_active.is_(True))
        query = _filter_gallery_terms(_owner_filter(query, owner), terms)
        rows = query.order_by(GalleryImage.created_at.desc(), GalleryImage.id.desc()).limit(limit)
        out: List[Dict[str, Any]] = []
        for img in rows:
            title = img.caption or img.prompt or img.filename or "Image"
            snippet = _gallery_excerpt(img, title, terms)
            out.append(_result(
                source="gallery", id_=img.id, title=title, snippet=snippet,
                url=f"/library?type=imagen&img={urllib.parse.quote(img.id, safe='')}",
                when=img.created_at.isoformat() if img.created_at else None,
            ))
        return out
    finally:
        db.close()


def _skills(owner: Optional[str], q: str, limit: int) -> List[Dict[str, Any]]:
    """`routes/skills_routes.py` POST /api/skills/search ->
    `skills_manager.get_relevant_skills`."""
    from src.constants import DATA_DIR
    from services.memory.skills import SkillsManager

    manager = SkillsManager(DATA_DIR)
    skills = manager.load(owner=owner)
    matches = manager.get_relevant_skills(q, skills, max_items=limit)
    out: List[Dict[str, Any]] = []
    for sk in matches:
        name = str(sk.get("name") or "")
        out.append(_result(
            source="skills", id_=name, title=name or "Skill",
            snippet=sk.get("description") or "",
            url=f"/skills?skill={urllib.parse.quote(name, safe='')}",
            when=sk.get("last_used"),
        ))
    return out


def _board(owner: Optional[str], q: str, limit: int) -> List[Dict[str, Any]]:
    """List the owner's projects (`services.projects.get_store`, capped to a
    few) and filter each one's issues with the same `q` filter
    `GET /api/projects/{project_id}/board/issues` uses
    (`src.project_board.list_issues`)."""
    from services.projects import get_store
    from src import project_board

    projects = get_store().list(owner=owner)[:_BOARD_PROJECT_CAP]
    out: List[Dict[str, Any]] = []
    for project in projects:
        project_id = str(project.get("id") or "")
        if not project_id:
            continue
        try:
            issues, _next_cursor = project_board.list_issues(project_id, q=q, limit=limit)
        except Exception as exc:  # noqa: BLE001 - one bad project must not sink the rest
            logger.debug("unified_search: board issues failed for %s: %s", project_id, exc)
            continue
        for issue in issues:
            issue_id = str(issue.get("id") or "")
            title = issue.get("title") or issue_id
            out.append(_result(
                source="board", id_=issue_id, title=title, snippet=title,
                url=f"/projects/{project_id}?tab=board&issue={issue_id}",
                when=issue.get("updated_at"),
            ))
            if len(out) >= limit:
                return out[:limit]
    return out[:limit]


def _tokens_match(q: str, *fields: Any) -> bool:
    """Every whitespace-separated token of ``q`` appears in one of ``fields``
    (case-insensitive), the same rule the settings filter in Studio uses."""
    hay = " ".join(str(f or "") for f in fields).casefold()
    toks = [t for t in (q or "").casefold().split() if t]
    return bool(toks) and all(t in hay for t in toks)


def _projects(owner: Optional[str], q: str, limit: int) -> List[Dict[str, Any]]:
    """The owner's projects (`services.projects.get_store().list`, as
    `GET /api/projects`) whose name, folder, instructions or workspace path
    match every token; archived projects last."""
    from services.projects import get_store

    rows = [p for p in get_store().list(owner=owner)
            if _tokens_match(q, p.get("name"), p.get("folder"), p.get("instructions"), p.get("workspace"))]
    rows.sort(key=lambda p: (bool(p.get("archived")), not bool(p.get("pinned")), -float(p.get("updated_at") or 0)))
    out: List[Dict[str, Any]] = []
    for project in rows[:limit]:
        project_id = str(project.get("id") or "")
        snippet = project.get("instructions") or project.get("workspace") or project.get("folder") or ""
        updated = project.get("updated_at")
        when = None
        if isinstance(updated, (int, float)) and updated > 0:
            when = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(float(updated)))
        out.append(_result(
            source="projects", id_=project_id, title=project.get("name") or project_id,
            snippet=snippet, url=f"/projects/{urllib.parse.quote(project_id, safe='')}", when=when,
        ))
    return out


def _settings(owner: Optional[str], q: str, limit: int) -> List[Dict[str, Any]]:
    """Agent, browser and desktop options described by the server schema
    (`src.agent_settings_schema`, `GET /api/agent/settings/schema`): key,
    label, help and group title. Each hit opens Settings > Agent filtered to
    that key."""
    from src import agent_settings_schema as schema

    out: List[Dict[str, Any]] = []
    for group in schema.GROUPS:
        title = str(group.get("title") or "")
        for field in group.get("fields") or []:
            key = str(field.get("key") or "")
            if not _tokens_match(q, key, field.get("label"), field.get("help"), title):
                continue
            out.append(_result(
                source="settings", id_=key, title=str(field.get("label") or key),
                snippet=f"{title} · {key} — {field.get('help') or ''}",
                url=f"/settings?s=agent&q={urllib.parse.quote(key, safe='')}", when=None,
            ))
            if len(out) >= limit:
                return out
    return out


_SOURCE_FUNCS = {
    "chats": _chats,
    "brain": _brain,
    "notes": _notes,
    "documents": _documents,
    "gallery": _gallery,
    "skills": _skills,
    "board": _board,
    "projects": _projects,
    "settings": _settings,
}


# ---------------------------------------------------------------------------
# Ranking — reciprocal rank fusion with a title-match boost
# ---------------------------------------------------------------------------

def _mix(per_source: Dict[str, List[Dict[str, Any]]], query: str) -> List[Dict[str, Any]]:
    needle = query.casefold()
    scored: List[Dict[str, Any]] = []
    for rows in per_source.values():
        for rank, row in enumerate(rows):
            score = 1.0 / (rank + 1)
            if needle and needle in (row.get("title") or "").casefold():
                score += 0.5
            row = dict(row)
            row["score"] = round(score, 6)
            scored.append(row)
    # `list.sort` is stable, so equal scores keep their (source, rank)
    # insertion order rather than being reshuffled.
    scored.sort(key=lambda r: r["score"], reverse=True)
    return scored


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def search(
    owner: Optional[str],
    q: str,
    types: Optional[Iterable[str]] = None,
    limit: int = 8,
    *,
    time_budget: float = _DEFAULT_TIME_BUDGET,
    after: str = "",
    before: str = "",
) -> Dict[str, Any]:
    """Search every requested source concurrently and return one ranked list.

    ``types`` unknown to :data:`SOURCES` are silently dropped; ``None``
    means every source. An empty/whitespace query returns immediately
    without calling any source. All sources share one wait budget in seconds.
    """
    started = time.monotonic()
    query = (q or "").strip()

    if types is None:
        wanted: List[str] = list(SOURCES)
    else:
        wanted = [t for t in dict.fromkeys(types) if t in _SOURCE_FUNCS]

    counts: Dict[str, int] = {}
    errors: Dict[str, str] = {}

    if not query or not wanted:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return {
            "query": q, "results": [], "counts": counts, "errors": errors,
            "elapsed_ms": elapsed_ms,
        }

    cap = max(1, int(limit or 8))
    per_source: Dict[str, List[Dict[str, Any]]] = {}

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(wanted))
    try:
        futures = {
            (pool.submit(_SOURCE_FUNCS[name], owner, query, cap, after=after, before=before)
             if name == "chats" and (after or before)
             else pool.submit(_SOURCE_FUNCS[name], owner, query, cap)): name
            for name in wanted
        }
        # Freeze the set at the deadline. Waiting on each future separately
        # would give later sources more time and multiply the caller's wait.
        remaining = max(0.0, time_budget - (time.monotonic() - started))
        done, _ = concurrent.futures.wait(futures, timeout=remaining)
        for future, name in futures.items():  # Stable order for tied scores.
            if future not in done:
                errors[name] = f"timed out after {time_budget:g}s"
                counts[name] = 0
                continue
            try:
                rows = future.result()
            except Exception as exc:  # noqa: BLE001 - one bad source must not sink the rest
                logger.warning("unified_search: source %r failed: %s", name, exc)
                errors[name] = str(exc)[:200] or exc.__class__.__name__
                counts[name] = 0
                continue
            rows = list(rows)[:cap]
            per_source[name] = rows
            counts[name] = len(rows)
    finally:
        # Don't block on a source whose thread is still running past its own
        # timeout — a genuinely slow source stays slow in the background
        # (best-effort cleanup by the interpreter's own atexit join) rather
        # than stalling every future call that shares this thread pool.
        pool.shutdown(wait=False, cancel_futures=True)

    results = _mix(per_source, query)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return {
        "query": q,
        "results": results,
        "counts": counts,
        "errors": errors,
        "elapsed_ms": elapsed_ms,
    }


__all__ = ["SOURCES", "search"]
