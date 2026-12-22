"""What Faustus writes for the person goes over the family's prose rules (`fam_prose`) before it counts as delivered.

* A document it has just written or edited keeps its text, and the result says which places read as if a machine had written
  them, so that the same turn corrects them (`stamp`). Only what it wrote is judged: what the document already said is the
  person's.
* An email does not go out until it has been over them once (`hold`): the call comes back with the places to correct. The same
  words sent again go through (they are the person's own, or the model has decided to keep them), and so does a message they
  have already approved.

Twice at most for each document or message, since a third pass makes a text worse. If there is a voice of the person for that
kind of writing in the Hub, the first correction brings how they write. No model, a few milliseconds; without the shared rules
or the Hub, nothing changes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

MAX_ROUNDS = 2
DOCUMENTS = {"create_document", "update_document", "edit_document"}
EMAILS = {"send_email", "reply_to_email"}
PROSE = {"markdown", "text", "plain", "email", "", None}
#: Under this a text is a line, not a page: its style is not worth a round.
MIN_WORDS = 40
VOICE_TTL = 300.0

_lock = threading.Lock()
_rounds: "OrderedDict[str, Tuple[int, str]]" = OrderedDict()
_voices: Dict[str, Tuple[float, str]] = {}


def genre_of(tool: str, language: str = "", title: str = "", text: str = "") -> str:
    if tool in EMAILS or language == "email":
        return "mail"
    said = f"{title or ''} {(text or '')[:120]}"
    for genre, words in (("novel", r"cap[ií]tulo|novela|relato|cuento|escena|chapter|novel|short story|scene"), ("mail", r"correo|carta|e-?mail|letter"),
                         ("diary", r"diario|diary|journal"), ("essay", r"ensayo|art[ií]culo|essay|article"), ("docs", r"readme|manual|gu[ií]a|guide|documentaci[oó]n")):
        if re.search(rf"\b(?:{words})\b", said, re.I):
            return genre
    return "report" if re.search(r"\b(informe|memoria|acta|report|minutes)\b", said, re.I) else "general"


def places(text: str, genre: str, before: str = "") -> List[str]:
    """What to correct in a text, each with its words and what to do; nothing that `before` already had."""
    if len((text or "").split()) < MIN_WORDS:
        return []
    from src.hoard_link import fam_prose
    seen = fam_prose.check(text, genre=genre)
    faults = [f for f in seen["findings"] if f["grade"] == "fault"]
    doubts = [f for f in seen["findings"] if f["grade"] == "check"]
    # One doubt alone may be how somebody writes; with a fault, or with doubts of two kinds, all of them are worth the same round.
    found = faults + doubts if faults or seen["verdict"] == "machine" or len({f["id"] for f in doubts}) > 1 else []
    was = (before or "").lower()
    return list(dict.fromkeys(f"«{f['quote']}»: {f.get('hint') or f['why']}" for f in found if not was or f["quote"].lower() not in was))[:10]


def voice(genre: str, about: str = "") -> str:
    """How the person writes in that genre, from the voices the Hub keeps; empty when there is none."""
    now = time.monotonic()
    known = _voices.get(genre)
    if known and now - known[0] < VOICE_TTL:
        return known[1]
    said = ""
    try:
        from src import family_memory
        status, body = family_memory.hub_call("GET", "/api/prose/voices", None, 3.0)
        rows = body.get("voices") if status == 200 and isinstance(body, dict) else None
        own = next((v for v in rows or [] if v.get("genre") == genre), None)
        if own:
            import urllib.parse
            query = urllib.parse.urlencode({"about": about[:600], "examples": 2, "max": 2200})
            status, body = family_memory.hub_call("GET", f"/api/prose/voices/{own['id']}/brief?{query}", None, 5.0)
            said = str(body.get("text") or "") if status == 200 and isinstance(body, dict) else ""
    except Exception:  # noqa: BLE001 - no Hub: the text is corrected without it
        logger.debug("voice of the person not available", exc_info=True)
    _voices[genre] = (now, said)
    return said


def _round(key: str, text: str) -> Tuple[int, bool]:
    """``(how many times it has already gone back, whether these are the same words as last time)``."""
    said = hashlib.sha256(re.sub(r"\s+", " ", text).strip().encode()).hexdigest()
    with _lock:
        rounds, last = _rounds.get(key, (0, ""))
        if rounds < MAX_ROUNDS and said != last:
            _rounds[key] = (rounds + 1, said)
            _rounds.move_to_end(key)
            while len(_rounds) > 500:
                _rounds.popitem(last=False)
    return rounds, said == last


def _said(found: List[str], rounds: int, genre: str, about: str, do: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"reads_as_machine": found, "do": do, "attempt": rounds + 1, "of": MAX_ROUNDS}
    how = voice(genre, about) if not rounds else ""
    if how:
        out["how_the_person_writes"] = how
    return out


def _json(content: str) -> Dict[str, Any]:
    try:
        data = json.loads(content or "")
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _edited(command: str) -> str:
    """Only the words an edit puts in."""
    return "\n\n".join(re.findall(r"<<<REPLACE>>>\s*(.*?)\s*<<<END>>>", command or "", re.S))


def _previous(doc_id: str, version: Any) -> str:
    """What the document said before this version."""
    if not doc_id or not isinstance(version, int) or version < 2:
        return ""
    from src.database import DocumentVersion, SessionLocal
    db = SessionLocal()
    try:
        row = db.query(DocumentVersion).filter(DocumentVersion.document_id == doc_id, DocumentVersion.version_number == version - 1).first()
        return (row.content or "") if row else ""
    finally:
        db.close()


def stamp(tool: str, command: str, result: Any, session_id: Optional[str] = None) -> None:
    """After a document is written: the places to correct, on its result."""
    try:
        if tool not in DOCUMENTS or not isinstance(result, dict) or result.get("error") or result.get("language") not in PROSE or not result.get("content"):
            return
        whole = str(result["content"])
        text = _edited(command) if tool == "edit_document" else whole
        genre = genre_of(tool, result.get("language") or "", result.get("title") or "", whole)
        found = places(text, genre, "" if tool == "create_document" else _previous(str(result.get("doc_id") or ""), result.get("version")))
        if not found:
            return
        rounds, same = _round(f"{session_id}:doc:{result.get('doc_id')}", text)
        if rounds >= MAX_ROUNDS or same:
            return
        result["prose_check"] = _said(found, rounds, genre, text, "Correct only those places with edit_document before you tell the person it is ready. Keep every fact and figure.")
    except Exception:  # noqa: BLE001 - a document that is written stays written
        logger.debug("prose check skipped", exc_info=True)


def hold(tool: str, content: str, session_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Before an email leaves: a result that says what to correct, or None to let it go."""
    if tool not in EMAILS:
        return None
    try:
        args = _json(content)
        body = str(args.get("body") or "")
        found = places(body, "mail")
        if not found:
            return None
        rounds, same = _round(f"{session_id}:{tool}:{args.get('to') or args.get('uid') or ''}:{args.get('subject') or ''}", body)
        if rounds >= MAX_ROUNDS or same:
            return None
        return {"error": "The email has not been sent: some of it reads as if a machine had written it.", "exit_code": 1, "sent": False,
                "prose_check": _said(found, rounds, "mail", body, "Correct those places and call the tool again. If the person gave you these exact words, call it again without changing them.")}
    except Exception:  # noqa: BLE001 - without the rules the email goes as it is
        logger.debug("prose check skipped", exc_info=True)
        return None


async def correct(text: str, genre: str, again: Callable[[str], Awaitable[str]]) -> str:
    """A text a model has just written, corrected before anybody sees it. ``again(advice)`` writes it once more; twice at most, and
    the better one stays: a version that loses a figure or a third of the text is thrown away."""
    try:
        from src.hoard_link import fam_prose
        kept, load = text, len(places(text, genre))
        for _round_ in range(MAX_ROUNDS):
            if not load:
                break
            advice = fam_prose.advice(fam_prose.check(kept, genre=genre))
            new = (await again(f"{advice}\n\n{kept}") or "").strip()
            facts = lambda value: set(re.findall(r"\d+(?:[.,:]\d+)*", value))  # noqa: E731
            if len(new.split()) < 0.66 * len(kept.split()) or not facts(kept) <= facts(new):
                break
            left = len(places(new, genre))
            if left >= load:
                break
            kept, load = new, left
        return kept
    except Exception:  # noqa: BLE001 - the first version is still good
        logger.debug("prose not corrected", exc_info=True)
        return text


def reset() -> None:
    """For tests."""
    with _lock:
        _rounds.clear()
    _voices.clear()
