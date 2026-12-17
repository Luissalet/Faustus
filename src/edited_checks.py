"""Existing checks a request edited while it changed the code they exercise.

Why it exists. Measured 17-12-2026, twice with different shapes: a run
changed an implementation and, in the same step, the input of an existing
test in one case and the condition it asserted in the other. Its edited
tests passed. Behaviour the request never asked to change stopped working,
and nothing looked at it again: no public name was removed and no test
failed. A check that passes after being edited shows the new behaviour; it
does not show that what it checked before still holds.

What is reported: places, never values. In a test file that this request
modified and that was unchanged at its start, a code line that was removed,
or changed in something other than a message, while the request also
modified code that is not a test. Attribution comes from the caller: only
files known to have been clean when the request began and modified since
are looked at, so work that was already in the tree is never taken for the
request's own. Without that knowledge nothing is reported.

What is not: lines that were only added, comments, a diagnostic message
reworded, a local name renamed throughout, a value replaced whose earlier
form is still exercised in the file, a change to checks or to documents
alone. Nothing is executed here and the note takes no side: it asks whether
the request calls for the earlier behaviour to change.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

from src.removed_public_names import _is_test_path

_CODE_SUFFIXES = (
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".rb", ".php",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".swift", ".scala", ".sh", ".lua", ".ex", ".exs", ".m", ".pl",
)
_LITERAL = re.compile(r"'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\"|(?<![\w.])\d+(?:\.\d+)?(?![\w.])")
_COMMENT_LINE = re.compile(r"^\s*(?:#|//|/\*|\*|--\s|\"\"\"|''')")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BINDS = r"(?:^\s*{n}\s*(?::[^=]*)?=(?!=)|\bfor\s+{n}\b|\bas\s+{n}\b|\b(?:def|function)\s+\w+\([^)]*\b{n}\b|\b(?:let|const|var)\s+{n}\b)"
_MESSAGE_WORDS = 4
_MAX_REPORTED = 8

Place = Tuple[str, int, str]  # path, line in the file as it is now, kind


def _is_code(path: str) -> bool:
    return path.lower().endswith(_CODE_SUFFIXES)


def _code(line: str) -> str:
    """A line without a trailing comment; "" for blank and comment-only lines."""
    if not line.strip() or _COMMENT_LINE.match(line):
        return ""
    masked = _LITERAL.sub(lambda m: "\x00" * len(m.group(0)), line)
    cut = re.search(r"\s(?:#|//)", masked)
    return (line[:cut.start()] if cut else line).rstrip()


def _shape(line: str) -> Tuple[str, List[str]]:
    literals = _LITERAL.findall(line)
    return re.sub(r"\s+", " ", _LITERAL.sub("\x00", line)).strip(), literals


def _value(literal: str) -> str:
    return literal[1:-1] if literal[:1] in "'\"" else literal


def _message(literal: str) -> bool:
    return literal[:1] in "'\"" and len(_value(literal).split()) >= _MESSAGE_WORDS


def _exercised(code_text: str, literal: str) -> bool:
    value = re.escape(_value(literal))
    if literal[:1] in "'\"":
        return re.search(rf"'{value}'|\"{value}\"", code_text) is not None
    return re.search(rf"(?<![\w.]){value}(?![\w.])", code_text) is not None


def _renamed(before: str, after: str, hunk_removed: List[str], code_text: str) -> bool:
    """`after` is `before` with one local name replaced throughout: the name is
    bound in the lines that changed, is not an attribute, and is gone from the file."""
    old_tokens = re.findall(r"\.?\w+|[^\w\s]", before)
    new_tokens = re.findall(r"\.?\w+|[^\w\s]", after)
    if len(old_tokens) != len(new_tokens):
        return False
    swaps = {(a, b) for a, b in zip(old_tokens, new_tokens) if a != b}
    if len(swaps) != 1:
        return False
    (old, new), = swaps
    if old.startswith(".") or not re.fullmatch(r"[A-Za-z_]\w*", old) or not re.fullmatch(r"[A-Za-z_]\w*", new):
        return False
    bound = re.compile(_BINDS.format(n=re.escape(old)))
    if not any(bound.search(line) for line in hunk_removed):
        return False
    return re.search(rf"(?<![\w.]){re.escape(old)}(?!\w)", code_text) is None


_IMPORT = re.compile(r"^\s*(?:from\s+(\S+)\s+import\s+(.+)|import\s+(.+))$")


def _imports(line: str) -> Optional[Tuple[str, frozenset]]:
    """(module, names bound) of an import line, or None."""
    match = _IMPORT.match(line)
    if not match:
        return None
    names = match.group(2) if match.group(1) else match.group(3)
    bound = frozenset(n.strip(" ()\\") for n in names.split(",") if n.strip(" ()\\"))
    return (match.group(1) or ""), bound


def _widened_import(before: str, after: str) -> bool:
    """`after` binds everything `before` bound, from the same place, and more."""
    old, new = _imports(before), _imports(after)
    return bool(old and new and old[0] == new[0] and old[1] <= new[1])


def _hunk_places(path: str, start: int, removed: List[str], added: List[str], code_text: str,
                 file_removed: List[str]) -> List[Place]:
    old = [c for c in (_code(line) for line in removed) if c]
    new = [(offset, c) for offset, c in ((i, _code(line)) for i, line in enumerate(added)) if c]
    if not old:
        return []
    if not new:
        return [(path, start, "removed")]
    places: List[Place] = []
    free = list(new)
    for line in old:
        shape, literals = _shape(line)
        same = next((i for i, (_, other) in enumerate(free) if _shape(other)[0] == shape), None)
        if same is not None:
            offset, other = free.pop(same)
            changed = [(a, b) for a, b in zip(literals, _shape(other)[1]) if _value(a) != _value(b)]
            if not changed or all(_message(a) and _message(b) for a, b in changed):
                continue  # identical, or only a message reworded
            if all(_exercised(code_text, a) for a, _ in changed):
                continue  # the earlier value is still exercised
            places.append((path, start + offset, "value"))
            continue
        widened = next((i for i, (_, other) in enumerate(free) if _widened_import(line, other)), None)
        if widened is not None:
            free.pop(widened)
            continue
        renamed = next((i for i, (_, other) in enumerate(free)
                        if _renamed(line, other, file_removed, code_text)), None)
        if renamed is not None:
            free.pop(renamed)
            continue
        offset = free.pop(0)[0] if free else 0
        places.append((path, start + offset, "condition"))
    return places


def _places_in_diff(diff: str, texts: dict) -> List[Place]:
    places: List[Place] = []
    path = ""
    start = 0
    removed: List[str] = []
    added: List[str] = []
    hunks: List[Tuple[int, List[str], List[str]]] = []

    def flush() -> None:
        if removed or added:
            hunks.append((start, list(removed), list(added)))
        removed.clear()
        added.clear()

    def close_file() -> None:
        flush()
        if path and hunks:
            code_text = "\n".join(_code(line) for line in texts.get(path, "").splitlines())
            file_removed = [c for _, lines, _ in hunks for c in (_code(line) for line in lines) if c]
            for at, gone, came in hunks:
                for place in _hunk_places(path, at, gone, came, code_text, file_removed):
                    if place not in places:
                        places.append(place)
        hunks.clear()

    for line in diff.splitlines():
        if line.startswith("diff --git"):
            close_file()
            path = ""
            continue
        header = _HUNK.match(line)
        if header:
            flush()
            start = int(header.group(3)) or int(header.group(1))
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            path = target[2:] if target.startswith("b/") else ""
            continue
        if line.startswith("--- ") and not removed and not added:
            continue
        if line.startswith("-"):
            removed.append(line[1:])
        elif line.startswith("+"):
            added.append(line[1:])
    close_file()
    return places


def edited_checks(workspace: str, own_paths: Optional[Iterable[str]], timeout: float = 10.0) -> List[Place]:
    """Places where this request edited existing checks while it also changed
    code that is not a test. `own_paths` are the files, relative to the
    workspace, that were clean when the request began and modified since;
    None or empty reports nothing."""
    root = Path(workspace or "")
    own = sorted({str(p).replace("\\", "/") for p in (own_paths or ()) if p})
    checks = [p for p in own if _is_test_path(p) and _is_code(p)]
    if not workspace or not root.is_dir() or not checks:
        return []
    if not any(_is_code(p) and not _is_test_path(p) for p in own):
        return []
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "diff", "--no-color", "--no-ext-diff", "--relative",
             "-U0", "HEAD", "--", *checks],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    texts = {}
    for path in checks:
        try:
            texts[path] = (root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            texts[path] = ""
    return _places_in_diff(proc.stdout, texts)[:_MAX_REPORTED]


def audit_addendum(places: List[Place]) -> str:
    """The extra audit step naming where existing checks were edited, or ""."""
    if not places:
        return ""
    by_path: dict = {}
    for path, line, kind in places:
        by_path.setdefault(path, []).append(f"line {line}" + (" (removed)" if kind == "removed" else ""))
    listed = "; ".join(f"`{path}` " + ", ".join(items) for path, items in by_path.items())
    return (
        "\n- This request edited existing checks while it changed the code they exercise: " + listed + ". A check "
        "that passes after you edited it shows the new behaviour; it does not show that what it checked before still "
        "holds. For each place, ask first whether some implementation satisfies both the request and the check as "
        "it stood. Read the situation the check set up from its inputs and fixtures, not from its name or message: "
        "it usually differs in some input from the situation the request describes, and code can tell the two apart. "
        "If such an implementation exists, the check as it stood should pass next to a new one for what was "
        "requested. Keep the edit only if you can show that none exists, and say why. Where it is allowed, run the "
        "check as it stood before your edit against the code as it is now, in an isolated copy that leaves your work "
        "untouched, and report what it shows. State what was left unverified."
    )
