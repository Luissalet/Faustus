"""The name of a file on its way out, whatever alphabet it is written in."""
from __future__ import annotations

import unicodedata
from urllib.parse import quote


def attachment(title: str, extension: str, fallback: str = "file") -> str:
    """The ``Content-Disposition`` of a download called ``title``: a plain name for old readers and the real one, which a
    header can only carry percent-encoded (RFC 6266)."""
    name = "".join(c if c.isalnum() or c in " -_()" else " " for c in unicodedata.normalize("NFC", str(title or "")))
    name = " ".join(name.split())[:60].strip() or fallback
    plain = " ".join(unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().split()) or fallback
    return f"attachment; filename=\"{plain}.{extension}\"; filename*=UTF-8''{quote(name, safe='')}.{extension}"
