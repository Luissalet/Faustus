"""How the person writes their email, worked out from what they have sent (`fam_voice`), when they press the button of the mail
settings and at no other time.

Only their own words count: what they quote, forward or sign with is taken out, and automatic messages are left aside. What is
kept are measures and words, never passages: a reply to one person must not carry a line written to another. The result goes to
the writing style that every draft follows and, as a voice of the kind `mail`, to the Hub, where any agent can ask for it.
"""
from __future__ import annotations

import email as email_mod
import logging
import re
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

#: How many sent messages are read, and how much of each: the text comes first, the attachments after it.
MESSAGES, BYTES, BATCH = 400, 48_000, 25
#: With fewer words than this the figures say nothing.
MIN_WORDS = 300

_QUOTED = re.compile(
    r"^\s*(?:>|-{2,}\s*(?:original|mensaje original|forwarded|mensaje reenviado|reenviado)|_{8,}|"
    r"(?:on|el|le|am)\b.{4,200}\b(?:wrote|escribi[oó]|a [eé]crit|schrieb)\s*:?\s*$|"
    r"(?:from|de|von)\s*:\s.{3,}$|begin forwarded message|inicio del mensaje reenviado)", re.I)
_SIGNATURE = re.compile(r"^\s*(?:--\s*$|—\s*$|(?:enviado|sent|get|obtener?|obt[eé]n) (?:desde|from|outlook|mail)\b)", re.I)
_LEGAL = re.compile(r"\b(?:confidencial|confidential|protecci[oó]n de datos|if you are not the intended|si (?:usted )?no es el destinatario|antes de imprimir)\b", re.I)


def own_words(body: str) -> str:
    """The part of a message the person wrote: up to the quote, the signature or the legal notice."""
    lines: List[str] = []
    for line in (body or "").replace("\r\n", "\n").split("\n"):
        if _QUOTED.match(line) or _SIGNATURE.match(line) or _LEGAL.search(line):
            break
        lines.append(re.sub(r"https?://\S+", "", line).rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def text_of(raw: bytes) -> str:
    """The plain text of a message, also when only its beginning was fetched."""
    msg = email_mod.message_from_bytes(raw)
    if str(msg.get("Auto-Submitted") or "no").lower() != "no" or msg.get_content_type() in ("text/calendar", "multipart/report"):
        return ""
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() != "text/plain" or part.get_filename():
            continue
        payload = part.get_payload(decode=True)
        if payload:
            try:
                return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            except LookupError:
                return payload.decode("utf-8", errors="replace")
    return ""


def sent_texts(imap: Any, count: int = MESSAGES) -> List[str]:
    """What the person wrote in their last sent messages, from a folder already selected. Read only: nothing is marked."""
    status, data = imap.search(None, "ALL")
    if status != "OK" or not data or not data[0]:
        return []
    ids = data[0].split()[-count:]
    out: List[str] = []
    for at in range(0, len(ids), BATCH):
        try:
            status, rows = imap.fetch(b",".join(ids[at:at + BATCH]), f"(BODY.PEEK[]<0.{BYTES}>)")
        except Exception:  # noqa: BLE001 - some messages less
            logger.debug("sent messages not read", exc_info=True)
            continue
        for row in rows or []:
            if isinstance(row, tuple) and len(row) > 1 and isinstance(row[1], (bytes, bytearray)):
                try:
                    said = own_words(text_of(bytes(row[1])))
                except Exception:  # noqa: BLE001
                    continue
                if len(said.split()) >= 8:
                    out.append(said)
    return out


def learn(texts: Iterable[str], name: str) -> Optional[Dict[str, Any]]:
    """``{"profile", "style"}`` from those texts, or None when they are too few. In the language most of them are in."""
    from src.hoard_link import fam_prose, fam_voice
    seen: set = set()
    own = [t for t in texts if not (t.lower() in seen or seen.add(t.lower()))]        # a template sent fifty times is one text
    if not own:
        return None
    tongues = [fam_prose.language(t) for t in own]
    lang = Counter(tongues).most_common(1)[0][0]
    chosen = [t for t, l in zip(own, tongues) if l == lang]
    profile = fam_voice.profile(chosen, name=name, genre="mail", lang=lang, examples=0)
    if profile["words"] < MIN_WORDS:
        return None
    return {"profile": profile, "style": fam_voice.brief({**profile, "name": ""}, examples=0, max=2600)["text"], "messages": len(chosen)}


def share(profile: Dict[str, Any], account_id: Optional[str]) -> bool:
    """Leave the voice in the Hub, for whoever writes a message in their name. Without a Hub it still works here."""
    try:
        from src import family_memory
        key = "correo" + (f"-{re.sub(r'[^a-z0-9]+', '-', str(account_id).lower())[:40].strip('-')}" if account_id else "")
        status, _body = family_memory.hub_call("POST", "/api/prose/voices", {"id": key, "profile": profile, "source": "faustus"}, 8.0)
        return status == 200
    except Exception:  # noqa: BLE001
        logger.debug("the Hub did not take the voice", exc_info=True)
        return False


def style_text(measured: Optional[str], described: str) -> str:
    """What drafts are told: what a model reads in the tone and what the figures say, together."""
    return "\n\n".join(part.strip() for part in (described, measured or "") if part and part.strip())


__all__ = ["own_words", "text_of", "sent_texts", "learn", "share", "style_text"]
