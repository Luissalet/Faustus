"""Name constants a deliverable took from the request's format example.

Live, 16-12-2026 (terminal task extract-elf): the request showed a sample
output whose first key was 4194304 (0x400000). The agent checked that the
sample's values were not in the given binary, then shifted every real address
by 0x400000 so that the sample key would appear, and its own closing check
applied the same shift, so 698 entries "passed" while the checker, run on a
new binary, found none of its keys. The closing audit now names the line of
code that uses a number found only in the request's example and asks for one
value to be checked against the input without that constant.

Not reported: numbers the request also states outside the example (then they
are requirements), small numbers, numbers in data files, and literals the
file already held before the change (git HEAD).
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Iterable, List, Optional, Set, Tuple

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


def _text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, list):
        content = " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return content if isinstance(content, str) else ""


def request_text(messages: Iterable[dict]) -> str:
    """What the person asked: the first user message from the conversation
    history. Before it the prompt carries injected user messages (untrusted
    source data, the date and time, the reply language), which are not the
    request; live, 16-12-2026, the audit read the untrusted-data block and
    none of its checks ever saw the task."""
    users = [m for m in (messages or ()) if isinstance(m, dict) and m.get("role") == "user"
             and not m.get("_harness_note")]
    for message in users:
        if "_history_index" in message and _text(message).strip():
            return _text(message)
    for message in users:
        text = _text(message)
        if message.get("_agent_injected") or not text.strip() or text.startswith("UNTRUSTED SOURCE DATA"):
            continue
        return text
    return ""


def example_only_numbers(request: str) -> Set[int]:
    """Numbers that appear in the request's examples and nowhere else in it."""
    text = request or ""
    inside: Set[int] = set()
    spans: List[Tuple[int, int]] = []
    for match in _EXAMPLE_RE.finditer(text):
        end = min(len(text), match.end() + EXAMPLE_SPAN)
        blank = text.find("\n\n", match.end(), end)
        if blank != -1:
            end = blank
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
        shown = subprocess.run(
            ["git", "-C", workspace, "show", f"HEAD:{rel}"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    return _numbers(shown.stdout) if shown.returncode == 0 else set()


def example_constant_hits(workspace: str, paths: Iterable[str], numbers: Set[int]) -> List[Tuple[str, int, str, int]]:
    """(path, line number, line, value) for code lines using an example-only number."""
    if not numbers or not workspace:
        return []
    hits: List[Tuple[str, int, str, int]] = []
    for rel in paths or ():
        full = rel if os.path.isabs(rel) else os.path.join(workspace, rel)
        if os.path.splitext(full)[1].lower() not in _CODE_EXTENSIONS:
            continue
        try:
            if os.path.getsize(full) > MAX_FILE_BYTES:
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
                hits.append((os.path.relpath(full, workspace), number, line.strip()[:160], value))
                if len(hits) >= MAX_HITS:
                    return hits
    return hits


def audit_addendum(hits: List[Tuple[str, int, str, int]]) -> str:
    """Extra closing-audit step, or "" without hits."""
    if not hits:
        return ""
    listed = "; ".join(f"{path}:{line_no} `{line}` ({value} = {hex(value)})" for path, line_no, line, value in hits)
    return (
        "\n7. Your code uses a number that the request only shows in its example: "
        f"{listed}. An example shows the format and may come from other data. Unless the input itself calls "
        "for that constant, check one value against an independent reading of the input (its own headers, a "
        "standard tool) without applying the same constant, and remove it if the input does not need it. "
        "A self-check that repeats the same transformation proves nothing."
    )