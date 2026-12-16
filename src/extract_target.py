"""Show what a requested extraction folder holds before the run ends.

Live, 16-12-2026 (terminal task build-pmars): the request said "Extract the
source to /app"; the run unpacked it in temporary folders, built there and
copied only the build directory and the archives to /app. The binary worked,
and the checker failed it for the missing source tree. The closing audit now
names each folder the request asks to extract or unpack into, lists what it
holds now and asks for a comparison with the archive's own listing.
"""
from __future__ import annotations

import os
import re
from typing import List, Tuple

_TARGET_RE = re.compile(
    r"\b(?:extract|unpack|unzip|untar|decompress)\w*\b(?:(?!\.\s)[^\n]){0,80}?\b(?:to|into|in|under)\s+"
    r"(?:`([^`\n]+)`|(/[^\s`'\"]*|[A-Za-z]:[\\/][^\s`'\"]*))",
    re.IGNORECASE,
)
MAX_LISTED = 15
MAX_WALK = 5000


def extraction_targets(request: str) -> List[str]:
    out: List[str] = []
    for match in _TARGET_RE.finditer(request or ""):
        quoted, free = match.group(1), match.group(2)
        path = (quoted or (free or "").rstrip(".,;:)!?'\"")).strip()
        if not path or not (path.startswith("/") or re.match(r"[A-Za-z]:[\\/]", path)):
            continue
        path = path.rstrip("/\\") or "/"
        if path not in out:
            out.append(path)
    return out


def describe(path: str) -> Tuple[List[str], int, str]:
    """Top-level entries (dirs marked with /), the file count below, and a
    state: "ok", "partial" (count stopped at MAX_WALK), "missing" or "unreadable"."""
    if not os.path.exists(path):
        return [], 0, "missing"
    try:
        entries = sorted(os.listdir(path))
    except OSError:
        return [], 0, "unreadable"
    shown = [e + ("/" if os.path.isdir(os.path.join(path, e)) else "") for e in entries if not e.startswith(".faustus")]
    files, state = 0, "ok"
    for _root, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith(".faustus") and d not in (".git", "node_modules")]
        files += len(names)
        if files >= MAX_WALK:
            state = "partial"
            break
    return shown, files, state

def audit_addendum(request: str) -> str:
    parts = []
    for path in extraction_targets(request):
        shown, files, state = describe(path)
        if state == "missing":
            parts.append(f"`{path}` does not exist yet")
            continue
        if state == "unreadable":
            parts.append(f"`{path}` exists but could not be listed (check its permissions)")
            continue
        listed = ", ".join(shown[:MAX_LISTED]) + (" ..." if len(shown) > MAX_LISTED else "")
        count = f"at least {files} files" if state == "partial" else f"{files} files in total"
        parts.append(f"`{path}` now holds {listed or 'nothing'} ({count})")
    if not parts:
        return ""
    return (
        "\n9. The request asks you to extract or unpack into a folder: " + "; ".join(parts) + ". Compare this with "
        "the archive's own listing (`tar -tf`, the source package's file list) and make sure the complete extracted "
        "tree, with its packaging metadata, is in that folder. Extracting into a folder keeps the archive's own top-level "
        "directory (the NAME-VERSION folder that `tar -x -C` or `dpkg-source -x` creates) inside it: do not flatten its "
        "contents into the folder itself. A build directory, the archives or a working binary "
        "alone do not meet that requirement."
    )