"""What happens to a piece in the morning: keep it where it belongs, discard it, carry on with it, or take that back."""
from __future__ import annotations

import logging
import re
import time
import uuid
from typing import Any, Dict, List, Optional

from src import family_taste, model_line

from . import edits, family, store

logger = logging.getLogger(__name__)

DECISIONS = ("keep", "discard", "continue", "undo")


class DecisionError(Exception):
    """A decision that cannot be carried out, worded for whoever made it."""

    def __init__(self, message: str, code: str = "refused"):
        super().__init__(message)
        self.code = code


def decide(owner: str, piece_id: str, decision: str, *, reason: str = "", changes: Optional[List[Any]] = None) -> Dict[str, Any]:
    """Carry out a decision and answer `{piece, result}`. `changes` keeps only those of the piece (their numbers)."""
    piece = store.piece(owner, piece_id)
    if piece is None:
        raise DecisionError("There is no piece with that id", "not_found")
    if decision not in DECISIONS:
        raise DecisionError(f"decision is one of {', '.join(DECISIONS)}")
    state = piece["state"]
    if decision == "undo":
        if state not in ("kept", "discarded", "continued"):
            raise DecisionError("There is no decision to take back", "nothing")
        result = _visits().decide(owner, piece, "undo", "") if piece["kind"] == "visit" else _undo(owner, piece)
        piece.update({"state": "ready", "decided_at": None, "decision": None, "applied": None})
        store.forget_lesson(owner, piece_id=piece_id)
        if not piece.get("proposal") and piece["kind"] not in ("visit", "conversion"):
            family_taste.tell(piece_id, [])
        store.save_piece(piece)
        model_line.served(piece_id)
        return {"piece": piece, "result": result}
    if state in ("kept", "discarded") and decision != "continue":
        if state == {"keep": "kept", "discard": "discarded"}[decision]:
            return {"piece": piece, "result": piece.get("applied") or {}}
        raise DecisionError("That piece was already decided; take the decision back first", "decided")
    if state not in ("ready", "kept", "discarded", "continued"):
        raise DecisionError("That piece is not finished", "not_ready")
    if piece["kind"] == "visit":
        applied = _visits().decide(owner, piece, decision, reason) or {}
        piece.update({"state": {"keep": "kept", "discard": "discarded"}.get(decision, "continued" if state == "ready" else state), "applied": applied})
    elif decision == "keep":
        applied = _keep(owner, piece, _numbers(piece, changes))
        piece.update({"state": "kept", "applied": applied})
    elif decision == "discard":
        if piece.get("proposal"):
            _proposal(piece, {"discard": "all", "why": str(reason or "")[:400]})
        applied = {"kind": "nothing"}
        if piece["kind"] == "conversion":
            applied = _take_out(piece, piece["made"])
        piece.update({"state": "discarded", "applied": applied})
    else:
        applied = _continue(owner, piece)
        piece.update({"state": "continued" if state == "ready" else state, "applied": {**(piece.get("applied") or {}), **applied}})
    piece.update({"decided_at": time.time(), "decision": {"what": decision, "reason": str(reason or "").strip()[:400],
                                                          "changes": _numbers(piece, changes) if changes else None}})
    store.save_piece(piece)
    if decision in ("keep", "discard"):
        model_line.served(piece_id, **({"kept": len(_numbers(piece, changes) or []) or 1} if decision == "keep" else {"discarded": 1}))
        store.add_lesson(owner, verdict="kept" if decision == "keep" else "discarded", key=piece["key"], title=piece["title"],
                         about=piece.get("summary") or "", why=reason, source=piece["source"], kind=piece["kind"], piece_id=piece_id)
        if not piece.get("proposal") and piece["kind"] not in ("visit", "conversion"):       # a proposal tells it from its app
            from .make import _sections
            text = "" if piece.get("edits") else store.read_file(piece_id, piece.get("file") or "") or ""
            whole = _sections(text, piece["title"]) if (piece.get("language") or "markdown") == "markdown" else [(piece["title"], text)]
            family_taste.tell(piece_id, family_taste.piece_cases(piece, kept=decision == "keep", only=_numbers(piece, changes), why=str(reason or "").strip()[:400], parts=whole),
                              title=piece["title"])
    return {"piece": piece, "result": applied}


def _take_out(piece: Dict[str, Any], made: Dict[str, Any]) -> Dict[str, Any]:
    """Remove a thing the night made in an app. One that has been changed since stays, and one its app cannot remove is only named."""
    from src.night import convert
    done = convert.remove(made, piece.get("finished") or piece["created"])
    if done["ok"]:
        return {"kind": "removed", "uri": made.get("uri")}
    if done.get("code") == "unsupported":
        return {"kind": "left", "uri": made.get("uri"), "open": made.get("open"), "note": done["error"]}
    raise DecisionError(done["error"], str(done.get("code") or "app"))


def settled(owner: str, piece: Dict[str, Any]) -> Dict[str, Any]:
    """A piece whose changes were decided one by one where the app or the front page shows its proposal is a decided piece."""
    if piece["state"] != "ready" or not piece.get("proposal"):
        return piece
    found = family.proposal(piece["proposal"]["app"], piece["proposal"]["id"], timeout=5) or {}
    states = [str(c.get("status") or "pending") for c in found.get("changes") or [] if isinstance(c, dict)]
    if not states or "pending" in states:
        return piece
    kept = states.count("kept")
    piece.update({"state": "kept" if kept else "discarded", "decided_at": time.time(), "decision": {"what": "keep" if kept else "discard", "reason": "", "changes": None},
                  "applied": {"kind": "app", "uri": piece["proposal"]["uri"], "kept": kept, "stale": states.count("stale")} if kept else {"kind": "nothing"}})
    store.save_piece(piece)
    model_line.served(piece["id"], kept=kept, discarded=states.count("discarded"))
    store.add_lesson(owner, verdict="kept" if kept else "discarded", key=piece["key"], title=piece["title"], about=piece.get("summary") or "", why="",
                     source=piece["source"], kind=piece["kind"], piece_id=piece["id"])
    return piece


def _visits() -> Any:
    from src.test_users import night as visits
    return visits


def _numbers(piece: Dict[str, Any], changes: Optional[List[Any]]) -> Optional[List[int]]:
    if not changes:
        return None
    known = {c["n"]: c["n"] for c in piece.get("changes") or []}
    known.update({c["id"]: c["n"] for c in piece.get("changes") or [] if c.get("id")})
    known.update({str(n): n for n in list(known.values())})
    wanted = [known[c] for c in changes if c in known]
    if not wanted:
        raise DecisionError("None of those changes belong to this piece")
    return sorted(set(wanted))


def _proposal(piece: Dict[str, Any], body: Dict[str, Any], *, undo: bool = False) -> Dict[str, Any]:
    ref = piece["proposal"]
    answer = family.decide_proposal(ref["app"], ref["id"], {**body, "by": "person"}, undo=undo)
    if not answer.get("ok"):
        raise DecisionError(f"{piece['ref'].get('app_name') or ref['app']}: {answer.get('error') or answer.get('code') or 'it did not answer'}", "app")
    return answer


def _keep(owner: str, piece: Dict[str, Any], only: Optional[List[int]]) -> Dict[str, Any]:
    ref, form = piece["ref"], (piece.get("brief") or {}).get("form")
    if piece["kind"] == "conversion":
        return {"kind": "app", **{k: piece["made"].get(k) for k in ("uri", "open", "title")}}
    if piece.get("proposal"):
        ids = [c["id"] for c in piece["changes"] if c.get("id") and (only is None or c["n"] in only)]
        answer = _proposal(piece, {"keep": ids if only else "all"})
        return {"kind": "app", "uri": piece["proposal"]["uri"], "kept": len(answer.get("kept") or []) + len(answer.get("also_kept") or []),
                "stale": len(answer.get("stale") or [])}
    text = store.read_file(piece["id"], piece["file"]) or ""
    if piece.get("edits") and ref.get("document_id"):
        return _keep_edits(owner, piece, [c for c in piece["edits"] if only is None or c["n"] in only])
    if only and not piece.get("edits") and (piece.get("language") or "markdown") == "markdown":
        from src.night import make
        text = make.only_sections(text, only)
    if form == "deck":
        made = family.convert({"text": as_slides(text), "to": "deck", "title": piece["title"]})
        if made["ok"]:
            result = made["result"]
            return {"kind": "app", "uri": result.get("uri"), "open": result.get("open"), "title": result.get("title") or piece["title"],
                    "revision": result.get("revision"), "at": time.time()}
        logger.info("night: the deck stays as a document: %s", made.get("error"))
    session_id = _alive_session(owner, ref.get("session_id"))
    if form == "reply" and session_id:
        return {"kind": "message", "session_id": session_id, "url": f"/studio?s={session_id}", "message": _say(session_id, piece, text.strip())}
    done = _new_document(owner, piece["title"], piece.get("language") or "markdown", text, session_id)
    if ref.get("assignment_id"):
        from src import assignments
        try:
            assignments.record(ref["assignment_id"], str(ref["step_id"]), {"document_id": done["document_id"], "title": piece["title"], "text": text[:200_000]},
                               owner=owner, note=piece.get("summary") or "")
            done["assignment_id"] = ref["assignment_id"]
        except assignments.AssignmentError as exc:
            done["note"] = str(exc)
    if session_id and piece["key"].startswith("chat:"):
        _say(session_id, piece, piece.get("summary") or piece["title"])
    return done


_NOTES = re.compile(r"^(?:\*\*)?(Notas|Notes)\s*:(?:\*\*)?", re.M)


def as_slides(text: str) -> str:
    """A deck as the family's presentations app reads Markdown: one `#` heading a slide, and what to say as a comment."""
    slides = []
    for part in re.split(r"^(?=##? )", text, flags=re.M):
        part = re.sub(r"^## ", "# ", part.strip())
        if not part:
            continue
        found = _NOTES.search(part)
        notes = part[found.end():].strip().replace("-->", "→") if found else ""
        body = part[:found.start()].strip() if found else part
        slides.append(body + (f"\n\n<!-- {found.group(1)}: {notes} -->" if notes else ""))
    return "\n\n".join(slides) + "\n"


# -- documents and chats --------------------------------------------------------

def _keep_edits(owner: str, piece: Dict[str, Any], changes: List[Dict[str, Any]]) -> Dict[str, Any]:
    from core.database import Document, get_db_session
    ref = piece["ref"]
    with get_db_session() as db:
        doc = db.query(Document).filter(Document.id == ref["document_id"]).first()
        if doc is None or (owner and doc.owner and doc.owner != owner):
            text = store.read_file(piece["id"], piece["file"]) or ""
            return {**_new_document(owner, piece["title"], piece["language"], text, None), "note": "el documento ya no existe; se guarda como nuevo"}
        before, session_id = doc.current_content or "", doc.session_id
        text, placed, lost = edits.merge(before, changes)
        if not placed:
            raise DecisionError("The document has changed so much that none of the changes fit any more", "moved")
        version = _write(db, doc, text, f"Turno de noche: {piece['title']}"[:200])
        title = doc.title
    return {"kind": "document", "document_id": ref["document_id"], "title": title, "version": version, "placed": placed, "lost": lost,
            "url": _document_url(ref["document_id"], session_id)}


def _write(db: Any, doc: Any, text: str, summary: str) -> int:
    from core.database import DocumentVersion
    doc.version_count = (doc.version_count or 1) + 1
    doc.current_content = text
    db.add(DocumentVersion(id=str(uuid.uuid4()), document_id=doc.id, version_number=doc.version_count, content=text, summary=summary, source="ai"))
    db.commit()
    return doc.version_count


def _document_url(document_id: str, session_id: Optional[str]) -> str:
    return f"/studio?s={session_id}&doc={document_id}" if session_id else f"/documents/{document_id}"


def _new_document(owner: str, title: str, language: str, text: str, session_id: Optional[str]) -> Dict[str, Any]:
    from core.database import Document, DocumentVersion, Session, get_db_session
    from src.owner_identity import effective_storage_owner
    ident = str(uuid.uuid4())
    with get_db_session() as db:
        session = db.query(Session).filter(Session.id == session_id).first() if session_id else None
        db.add(Document(id=ident, session_id=session.id if session else None, title=title, language=language, current_content=text, version_count=1,
                        is_active=True, owner=(session.owner if session else None) or effective_storage_owner(owner or None)))
        db.add(DocumentVersion(id=str(uuid.uuid4()), document_id=ident, version_number=1, content=text, summary="Turno de noche", source="ai"))
        db.commit()
    return {"kind": "document", "document_id": ident, "title": title, "version": 1, "new": True, "url": _document_url(ident, session_id)}


def _alive_session(owner: str, session_id: Any) -> Optional[str]:
    if not session_id:
        return None
    from core.database import Session, get_db_session
    with get_db_session() as db:
        row = db.query(Session).filter(Session.id == str(session_id)).first()
        return row.id if row is not None and (not owner or not row.owner or row.owner == owner) else None


def _say(session_id: str, piece: Dict[str, Any], text: str) -> bool:
    """Leave the piece's words in the conversation it came from."""
    try:
        from core.models import ChatMessage
        from src.ai_interaction import get_session_manager
        get_session_manager().add_message(session_id, ChatMessage(role="assistant", content=text,
                                                                  metadata={"source": "night_shift", "night_piece": piece["id"]}))
        return True
    except Exception:  # noqa: BLE001 - the document is kept either way
        logger.warning("night: could not write in the conversation %s", session_id, exc_info=True)
        return False


def _unsay(session_id: str, piece_id: str) -> None:
    import json
    from core.database import ChatMessage, get_db_session
    with get_db_session() as db:
        for m in db.query(ChatMessage).filter(ChatMessage.session_id == session_id, ChatMessage.role == "assistant"):
            try:
                mine = json.loads(m.meta_data or "{}").get("night_piece") == piece_id
            except (ValueError, AttributeError):
                mine = False
            if mine:
                db.delete(m)
        db.commit()
    try:
        from src.ai_interaction import get_session_manager
        session = get_session_manager().sessions.get(session_id)
        if session is not None:
            session.history[:] = [m for m in session.history if (getattr(m, "metadata", None) or {}).get("night_piece") != piece_id]
            session.message_count = len(session.history)
    except Exception:  # noqa: BLE001 - it is read again from the database
        logger.debug("night: cached conversation not refreshed", exc_info=True)


def _continue(owner: str, piece: Dict[str, Any]) -> Dict[str, Any]:
    """The piece open in a conversation, to go on with it. What the person has stays as it was."""
    if piece["kind"] == "conversion":
        return {"kind": "app", **{k: piece["made"].get(k) for k in ("uri", "open", "title")}}
    if piece.get("proposal"):
        ref = piece["proposal"]
        return {"kind": "app", "uri": f"{ref['uri']}#proposal:{ref['id']}"}
    applied = piece.get("applied") or {}
    if applied.get("url") and applied.get("kind") in ("document", "message"):
        return {"url": applied["url"]}
    session_id = _alive_session(owner, piece["ref"].get("session_id"))
    if not session_id:
        from src.todo_agent import _create_session
        session_id = _create_session(owner or None, "", "", {})
        from core.database import Session, get_db_session
        with get_db_session() as db:
            row = db.query(Session).filter(Session.id == session_id).first()
            if row is not None:
                row.name = piece["title"][:120]
                db.commit()
    text = store.read_file(piece["id"], piece["file"]) or ""
    made = _new_document(owner, piece["title"], piece.get("language") or "markdown", text, session_id)
    return {**made, "session_id": session_id, "draft": True}


def _undo(owner: str, piece: Dict[str, Any]) -> Dict[str, Any]:
    applied, state = piece.get("applied") or {}, piece["state"]
    if piece.get("proposal") and state != "continued":
        _proposal(piece, {}, undo=True)
        return {"kind": "app", "uri": piece["proposal"]["uri"]}
    if applied.get("kind") == "removed":
        raise DecisionError("It was taken out of its app", "gone")
    if state == "discarded" or piece["kind"] == "conversion":
        return {"kind": "nothing"}
    if applied.get("kind") == "app":
        done = _take_out({**piece, "finished": applied.get("at") or piece.get("decided_at")}, applied)
        if done["kind"] == "left":
            raise DecisionError(done["note"], "app")
        return done
    ref = piece["ref"]
    if applied.get("document_id"):
        from core.database import Document, DocumentVersion, get_db_session
        with get_db_session() as db:
            doc = db.query(Document).filter(Document.id == applied["document_id"]).first()
            if doc is not None:
                if doc.version_count != applied.get("version"):
                    raise DecisionError("The document was edited afterwards; go back from its version history", "edited")
                if applied.get("new"):
                    doc.archived, doc.is_active = True, False
                    db.commit()
                else:
                    old = db.query(DocumentVersion).filter(DocumentVersion.document_id == doc.id,
                                                           DocumentVersion.version_number == doc.version_count - 1).first()
                    if old is None:
                        raise DecisionError("The previous version is not kept", "gone")
                    _write(db, doc, old.content, "Deshace el turno de noche")
    session_id = applied.get("session_id") or (ref.get("session_id") if piece["key"].startswith("chat:") else None)
    if session_id:
        _unsay(str(session_id), piece["id"])
    return {"kind": "undone"}


# -- what the front page reads -----------------------------------------------------

_KINDS = {"document": ("Documento", "Document"), "reply": ("Respuesta", "Reply"), "deck": ("Presentación", "Presentation"), "csv": ("Tabla", "Table"),
          "html": ("Página", "Page"), "python": ("Código", "Code"), "javascript": ("Código", "Code"), "app": ("Cambios", "Changes")}


def _label(piece: Dict[str, Any]) -> Dict[str, str]:
    if piece["kind"] == "conversion":
        label = piece.get("label") or {}
        return {"es": label.get("es") or "Conversión", "en": label.get("en") or "Conversion"}
    if piece.get("proposal"):
        es, en = _KINDS["app"]
    elif piece.get("edits"):
        es, en = "Documento completado", "Document completed"
    else:
        es, en = _KINDS.get((piece.get("brief") or {}).get("form") or "document", _KINDS["document"])
    return {"es": es, "en": en}


def _what(changes: List[Dict[str, Any]]) -> Dict[str, str]:
    added = [c for c in changes if c["kind"] == "added"]
    changed = [c for c in changes if c["kind"] == "changed"]
    removed = [c for c in changes if c["kind"] == "removed"]
    es, en = [], []
    for rows, one_es, one_en in ((added, "escribe", "writes"), (changed, "cambia", "changes"), (removed, "quita", "removes")):
        if rows:
            names = list(dict.fromkeys(c["where"] for c in rows if c["where"]))
            shown = ", ".join(f"«{n}»" for n in names[:3]) + (f" y {len(names) - 3} más" if len(names) > 3 else "")
            es.append(f"{one_es} {shown}")
            en.append(f"{one_en} " + ", ".join(f"“{n}”" for n in names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else ""))
    return {"es": "; ".join(es), "en": "; ".join(en)}


def view(piece: Dict[str, Any], *, full: bool = False) -> Dict[str, Any]:
    """A piece as the front page, the tools and Studio read it."""
    ref, state, ident = piece["ref"], piece["state"], piece["id"]
    text = store.read_file(ident, piece["file"]) if piece.get("file") else None
    changes = piece.get("changes") or []
    new = "\n\n".join(c.get("after") or "" for c in changes) if piece.get("edits") or piece.get("proposal") else text or ""
    import os
    picture = os.path.exists(os.path.join(store.folder(ident), "preview.png"))
    base = f"/api/night-shift/deliveries/{ident}"
    out = {
        "id": ident, "night": piece["day"], "state": state, "title": piece["title"], "summary": piece.get("summary") or "",
        "kind": "app" if piece.get("proposal") else (piece.get("brief") or {}).get("form") or "document", "kind_label": _label(piece),
        "why": piece.get("why") or {}, "asked": bool(piece.get("mark_id")), "mark": piece.get("mark_id") or None,
        "thing": {"title": ref.get("document_title") or piece.get("source_title") or piece["title"], "source": piece["source"], "app": ref.get("app") or "faustus",
                  "app_name": ref.get("app_name") or "Faustus", "uri": ref.get("uri"), "type": ref.get("type"),
                  "url": _document_url(ref["document_id"], ref.get("session_id")) if ref.get("document_id") else
                  f"/studio?s={ref['session_id']}" if ref.get("session_id") else None},
        "changes_text": _what(changes),
        "changes": [{k: c.get(k) for k in (("n", "kind", "where", "words", "why", "before", "after") if full else ("n", "kind", "where", "words", "why"))} for c in changes],
        "preview": {"text": new.strip()[: 6000 if full else 700], "truncated": len(new.strip()) > (6000 if full else 700),
                    "format": "markdown" if (piece.get("language") or "markdown") in ("markdown", "text", "plain") else piece.get("language"),
                    "url": f"{base}/preview" if state != "making" else None, "image": f"{base}/preview.png" if picture else None},
        "checks": [{k: c.get(k) for k in (("name", "ok", "es", "en", "detail") if full else ("name", "ok", "es", "en"))} for c in piece.get("checks") or []],
        "due": piece.get("due"), "due_title": piece.get("due_title") or "", "created": piece["created"], "finished": piece.get("finished"),
        "decided_at": piece.get("decided_at"), "reason": piece.get("reason") or "", "result": piece.get("applied"), "proposal": piece.get("proposal"),
        "actions": {"ready": ["keep", "discard", "continue"], "kept": ["continue", "undo"],
                    "discarded": [] if (piece.get("applied") or {}).get("kind") == "removed" else ["undo"], "continued": ["keep", "discard", "undo"]}.get(state, []),
    }
    if full:
        out["brief"], out["text"] = piece.get("brief"), text
    if piece["kind"] == "conversion" and piece.get("made"):
        made = piece["made"]
        out.update({"kind": "conversion", "changes_text": {"es": f"hecho en {made['app_name']}", "en": f"made in {made['app_name']}"} if made.get("app_name") else {"es": "", "en": ""},
                    "thing": {**out["thing"], "title": made.get("title") or piece["title"], "app": made.get("app"), "app_name": made.get("app_name"), "uri": made.get("uri"), "type": made.get("type"),
                              "url": None, "open": made.get("open")},
                    "from": {"title": piece.get("source_title"), "uri": ref.get("uri"), "app_name": ref.get("app_name")},
                    "preview": {"text": "", "truncated": False, "format": "markdown", "url": None,
                                "image": made.get("open") if str(made.get("type") or "").startswith("image") and str(made.get("open") or "").startswith("/api/") else None}})
    if piece["kind"] == "visit":
        try:
            out.update(_visits().view(piece) or {})
        except ImportError:
            pass
    return out
