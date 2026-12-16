"""Notice when the request names a library the run never computed with.

Live, 16-12-2026 (terminal task mteb-retrieve): the request said "You have
the mteb package at version 1.36.8 installed" and asked for an embedding
ranking. Twice the run imported the package only to print its version and
then ranked with the underlying model directly, which skips the query prompt
the library applies, and the fifth place came out different. Rules in the
prompt did not stop it. The closing audit now names a package the request
mentions when no tool call of the run used it beyond reading its version.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, List, Set

_NAMED_RE = re.compile(
    r"(?:\bthe\s+|\busing\s+|\bwith\s+)`?([A-Za-z][\w.\-]{1,40})`?\s+(?:package|library|module)\b"
    r"|\b(?:package|library|module)\s+`([A-Za-z][\w.\-]{1,40})`",
    re.IGNORECASE,
)
_STOP = frozenset({
    "python", "the", "a", "an", "this", "that", "same", "standard", "installed", "following", "provided",
    "given", "required", "correct", "right", "new", "existing", "main", "whole", "entire", "your", "my",
})


def named_packages(request: str) -> List[str]:
    out: List[str] = []
    for match in _NAMED_RE.finditer(request or ""):
        name = (match.group(1) or match.group(2) or "").strip(".-")
        if name and name.lower() not in _STOP and name not in out:
            out.append(name)
    return out


def _call_texts(messages: Iterable[dict]) -> List[str]:
    texts: List[str] = []
    for message in messages or ():
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or ():
            function = (call or {}).get("function") or call or {}
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False, default=str)
            try:
                parsed: Any = json.loads(arguments)
            except (TypeError, ValueError):
                parsed = arguments
            if isinstance(parsed, dict):
                texts.extend(str(v) for v in parsed.values() if isinstance(v, str))
            else:
                texts.append(str(parsed))
    return texts


def _used(module: str, texts: List[str]) -> bool:
    mod = re.escape(module)
    imports = re.compile(rf"(?:^|[^\w.])(?:import\s+{mod}\b(?:\s+as\s+(\w+))?|from\s+{mod}(?:\.\w+)*\s+import\s+([\w\s,()*]+))")
    for text in texts:
        for match in imports.finditer(text):
            alias = match.group(1) or module
            imported = [n.strip(" ()") for n in (match.group(2) or "").split(",") if n.strip(" ()")]
            if imported and any(n not in ("__version__", "version") for n in imported):
                return True
            uses = re.findall(rf"\b{re.escape(alias)}\.(\w+)", text)
            if any(u not in ("__version__", "version", "__file__") for u in uses):
                return True
        # Command-line use: `python -m pkg ...` or the package's own CLI.
        if re.search(rf"python3?\s+-m\s+{mod}\b", text):
            return True
    return False


def unused_named_packages(request: str, messages: Iterable[dict]) -> List[str]:
    names = named_packages(request)
    if not names:
        return []
    texts = _call_texts(messages)
    return [n for n in names if not _used(n.replace("-", "_").lower(), texts)]


def audit_addendum(packages: List[str]) -> str:
    if not packages:
        return ""
    listed = ", ".join(f"`{p}`" for p in packages)
    return (
        f"\n8. The request names {listed}, but none of your commands computed with it (reading its version does "
        "not count). The answer the request expects is the one that library gives: compute it through its public "
        "API now, compare with what you delivered, and deliver the library's result if they differ."
    )