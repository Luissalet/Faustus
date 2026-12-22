"""Show overlaps between illustrative numbers and changed code for independent verification.

Why it exists. Live, 16-12-2026 (terminal task extract-elf): the request showed a sample
output whose first key was 4194304 (0x400000). The agent checked that the
sample's values were not in the given binary, then shifted every real address
by 0x400000 so that the sample key would appear, and its own closing check
applied the same shift, so 698 entries "passed" while the checker, run on a
new binary, found none of its keys. The closing audit now names the line of
code that uses a number found only in the request's example and asks for one
value to be checked against the input without that constant.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Iterable, List, Optional, Set, Tuple

from src.process_hidden import run_hidden

#: Below this, numbers are too common (sizes, counts, ports) to mean anything.
MIN_VALUE = 4096
#: How far after an example marker the example is read.
EXAMPLE_SPAN = 400
MAX_FILE_BYTES = 300_000
MAX_HITS = 3

_EXAMPLE_RE = re.compile(
    r"(?i)\b(?:for example|for instance|examples?|e\.g\.|sample (?:output|input|data))"
)
_NUMBER_RE = re.compile(r"(?<![\w.])(0[xX][0-9a-fA-F]+|\d+)(?!\w|\.\d)")
_CODE_EXTENSIONS = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".c", ".h", ".cc", ".cpp", ".hpp",
    ".go", ".rs", ".java", ".kt", ".rb", ".sh", ".bash", ".pl", ".php", ".lua", ".r", ".jl",
    ".cs", ".swift", ".scala",
})


def _value(token: str) -> int:
    return int(token, 16) if token[:2].lower() == "0x" else int(token)


def _numbers(text: str) -> Set[int]:
    out: Set[int] = set()
    for token in _NUMBER_RE.findall(text or ""):
        try:
            value = _value(token)
        except ValueError:
            continue
        if value >= MIN_VALUE:
            out.add(value)
    return out


def example_only_numbers(request: str) -> Set[int]:
    """Numbers that appear in the request's examples and nowhere else in it."""
    text = request or ""
    inside: Set[int] = set()
    spans: List[Tuple[int, int]] = []
    for match in _EXAMPLE_RE.finditer(text):
        end = min(len(text), match.end() + EXAMPLE_SPAN)
        # A following instruction can make the same number a requirement.
        boundary = re.search(r"\n\n|[.!?]\s+|\n(?=[A-Za-z])", text[match.end():end])
        if boundary:
            end = match.end() + boundary.start()
        spans.append((match.start(), end))
        inside |= _numbers(text[match.end():end])
    if not inside:
        return set()
    outside_text, last = [], 0
    for start, end in sorted(spans):
        if start > last:
            outside_text.append(text[last:start])
        last = max(last, end)
    outside_text.append(text[last:])
    return inside - _numbers(" ".join(outside_text))


def _head_numbers(workspace: str, rel: str) -> Set[int]:
    try:
        shown = run_hidden(
            ["git", "-C", workspace, "show", f"HEAD:{rel}"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    return _numbers(shown.stdout) if shown.returncode == 0 else set()


def example_constant_hits(workspace: str, paths: Iterable[str], numbers: Set[int]) -> List[Tuple[str, int, int]]:
    """(path, line number, value) for code lines using an example-only number."""
    if not numbers or not workspace:
        return []
    hits: List[Tuple[str, int, int]] = []
    for rel in paths or ():
        full = rel if os.path.isabs(rel) else os.path.join(workspace, rel)
        if os.path.splitext(full)[1].lower() not in _CODE_EXTENSIONS:
            continue
        try:
            if not Path(full).resolve().is_relative_to(Path(workspace).resolve()):
                continue
            if not os.path.isfile(full) or os.path.getsize(full) > MAX_FILE_BYTES:
                continue
            with open(full, encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        except OSError:
            continue
        before: Optional[Set[int]] = None
        for number, line in enumerate(lines, 1):
            found = _numbers(line) & numbers
            if not found:
                continue
            if before is None:
                before = _head_numbers(workspace, os.path.relpath(full, workspace).replace(os.sep, "/"))
            for value in sorted(found - before):
                hits.append((os.path.relpath(full, workspace), number, value))
                if len(hits) >= MAX_HITS:
                    return hits
    return hits


def audit_addendum(hits: List[Tuple[str, int, int]]) -> str:
    """Extra closing-audit step, or "" without hits."""
    if not hits:
        return ""
    listed = ", ".join(f"{path}:{line_no} ({value})" for path, line_no, value in hits)
    return (
        "\n- Numbers shared with an example appear in changed files: "
        f"{listed}. Check whether they are required constants, test fixtures or variable input. "
        "For variable input, verify another case against an independent expectation."
    )
