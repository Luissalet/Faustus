"""Values of existing checks that a change replaced instead of adding to.

Why it exists. Measured 17-12-2026: asked to change the names it hands to a
dependency, a run also changed the names it accepted from its own callers,
and rewrote the existing test so that it used the new names only. The edited
tests passed. The earlier inputs, which callers still used, stopped working
and nothing checked them any more. No public name was removed and no test
failed, so nothing else in the audit could see it.

What is reported: in a test file the uncommitted change touches, a line that
is the same as before except for a literal (a string or a number), when the
earlier literal no longer appears anywhere in that file and the change also
touches code that is not a test. That is a check whose earlier value stopped
being exercised while the implementation moved.

What is not: a test that was only added, a renamed variable (no literal
changed), both values present (parametrised or kept side by side), a change
that touches tests alone. Long literals are left out, so no body of data is
echoed. Nothing is executed here and the note takes no side: it asks what the
check protected and whether the request changes it.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import List, Tuple

from src.removed_public_names import _is_test_path

_LITERAL = re.compile(r"'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\"|(?<![\w.])\d+(?:\.\d+)?(?![\w.])")
_MAX_LITERAL = 40
_MAX_REPORTED = 6


def _shape(line: str) -> Tuple[str, List[str]]:
    """A line with its literals taken out, and the literals."""
    literals = _LITERAL.findall(line)
    return re.sub(r"\s+", " ", _LITERAL.sub("\x00", line)).strip(), literals


def _value(literal: str) -> str:
    return literal[1:-1] if literal[:1] in "'\"" else literal


def _replacements(removed: List[str], added: List[str]) -> List[Tuple[str, str]]:
    """(earlier, new) literals of lines that are otherwise the same."""
    found: List[Tuple[str, str]] = []
    free = [_shape(line) for line in added]
    for line in removed:
        shape, old = _shape(line)
        if not old:
            continue
        for index, (other, new) in enumerate(free):
            if other != shape or len(new) != len(old) or new == old:
                continue
            for before, after in zip(old, new):
                if _value(before) != _value(after):
                    found.append((before, after))
            del free[index]
            break
    return found


def _pairs_in_diff(diff: str) -> Tuple[List[Tuple[str, str, str]], bool]:
    """((path, earlier, new) for test files, whether non-test code changed too)."""
    pairs: List[Tuple[str, str, str]] = []
    path = ""
    other_code = False
    removed: List[str] = []
    added: List[str] = []

    def flush() -> None:
        if path and _is_test_path(path) and removed and added:
            for before, after in _replacements(removed, added):
                pairs.append((path, before, after))
        removed.clear()
        added.clear()

    for line in diff.splitlines():
        if line.startswith("diff --git") or line.startswith("@@"):
            flush()
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            path = target[2:] if target.startswith("b/") else ""
            if path and not _is_test_path(path):
                other_code = True
            continue
        if line.startswith("--- "):
            continue
        if line.startswith("-"):
            removed.append(line[1:])
        elif line.startswith("+"):
            added.append(line[1:])
    flush()
    return pairs, other_code


def _still_exercised(text: str, literal: str) -> bool:
    value = re.escape(_value(literal))
    if literal[:1] in "'\"":
        return re.search(rf"'{value}'|\"{value}\"", text) is not None
    return re.search(rf"(?<![\w.]){value}(?![\w.])", text) is not None


def replaced_inputs(workspace: str, timeout: float = 10.0) -> List[Tuple[str, str, str]]:
    """(path, earlier, new) for literals of existing checks the uncommitted
    change replaced and no longer exercises. Empty when the folder is not a
    git work tree, git fails, or the change touches tests alone."""
    root = Path(workspace or "")
    if not workspace or not root.is_dir():
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "diff", "--no-color", "--no-ext-diff", "-M", "-U0", "HEAD", "--"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    pairs, other_code = _pairs_in_diff(proc.stdout)
    if not other_code:
        return []
    result: List[Tuple[str, str, str]] = []
    texts: dict = {}
    for path, before, after in pairs:
        if len(before) > _MAX_LITERAL or len(after) > _MAX_LITERAL or not _value(before).strip():
            continue
        if path not in texts:
            try:
                texts[path] = (root / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                texts[path] = ""
        if _still_exercised(texts[path], before) or (path, before, after) in result:
            continue
        result.append((path, before, after))
        if len(result) >= _MAX_REPORTED:
            break
    return result


def audit_addendum(found: List[Tuple[str, str, str]]) -> str:
    """The extra audit step naming what stopped being checked, or ""."""
    if not found:
        return ""
    by_path: dict = {}
    for path, before, after in found:
        by_path.setdefault(path, []).append(f"`{before}` became `{after}`")
    listed = "; ".join(f"in `{path}` " + ", ".join(items) for path, items in by_path.items())
    return (
        "\n- This change replaced values in existing checks instead of adding to them: " + listed + ". The earlier "
        "values are no longer exercised in those files. For each, say what earlier behaviour the check protected and "
        "whether the request changes it. Where the request leaves that behaviour in place it must still work: check "
        "the earlier value as well as the new one. Where the request changes it, check that the earlier value is now "
        "handled the way the request says."
    )
