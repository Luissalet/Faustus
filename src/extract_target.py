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
    r"\b(?:extract|unpack|unzip|untar|decompress)\w*\b[^.\n]{0,80}?\b(?:to|into|in|under)\s+`?(/[\w.\-/]+?|[A-Za-z]:[\\/][\w.\-\\/]+?)`?(?=[\s.,;:)]|$)",
    re.IGNORECASE,
)
MAX_LISTED = 15
MAX_WALK = 5000


def extraction_targets(request: str) -> List[str]:
    out: List[str] = []
    for match in _TARGET_RE.finditer(request or ""):
        path = match.group(1).rstrip("/\\") or "/"
        if path not in out:
            out.append(path)
    return out


def describe(path: str) -> Tuple[List[str], int]:
    """Top-level entries (sorted, dirs marked with /) and the number of files below."""
    try:
        entries = sorted(os.listdir(path))
    except OSError:
        return [], -1
    shown = [e + ("/" if os.path.isdir(os.path.join(path, e)) else "") for e in entries if not e.startswith(".faustus")]
    files = 0
    for _root, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith(".faustus") and d not in (".git", "node_modules")]
        files += len(names)
        if files >= MAX_WALK:
            break
    return shown, files


def audit_addendum(request: str) -> str:
    parts = []
    for path in extraction_targets(request):
        shown, files = describe(path)
        if files < 0:
            parts.append(f"`{path}` does not exist yet")
            continue
        listed = ", ".join(shown[:MAX_LISTED]) + (" ..." if len(shown) > MAX_LISTED else "")
        parts.append(f"`{path}` now holds {listed or 'nothing'} ({files} files in total)")
    if not parts:
        return ""
    return (
        "\n9. The request asks you to extract or unpack into a folder: " + "; ".join(parts) + ". Compare this with "
        "the archive's own listing (`tar -tf`, the source package's file list) and make sure the complete extracted "
        "tree, with its packaging metadata, is in that folder. A build directory, the archives or a working binary "
        "alone do not meet that requirement."
    )