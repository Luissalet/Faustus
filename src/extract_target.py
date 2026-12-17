"""Show bounded evidence of an extraction destination without prescribing layout.

Why it exists. Live, 16-12-2026 (terminal task build-pmars): the request said "Extract the
source to /app"; the run unpacked it in temporary folders, built there and
copied only the build directory and the archives to /app. The binary worked,
and the checker failed it for the missing source tree. The closing audit now
names each folder the request asks to extract or unpack into, lists what it
holds now and asks for a comparison with the archive's own listing.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

_TARGET_RE = re.compile(
    r"(?:^|[.!?]\s+)\s*(?:please\s+)?(?:extract|unpack|unzip|untar|decompress|extrae|descomprime)\b"
    r"(?:(?!\.\s)[^;\n]){0,100}?\b(?:to|into|under|in|en)\s+"
    r"(?:[`'\"]([^`'\"\n]+)[`'\"]|(/[^\s`'\"]*|[A-Za-z]:[\\/][^\s`'\"]*))",
    re.IGNORECASE | re.MULTILINE,
)
MAX_LISTED = 15


def extraction_targets(request: str) -> list[str]:
    targets = []
    for match in _TARGET_RE.finditer(request or ""):
        path = (match[1] or match[2].rstrip(".,;:)!?'\"")).strip()
        if path and path not in targets:
            targets.append(path)
    return targets


def audit_addendum(request: str, workspace: str) -> str:
    if not workspace:
        return ""
    root = Path(workspace).resolve()
    parts = []
    for target in extraction_targets(request)[:4]:
        path = root / target
        try:
            if not path.resolve().is_relative_to(root):
                continue
            shown = []
            with os.scandir(path) as entries:
                for entry in entries:
                    if len(shown) == MAX_LISTED:
                        shown.append("...")
                        break
                    shown.append(repr(entry.name[:100]) + ("/" if entry.is_dir(follow_symlinks=False) else ""))
            parts.append(f"{target!r} contains {', '.join(shown) or 'no entries'}")
        except FileNotFoundError:
            parts.append(f"{target!r} was not found")
        except (OSError, ValueError):
            parts.append(f"{target!r} could not be listed")
    if not parts:
        return ""
    return (
        "\n- Extraction destinations (top level): " + "; ".join(parts) + ". Compare the selected archive "
        "entries with the requested layout, accounting for any path transformations or temporary staging."
    )
