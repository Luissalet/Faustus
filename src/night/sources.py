"""Where the night turn finds work: what the person left half done, with the material needed to finish it.

Every source answers a list of :class:`Candidate`. A source that fails or has nothing answers an empty list and the
others go on. Only the person's own conversations count: a chat an app, a worker or a scheduled task opened is not
something they left unfinished.
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import family, gaps

logger = logging.getLogger(__name__)

CHAT_DAYS = 14
DOC_DAYS = 21
MATERIAL_LIMIT = 60_000
_MACHINE_FOLDERS = {"tasks", "assistant", "agents", "workers"}


@dataclass
class Signal:
    code: str
    weight: float
    es: str
    en: str


@dataclass
class Candidate:
    key: str
    source: str                     # chat | document | note | assignment | app | proposal | mark | offer
    title: str
    missing: str = ""               # what is left to do, in words
    material: str = ""              # the text to work from
    ref: Dict[str, Any] = field(default_factory=dict)
    kind: str = "document"          # document | deck | app
    base: str = ""                  # the text the piece changes, when it completes something that exists
    language: str = "markdown"
    due: Optional[float] = None
    due_title: str = ""
    touched: float = 0.0
    signals: List[Signal] = field(default_factory=list)
    finish: float = 0.6             # 0..1, how likely it can be finished without the person
    check: float = 0.5              # 0..1, how well the result can be checked
    decision: str = ""              # what only the person can decide; not empty = not for tonight
    group: str = ""                 # project or app, for variety
    mark_id: str = ""
    brief: Dict[str, Any] = field(default_factory=dict)
    score: float = 0.0
    why: Dict[str, str] = field(default_factory=dict)

    def public(self) -> Dict[str, Any]:
        return {"key": self.key, "source": self.source, "title": self.title, "missing": self.missing[:600], "ref": self.ref,
                "kind": self.kind, "due": self.due, "due_title": self.due_title, "touched": self.touched,
                "signals": [s.code for s in self.signals], "finish": round(self.finish, 2), "check": round(self.check, 2),
                "decision": self.decision, "score": round(self.score, 1), "why": self.why, "marked": bool(self.mark_id)}


def _utc(value: Any) -> float:
    if not isinstance(value, datetime):
        return 0.0
    return value.replace(tzinfo=timezone.utc).timestamp() if value.tzinfo is None else value.timestamp()


def _text(content: Any) -> str:
    from src.chat_export import content_to_text
    if isinstance(content, str) and content.lstrip().startswith("[{"):
        try:
            content = json.loads(content)
        except ValueError:
            pass
    return content_to_text(content)


def clip(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit // 3] + "\n[…]\n" + text[-(2 * limit // 3):]


# -- conversations -------------------------------------------------------------

_LATER = re.compile(
    r"\b(lo dejamos (?:aqu[ií]|para)|(?:ma[ñn]ana|luego|despu[eé]s|m[aá]s tarde|otro d[ií]a) (?:sigo|seguimos|lo (?:acabo|termino|vemos|hago))|"
    r"(?:sigo|seguimos|contin[uú]o|continuamos) (?:ma[ñn]ana|luego|otro d[ií]a|m[aá]s tarde)|me falta[n]?|nos falta[n]?|queda[n]? pendiente|"
    r"sin acabar|a medias|sin terminar|me voy|continue (?:tomorrow|later)|finish (?:it|this) (?:tomorrow|later)|pick (?:it|this) up|"
    r"still missing|unfinished|half done|left to do|to be continued)\b", re.I)
_REMAINS = re.compile(
    r"^\s{0,3}(?:#{1,6}\s*|\*\*)?(?:lo que )?(pendientes?|queda(?:n)?(?: pendiente| por hacer)?|falta(?:n)?|siguientes? pasos?|"
    r"pr[oó]ximos? pasos?|next steps?|remaining|still to do|left to do|to do)\b[^\n]{0,60}(?:\*\*)?:?\s*$", re.I | re.M)
_OFFER = re.compile(
    r"(¿(?:quieres|te parece|prefieres|seguimos|sigo|contin[uú]o|lo (?:hago|preparo|escribo|redacto|dejo))[^?\n]{0,220}\?|"
    r"\b(?:do you want|would you like|shall i|should i|want me to)[^?\n]{0,220}\?)\s*\W*$", re.I)
_CHOICE = re.compile(
    r"(¿?(?:cu[aá]l(?:es)? (?:prefieres|eliges|quieres|de)|qu[eé] (?:opci[oó]n|prefieres|eliges|versi[oó]n)|con cu[aá]l)|"
    r"\bopci[oó]n [ab1-3]\b.{0,80}\bopci[oó]n [ab1-3]\b|which (?:one|option|do you)|(?:need|necesito) (?:you to|que me) (?:decid|confirm|digas|pases|env[ií]es|elijas)|"
    r"\b(?:confirma(?:me)?|dime|p[aá]same|env[ií]ame|ind[ií]came|let me know|send me|tell me)\b)[^\n]{0,300}$", re.I | re.S)
_SMALL_TALK = re.compile(r"^\W*(gracias|ok(?:ey|ay)?|vale|perfecto|genial|hola|buenas(?: noches| tardes)?|thanks|thank you|great|nice|hi|hello|jaja+|test|prueba)\b.{0,40}$",
                         re.I | re.S)
_WANTS_WRITING = re.compile(
    r"\b(escrib\w*|redact\w*|prepar\w*|complet\w*|termin\w*|acab\w*|resum\w*|traduc\w*|borrador\w*|corrig\w*|revis\w*|desarroll\w*|continu\w*|"
    r"a[ñn]ad\w*|crea\w*|haz(?:me)?|plan(?:ea|ifica)\w*|compar\w*|organiz\w*|estructur\w*|write|draft|prepare|finish|complete|summar\w*|translat\w*|"
    r"outline|continue|add|expand|compare|organi[sz]e|plan)\b", re.I)
_OUTSIDE = re.compile(
    r"\b(compr(?:a|ar|o)|pag(?:a|ar)|reserv(?:a|ar)|llam(?:a|ar) a|env[ií](?:a|ar|o) (?:el|la|un|una|este|al) (?:correo|mail|mensaje|email)|publica(?:r)?|"
    r"desplieg\w*|instal\w*|reinici\w*|borra(?:r)?|imprim\w*|buy|pay|book a|call|send (?:the|an|this) (?:e-?mail|message)|publish|deploy|install|"
    r"delete|print)\b", re.I)
_CODE = re.compile(r"\b(c[oó]digo|funci[oó]n|script|bug|repo|commit|refactor|tests?|compil\w*|error en|traceback|code)\b", re.I)


def _owned(owner: str, value: Any) -> bool:
    return not owner or not value or str(value) == str(owner)


def _open_questions(owner: str) -> set:
    waiting: set = set()
    try:
        from src import question_store
        waiting |= {str(q.get("session_id") or "") for q in question_store.list_open(owner=owner or None, limit=100)}
    except Exception:  # noqa: BLE001
        logger.debug("night: open questions unavailable", exc_info=True)
    try:
        from src import approval_inbox
        waiting |= {str(c.get("session_id") or "") for c in approval_inbox.pending(owner or None)}
    except Exception:  # noqa: BLE001
        logger.debug("night: pending approvals unavailable", exc_info=True)
    return waiting - {""}


def _message(m: Any) -> Dict[str, Any]:
    try:
        meta = json.loads(m.meta_data) if m.meta_data else {}
    except ValueError:
        meta = {}
    return {"role": m.role, "text": _text(m.content), "meta": meta if isinstance(meta, dict) else {}, "ts": _utc(m.timestamp), "id": m.id}


def _doc(d: Any) -> Dict[str, Any]:
    return {"id": d.id, "title": d.title or "", "language": d.language or "markdown", "text": d.current_content or "",
            "version": d.version_count, "session_id": d.session_id or ""}


def _rows(owner: str) -> List[Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]]:
    """`(session, last messages, its documents)` of the person's recent own conversations."""
    from sqlalchemy import or_
    from core.database import ChatMessage, Document, Session, get_db_session
    from src.prompt_mirror import is_machine
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=CHAT_DAYS)
    out = []
    with get_db_session() as db:
        found = (db.query(Session).filter(Session.last_message_at >= since, Session.archived.isnot(True),
                                          or_(Session.origin_kind.is_(None), Session.origin_kind.in_(("", "person"))))
                 .order_by(Session.last_message_at.desc()).limit(400).all())
        for s in found:
            if not _owned(owner, s.owner) or s.crew_member_id or str(s.folder or "").strip().lower() in _MACHINE_FOLDERS:
                continue
            msgs = (db.query(ChatMessage).filter(ChatMessage.session_id == s.id, ChatMessage.role.in_(("user", "assistant")))
                    .order_by(ChatMessage.timestamp.desc()).limit(24).all())
            rows = [_message(m) for m in reversed(msgs)]
            if not any(r["role"] == "user" and not is_machine(s.name or "", r["meta"], r["text"])
                       and r["meta"].get("trusted") is not False for r in rows):
                continue
            docs = [_doc(d) for d in db.query(Document).filter(Document.session_id == s.id, Document.archived.isnot(True)).limit(6)]
            out.append(({"id": s.id, "name": s.name or "", "project_id": s.project_id or "", "touched": _utc(s.last_message_at)}, rows, docs))
            if len(out) >= 60:
                break
    return out


def transcript(rows: List[Dict[str, Any]], limit: int = 24_000) -> str:
    parts = [("PERSONA" if r["role"] == "user" else "ASISTENTE") + ":\n" + r["text"].strip() for r in rows if r["text"].strip()]
    return clip("\n\n".join(parts), limit)


def _with_gaps(docs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    return next((d for d in docs if any(g.kind != "open_box" for g in gaps.find(d["text"], d["language"]))), None)


def chats(owner: str) -> List[Candidate]:
    waiting = _open_questions(owner)
    out = []
    for session, rows, docs in _rows(owner):
        if time.time() - session["touched"] < 900:      # still being used
            continue
        last, users = rows[-1], [r for r in rows if r["role"] == "user"]
        ask = next((r["text"] for r in reversed(users) if not _SMALL_TALK.match(r["text"].strip())), "")
        if not ask.strip():
            continue
        signals: List[Signal] = []
        meta = last["meta"]
        if last["role"] == "user" and not _SMALL_TALK.match(last["text"].strip()):
            signals.append(Signal("no_reply", 30, "tu última petición se quedó sin respuesta", "your last request got no answer"))
        elif meta.get("stopped") or meta.get("interrupted") or meta.get("failed") or meta.get("failure") \
                or meta.get("finish_reason") in ("length", "stopped"):
            signals.append(Signal("cut_reply", 28, "la respuesta se cortó antes de acabar", "the answer was cut before the end"))
        body = last["text"] if last["role"] == "assistant" else ""
        boxes = [g.text for g in gaps.find(body) if g.kind == "open_box"]
        if boxes and re.search(r"\[[xX]\]", body):
            signals.append(Signal("open_steps", 26, f"quedaron {len(boxes)} pasos sin hacer", f"{len(boxes)} steps were left undone"))
        elif _REMAINS.search(body):
            signals.append(Signal("remains", 18, "quedó una lista de lo que falta", "it ended with a list of what is missing"))
        later = next((r for r in reversed(users[-3:]) if _LATER.search(r["text"])), None)
        ending = body.strip()[-400:]
        if later:
            said = _LATER.search(later["text"]).group(0).strip()
            signals.append(Signal("later", 24, f"lo dejaste para después («{said}»)", f"you left it for later (“{said}”)"))
        elif _OFFER.search(ending) and not _CHOICE.search(ending):
            signals.append(Signal("offer", 14, "se quedó una propuesta sin contestar", "an offer was left unanswered"))
        doc = _with_gaps(docs)
        if doc:
            found = gaps.find(doc["text"], doc["language"])
            signals.append(Signal("doc_gaps", 26, f"«{doc['title']}», {gaps.describe(found, 'es')}",
                                  f"“{doc['title']}”, {gaps.describe(found, 'en')}"))
        if not signals:
            continue
        decision = ""
        if session["id"] in waiting:
            decision = "hay una pregunta o un permiso esperando tu respuesta"
        elif last["role"] == "assistant" and not later and _CHOICE.search(ending):
            decision = "la conversación espera un dato o una elección tuya"
        writes = bool(_WANTS_WRITING.search(ask)) or bool(doc)
        cand = Candidate(
            key=f"chat:{session['id']}", source="chat", title=(session["name"] or ask)[:120], missing=ask.strip()[:1500],
            material=transcript(rows), ref={"session_id": session["id"], "message_id": last["id"], "project_id": session["project_id"]},
            touched=session["touched"], signals=signals, group=session["project_id"],
            finish=0.2 if _OUTSIDE.search(ask) else 0.75 if writes else 0.45, check=0.7 if doc else 0.55 if writes else 0.35, decision=decision)
        if doc:
            cand.base, cand.language = doc["text"], doc["language"]
            cand.ref.update({"document_id": doc["id"], "document_version": doc["version"], "document_title": doc["title"]})
            cand.missing = f"{gaps.describe(gaps.find(doc['text'], doc['language']))}. {cand.missing}"
        elif _CODE.search(ask) or re.search(r"```(?!markdown|md\b|text)\w", body):
            cand.finish = min(cand.finish, 0.4)
        out.append(cand)
    return out


# -- documents and notes -------------------------------------------------------

def documents(owner: str) -> List[Candidate]:
    from core.database import Document, Session, get_db_session
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=DOC_DAYS)
    out = []
    with get_db_session() as db:
        rows = (db.query(Document, Session.folder).outerjoin(Session, Session.id == Document.session_id)
                .filter(Document.updated_at >= since, Document.archived.isnot(True))
                .order_by(Document.updated_at.desc()).limit(200).all())
        for doc, folder in rows:
            text = doc.current_content or ""
            if not _owned(owner, doc.owner) or str(folder or "").strip().lower() in _MACHINE_FOLDERS \
                    or doc.source_email_uid or doc.language == "email" or len(text) > 400_000:
                continue
            found = gaps.find(text, doc.language or "markdown")
            strong = [g for g in found if g.kind != "open_box"]
            if not strong:
                continue
            share = sum(len(g.text) for g in strong) / max(1, len(text))
            weight = min(38.0, 24.0 + 4.0 * len(strong)) if len(text) > 300 else 14.0
            out.append(Candidate(
                key=f"doc:{doc.id}", source="document", title=(doc.title or "Documento")[:120],
                missing=gaps.describe(found), material=clip(text, MATERIAL_LIMIT), base=text, language=doc.language or "markdown",
                ref={"document_id": doc.id, "document_version": doc.version_count, "document_title": doc.title or "", "session_id": doc.session_id or ""},
                touched=_utc(doc.updated_at), group=doc.session_id or "",
                signals=[Signal("gaps", weight, gaps.describe(found, "es"), gaps.describe(found, "en"))],
                finish=0.8 if len(text) > 800 and share < 0.3 else 0.55, check=0.9))
    return out


def _note(n: Any) -> Candidate:
    try:
        items = [str(i.get("text") or "") for i in json.loads(n.items or "[]") if isinstance(i, dict) and not i.get("done")]
    except ValueError:
        items = []
    text = "\n".join(x for x in [n.title or "", n.content or "", *(f"- [ ] {i}" for i in items)] if x).strip()
    return Candidate(key=f"note:{n.id}", source="note", title=(n.title or text)[:120], missing=text[:1500], material=text[:20_000],
                     ref={"note_id": n.id, "session_id": n.session_id or ""}, due=family.epoch(n.due_date), touched=_utc(n.updated_at),
                     signals=[Signal("todo", 20 if n.due_date else 12, "es una tarea tuya sin hacer", "it is a to-do of yours, not done")],
                     finish=0.15 if _OUTSIDE.search(text) else 0.55, check=0.4)


def notes(owner: str) -> List[Candidate]:
    from core.database import Note, get_db_session
    out = []
    with get_db_session() as db:
        for n in db.query(Note).filter(Note.archived.isnot(True)).order_by(Note.updated_at.desc()).limit(200):
            if not _owned(owner, n.owner) or n.source == "agent" or n.agent_run:
                continue
            cand = _note(n)
            if not _WANTS_WRITING.search(cand.missing) or (cand.due and cand.due < time.time() - 86400) \
                    or (not cand.due and time.time() - cand.touched > DOC_DAYS * 86400):
                continue
            out.append(cand)
    return out


def _one_note(owner: str, note_id: str) -> Optional[Candidate]:
    from core.database import Note, get_db_session
    with get_db_session() as db:
        n = db.query(Note).filter(Note.id == note_id).first()
        return _note(n) if n is not None and _owned(owner, n.owner) else None


# -- assignments ----------------------------------------------------------------

def _assignment(owner: str, assignment_id: str) -> Optional[Candidate]:
    from src import assignments as office
    full = office.get(assignment_id, owner=owner, full=True)
    step = next((s for s in full["steps"] if s["id"] == (full.get("next_step") or {}).get("id")), None) or full.get("next_step")
    if not step:
        return None
    done, total = full["progress"]["done"], full["progress"]["total"]
    results = "\n".join(f"- {s['id']}: {json.dumps(s.get('answer') or s.get('result'), ensure_ascii=False, default=str)[:4000]}"
                        for s in full["steps"] if s.get("result") or s.get("answer"))
    by_agent = bool(step.get("instruction")) and step.get("by") == "agent"
    return Candidate(
        key=f"assignment:{assignment_id}", source="assignment", title=full["goal"][:120],
        missing=str(step.get("instruction") or step.get("expected") or "")[:1500],
        material=clip(f"Encargo: {full['goal']}\nEntradas: {json.dumps(full.get('inputs'), ensure_ascii=False)}\n"
                      f"Lo que devuelve este paso: {step.get('expected')}\n\nResultados anteriores:\n{results}", MATERIAL_LIMIT),
        ref={"assignment_id": assignment_id, "step_id": step.get("id"), "uri": full.get("uri")},
        touched=float(full.get("updated_at") or 0), group="assignments",
        signals=[Signal("stalled", 30, f"el encargo se paró en {done} de {total}", f"the assignment stopped at {done} of {total}")],
        finish=0.75 if by_agent else 0.1, check=0.6 if step.get("checks") else 0.45,
        decision="falta confirmar si un paso llegó a hacerse" if full.get("state") == "needs_confirm" else
                 "" if by_agent else "el paso que toca lo hace una app con tus datos")


def assignments(owner: str) -> List[Candidate]:
    from src import assignments as office
    out = []
    for row in office.recent(owner=owner, state="unfinished", limit=30)["assignments"]:
        if time.time() - float(row.get("updated_at") or 0) < 30 * 86400:
            cand = _assignment(owner, row["id"])
            if cand:
                out.append(cand)
    return out


# -- things of the apps ----------------------------------------------------------

def _app(row: Dict[str, Any], text: str, revision: str) -> Candidate:
    found = gaps.find(text)
    return Candidate(
        key=f"app:{row['uri']}", source="app", title=str(row.get("title") or row["uri"])[:120], missing=gaps.describe(found), kind="app",
        material=clip(text, MATERIAL_LIMIT), base=text,
        ref={"uri": row["uri"], "revision": revision or str(row.get("revision") or ""), "app": str(row.get("app") or ""),
             "app_name": str(row.get("app_name") or row.get("app") or ""), "kind": row.get("kind"), "type": row.get("type")},
        touched=family.epoch(row.get("updated")) or 0.0, group=str(row.get("app") or "app"),
        signals=[Signal("gaps", min(38.0, 24.0 + 4.0 * len(found)), gaps.describe(found, "es"), gaps.describe(found, "en"))],
        finish=0.7, check=0.8)


def apps(owner: str) -> List[Candidate]:
    """Texts touched lately in the family's apps with visible gaps, in apps that keep an agent's changes apart."""
    out = []
    for row in family.things(days=5, limit=40):
        kind = str(row.get("type") or "").split("/")[0]
        if kind not in ("text", "document", "deck", "code", "design") or not family.takes_proposals(str(row.get("app") or "")):
            continue
        text, revision = family.text_of(row["uri"], limit=200_000)
        if any(g.kind != "open_box" for g in gaps.find(text)):
            out.append(_app(row, text, revision))
        if len(out) >= 8:
            break
    return out


def proposals(owner: str) -> List[Candidate]:
    """Changes proposed earlier that no longer fit because the thing changed since: the same request, done again on what is there now."""
    out = []
    for row in family.proposals():
        counts = row.get("counts") or {}
        if not counts.get("stale") or counts.get("pending") or not str(row.get("request") or "").strip():
            continue
        text, revision = family.text_of(str(row["uri"]), limit=200_000)
        if not text:
            continue
        thing = {"uri": row["uri"], "title": row.get("title"), "app": row.get("app"), "app_name": row.get("app_name"), "updated": row.get("updated_at")}
        cand = _app(thing, text, revision)
        n = counts["stale"]
        cand.key, cand.source, cand.missing = f"proposal:{row['app']}:{row['id']}", "proposal", str(row["request"])[:1500]
        cand.signals = [Signal("stale", 26, f"{n} {'cambio propuesto ya no encaja' if n == 1 else 'cambios propuestos ya no encajan'}",
                               f"{n} proposed {'change no longer fits' if n == 1 else 'changes no longer fit'}")]
        out.append(cand)
    return out


# -- what the person marked ---------------------------------------------------------

def from_mark(owner: str, mark: Dict[str, Any]) -> Candidate:
    """The marked thing with its text, whatever it is. The person's words are the brief."""
    ref, ask, title = dict(mark.get("ref") or {}), str(mark.get("ask") or ""), str(mark.get("title") or "")
    offered = mark.get("source") == "offer"
    signal = Signal("ordered", 100, "lo encargaste desde la sugerencia", "you ordered it from the suggestion") if offered else \
        Signal("marked", 100, "lo pediste para esta noche", "you asked for it tonight")
    cand: Optional[Candidate] = None
    if ref.get("uri"):
        from src.night import convert
        cand = convert.candidate(mark)
        if cand:
            return cand
    if ref.get("document_id"):
        doc = _document(owner, str(ref["document_id"]))
        if doc:
            cand = Candidate(key=f"doc:{doc['id']}", source="mark", title=doc["title"], base=doc["text"], language=doc["language"],
                             material=clip(doc["text"], MATERIAL_LIMIT), missing=gaps.describe(gaps.find(doc["text"], doc["language"])),
                             ref={"document_id": doc["id"], "document_version": doc["version"], "document_title": doc["title"], "session_id": doc["session_id"]})
    elif ref.get("note_id"):
        cand = _one_note(owner, str(ref["note_id"]))
    elif ref.get("assignment_id"):
        cand = _assignment(owner, str(ref["assignment_id"]))
    elif ref.get("uri"):
        text, revision = family.text_of(str(ref["uri"]))
        row = family.thing(str(ref["uri"])) or {"uri": str(ref["uri"]), "title": title, "app": str(ref["uri"]).removeprefix("hoard://").split("/")[0]}
        if not text.strip():
            raise ValueError(f"no se pudo leer «{row.get('title') or ref['uri']}»")
        cand = _app(row, text, revision)
        if offered or not family.takes_proposals(cand.ref["app"]):      # nothing of the app changes: the piece is a new text
            cand.kind, cand.base = "document", ""
    if ref.get("session_id") and (cand is None or cand.key.startswith("doc:")):
        found = _session(owner, str(ref["session_id"]))
        if found:
            session, rows, docs = found
            talk = transcript(rows)
            if cand is None:
                cand = Candidate(key=f"chat:{session['id']}", source="chat", title=session["name"], material=talk,
                                 ref={"session_id": session["id"], "project_id": session["project_id"]},
                                 missing=next((r["text"] for r in reversed(rows) if r["role"] == "user"
                                               and not _SMALL_TALK.match(r["text"].strip())), "")[:1500])
                doc = _with_gaps(docs)
                if doc:
                    cand.base, cand.language = doc["text"], doc["language"]
                    cand.ref.update({"document_id": doc["id"], "document_version": doc["version"], "document_title": doc["title"]})
            else:
                cand.material += "\n\n" + talk
    if cand is None:
        cand = Candidate(key=f"mark:{mark['id']}", source="mark", title=title or ask[:120], ref=ref, material=ask)
    cand.source, cand.mark_id, cand.signals, cand.decision = "offer" if offered else "mark", mark["id"], [signal], ""
    cand.title, cand.missing = (title or cand.title)[:120], ask or cand.missing or title
    cand.finish, cand.check, cand.group = 0.9, max(cand.check, 0.6), "mark"
    cand.brief = dict(mark.get("brief") or {})
    if cand.brief.get("kind"):
        cand.kind = str(cand.brief["kind"])
    cand.due, cand.due_title = cand.due or cand.brief.get("due"), cand.due_title or str(cand.brief.get("due_title") or "")
    if cand.brief.get("text"):
        cand.material += "\n\n" + clip(str(cand.brief["text"]), MATERIAL_LIMIT)
    named = [u.rstrip(").,;:»”\"'") for u in re.findall(r"hoard://[^\s<>]+", ask)]      # several things marked together: the others are in the words
    for uri in list(dict.fromkeys([*(cand.brief.get("materials") or []), *named]))[:12]:
        if uri != ref.get("uri"):
            text, _ = family.text_of(str(uri))
            if text:
                cand.material += f"\n\n--- {uri}\n{clip(text, MATERIAL_LIMIT)}"
    return cand


def _document(owner: str, doc_id: str) -> Optional[Dict[str, Any]]:
    from core.database import Document, get_db_session
    with get_db_session() as db:
        d = db.query(Document).filter(Document.id == doc_id).first()
        return _doc(d) if d is not None and _owned(owner, d.owner) else None


def _session(owner: str, session_id: str):
    from core.database import ChatMessage, Document, Session, get_db_session
    with get_db_session() as db:
        s = db.query(Session).filter(Session.id == session_id).first()
        if s is None or not _owned(owner, s.owner):
            return None
        msgs = (db.query(ChatMessage).filter(ChatMessage.session_id == s.id, ChatMessage.role.in_(("user", "assistant")))
                .order_by(ChatMessage.timestamp.desc()).limit(40).all())
        docs = [_doc(d) for d in db.query(Document).filter(Document.session_id == s.id).limit(6)]
        return {"id": s.id, "name": s.name or "", "project_id": s.project_id or ""}, [_message(m) for m in reversed(msgs)], docs


# -- all of them -----------------------------------------------------------------

SOURCES: Dict[str, Callable[[str], List[Candidate]]] = {
    "chat": chats, "document": documents, "note": notes, "assignment": assignments, "app": apps, "proposal": proposals,
}


def gather(owner: str) -> Tuple[List[Candidate], List[Dict[str, Any]], Dict[str, str]]:
    """Every candidate, the agenda used to date them, and which sources failed and why."""
    found: Dict[str, Candidate] = {}
    failed: Dict[str, str] = {}
    for name, read in SOURCES.items():
        try:
            for cand in read(owner):
                found.setdefault(cand.key, cand)
        except Exception as exc:  # noqa: BLE001 - one source never stops the others
            logger.warning("night: source %s failed: %s", name, exc)
            failed[name] = str(exc)[:200]
    for chat in [c for c in found.values() if c.source == "chat" and c.ref.get("document_id")]:
        twin = found.pop(f"doc:{chat.ref['document_id']}", None)        # a chat and its own document are one thing
        if twin is not None:
            chat.finish, chat.check = max(chat.finish, twin.finish), max(chat.check, twin.check)
    coming = calendar(owner)
    for cand in found.values():
        date_it(cand, coming)
    return list(found.values()), coming, failed


def calendar(owner: str) -> List[Dict[str, Any]]:
    """The family agenda, or Faustus's own calendar when the Hub does not answer."""
    rows = family.agenda()
    if rows:
        return rows
    try:
        from core.database import CalendarCal, CalendarEvent, get_db_session
        now = datetime.now()
        with get_db_session() as db:
            found = (db.query(CalendarEvent, CalendarCal.owner).join(CalendarCal, CalendarCal.id == CalendarEvent.calendar_id)
                     .filter(CalendarEvent.dtstart >= now - timedelta(days=1), CalendarEvent.dtstart <= now + timedelta(days=8),
                             CalendarEvent.status != "cancelled").limit(200).all())
            return [{"id": e.uid, "title": e.summary, "due": _utc(e.dtstart) if e.is_utc else e.dtstart.timestamp(),
                     "kind": e.event_type or "other", "app": "faustus", "app_name": "Faustus"}
                    for e, cal_owner in found if _owned(owner, cal_owner) and (e.summary or "").strip()]
    except Exception:  # noqa: BLE001
        logger.debug("night: calendar unavailable", exc_info=True)
        return []


_STOP = {"para", "como", "este", "esta", "esto", "unos", "unas", "sobre", "entre", "desde", "hasta", "with", "from", "that", "this", "your",
         "about", "into", "hacer", "tarea", "documento", "nuevo", "nueva", "chat", "untitled", "reunion", "meeting", "entrega", "plazo", "deadline",
         "presentacion", "presentation", "borrador", "draft"}


def words(text: str) -> set:
    """The words that name something, without accents or plurals."""
    plain = unicodedata.normalize("NFKD", str(text or "").lower()).encode("ascii", "ignore").decode()
    out = set()
    for w in re.findall(r"[a-z0-9]{4,}", plain):
        if w not in _STOP:
            out.add(w[:-2] if len(w) > 6 and w.endswith("es") else w[:-1] if len(w) > 4 and w.endswith("s") else w)
    return out


def date_it(cand: Candidate, coming: List[Dict[str, Any]]) -> None:
    """The nearest date of the agenda that names the same thing: two shared words, or one when either title has few."""
    if cand.due:
        return
    title, body = words(cand.title), words(cand.missing[:600])
    for item in sorted(coming, key=lambda i: i["due"]):
        named = words(item.get("title") or "")
        if not named or item["due"] < time.time() - 86400:
            continue
        shared, near = named & title, named & (title | body)
        if len(near) >= 2 or (shared and min(len(named), len(title)) <= 2):
            cand.due, cand.due_title = item["due"], str(item.get("title"))[:160]
            return
