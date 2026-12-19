"""Literal document lookup shared by the library and unified search."""
from __future__ import annotations

import re

_PDF_POINTER = re.compile(r'<!--\s*pdf_(?:form_)?source\s+upload_id="[^"]+"[^>]*-->\s*')


def filter_document_terms(query, search: str | None):
    """Match every term in either field. SQL wildcards are ordinary text."""
    from core.database import Document

    for term in dict.fromkeys((search or "").split()):
        query = query.filter(
            Document.title.icontains(term, autoescape=True)
            | Document.current_content.icontains(term, autoescape=True)
        )
    return query


def document_preview(content: str | None, search: str | None, *, limit: int = 500) -> str:
    """Keep the original listing, but start search excerpts near a body hit."""
    body = content or ""
    phrase = (search or "").strip()
    if not phrase:
        return body[:limit]

    # Remove the pointer before slicing so a cut cannot expose half an upload ID.
    body = _PDF_POINTER.sub("", body)
    # Prefer the exact phrase, then a distinctive term if other words were
    # matched by the title. Search the original string to keep Unicode offsets.
    terms = sorted(dict.fromkeys(phrase.split()), key=len, reverse=True)
    start = 0
    for term in dict.fromkeys([phrase, *terms]):
        hit = re.search(re.escape(term), body, re.IGNORECASE)
        if hit:
            # Compact cards show only the beginning of the excerpt.
            start = max(0, hit.start() - min(28, max(0, limit - len(term) - 2)))
            # Keep the match on the first line of compact cards. Extend
            # left a few characters when that avoids cutting a word in half.
            line = body.rfind("\n", max(0, start - 12), hit.start())
            if line >= start:
                start = line + 1
            elif start and body[start - 1].isalnum():
                boundary = max(line, body.rfind(" ", max(0, start - 12), start))
                if boundary >= 0 and hit.end() - boundary < limit - 1:
                    start = boundary + 1
            break
    prefix = "…" if start else ""
    end = start + limit - len(prefix)
    if end >= len(body):
        return prefix + body[start:]
    return prefix + body[start:end - 1].rstrip() + "…"
