"""Notice when the run replaced its own answer in a delivered file.

Live, 16-12-2026 (terminal task mteb-retrieve, three times): the run computed
the ranking the way the named library does, wrote the right line to
result.txt, then computed it another way, got a different line and
overwrote the file with it; the closing check then confirmed the file
matched the second computation. Nothing in the audit showed that two of
the run's own results disagreed. The ledger now keeps the distinct contents
of small delivered text files after each shell or file tool call, and the
closing audit names a file whose content changed from one result to another.

Scripts, temporary files and harness folders are left out: rewriting code is
normal; changing an answer is what needs a reason.
"""
from __future__ import annotations

import os
from typing import Dict, Iterable, List, Tuple

MAX_BYTES = 2000
_CODE_EXT = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".ts", ".sh", ".bash", ".c", ".h", ".cc", ".cpp", ".go", ".rs", ".java",
    ".rb", ".pl", ".php", ".lua", ".r", ".jl", ".cs", ".kt", ".swift", ".scala", ".md", ".log", ".lock",
})
_SKIP_PARTS = (".faustus", ".git", "__pycache__", "node_modules")


def _candidate(path: str) -> bool:
    norm = path.replace("\\", "/")
    if norm.startswith(("/tmp/", "/proc/", "/dev/", "/sys/")) or any(f"/{p}" in norm or norm.startswith(p) for p in _SKIP_PARTS):
        return False
    return os.path.splitext(norm)[1].lower() not in _CODE_EXT


def snapshot(versions: Dict[str, List[Tuple[int, str]]], paths: Iterable[str], workspace: str, round_num: int) -> None:
    """Append the current content of each small delivered text file when it changed."""
    for raw in paths or ():
        if not isinstance(raw, str) or not raw.strip():
            continue
        path = raw if os.path.isabs(raw) else os.path.join(workspace or os.getcwd(), raw)
        if not _candidate(path):
            continue
        try:
            if not os.path.isfile(path) or os.path.getsize(path) > MAX_BYTES:
                continue
            with open(path, "rb") as handle:
                data = handle.read()
            text = data.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        text = text.strip()
        if not text:
            continue
        seen = versions.setdefault(os.path.normpath(path), [])
        if not seen or seen[-1][1] != text:
            seen.append((round_num, text))


def changed_answers(versions: Dict[str, List[Tuple[int, str]]]) -> List[Tuple[str, List[Tuple[int, str]]]]:
    return [(path, seen) for path, seen in sorted((versions or {}).items()) if len(seen) >= 2]


def _short(text: str) -> str:
    one = " ".join(text.split())
    return one if len(one) <= 120 else one[:117] + "..."


def audit_addendum(changed: List[Tuple[str, List[Tuple[int, str]]]]) -> str:
    if not changed:
        return ""
    parts = []
    for path, seen in changed[:3]:
        history = " -> ".join(f"`{_short(text)}` (round {rnd})" for rnd, text in seen[-3:])
        parts.append(f"`{path}`: {history}")
    return (
        "\n10. Your own results disagreed: " + "; ".join(parts) + ". Before you finish, say which computation "
        "produced the value you are delivering and why that one is what the request asks for (the named "
        "library's own way, its defaults and prompts, the conventions of the input), then keep the value that "
        "meets the request. A check that repeats the computation you chose does not settle it."
    )