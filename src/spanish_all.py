"""«Todo» in Spanish means "everything"; in English, a to-do."""
from __future__ import annotations

import re

_TODO_WORD_RE = re.compile(r"\btodos?\b", re.IGNORECASE)
_TODO_LIST_RE = re.compile(
    r"\b(?:my|your|our|a|an|the|new|this|that|add|open|show|mis?|lista de|list of)\s+todos?\b"
    r"|\btodos?\s+(?:lists?|items?|app|entry|entries)\b", re.IGNORECASE)


def without_spanish_all(text: str) -> str:
    """The text without «todo» when it means "everything" and not a to-do.

    «¿Qué tal va todo?» brought the calendar, the notes and a dozen
    administration tools, and took them away again on the next message."""
    if not _TODO_WORD_RE.search(text or "") or _TODO_LIST_RE.search(text):
        return text
    from src.reply_language import language_of
    return text if language_of(text) == "en" else _TODO_WORD_RE.sub(" ", text)
