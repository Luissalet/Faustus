"""Public names a change removed from a git workspace.

A fix that deletes a module-level constant, function or class can pass the
repository's own tests and still break every caller that imports the name
(benchmark, 15-12: a settings fix removed ``LEVEL_TAGS`` and the hidden test
importing it failed on three runs out of three). The closing audit of an
unattended run asks the agent to restore what this finds.

Only top-level definitions count: Python ``def``/``class``/``NAME =`` at column
0 and JavaScript/TypeScript ``export`` declarations. Names starting with an
underscore are private. A name still defined, assigned or imported anywhere in
the file now is not reported (it moved, it was rewritten), and test files are
left out: their helpers come and go with the tests.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import List, Tuple

_PY_SUFFIXES = (".py", ".pyi")
_JS_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx")
_PY_DEF = re.compile(r"^(?:async\s+def|def|class)\s+([A-Za-z][A-Za-z0-9_]*)\b")
_PY_ASSIGN = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)\s*(?::[^=]*)?=(?!=)")
_JS_EXPORT = re.compile(
    r"^export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|class|const|let|var|interface|type|enum)\s+([A-Za-z_$][\w$]*)"
)
_MAX_REPORTED = 12


def _is_test_path(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    name = parts[-1]
    return (
        any(p in ("tests", "test", "__tests__", "spec") for p in parts[:-1])
        or name.startswith("test_") or name == "conftest.py"
        or re.search(r"(?:_test|\.test|\.spec)\.[a-z]+$", name) is not None
    )


def _removed_in_diff(diff: str) -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []
    path = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            path = target[2:] if target.startswith("b/") else ""
            if path and _is_test_path(path):
                path = ""  # test helpers come and go with the tests
            continue
        if not path or not line.startswith("-") or line.startswith("---"):
            continue
        body = line[1:]
        name = ""
        if path.endswith(_PY_SUFFIXES):
            m = _PY_DEF.match(body) or _PY_ASSIGN.match(body)
            name = m.group(1) if m else ""
        elif path.endswith(_JS_SUFFIXES):
            m = _JS_EXPORT.match(body)
            name = m.group(1) if m else ""
        if name and not name.startswith("_") and (path, name) not in found:
            found.append((path, name))
    return found


def _still_present(text: str, name: str, path: str) -> bool:
    n = re.escape(name)
    if path.endswith(_PY_SUFFIXES):
        pattern = (
            rf"^(?:async\s+def|def|class)\s+{n}\b|^{n}\s*(?::[^=\n]*)?=|"
            rf"^\s*(?:from\s+\S+\s+)?import\b[^\n]*\b{n}\b|\bglobals\(\)\[['\"]{n}['\"]\]"
        )
    else:
        pattern = rf"\b(?:function\*?|class|const|let|var|interface|type|enum)\s+{n}\b|^export\s*\{{[^}}]*\b{n}\b"
    return re.search(pattern, text, re.M) is not None


def removed_public_names(workspace: str, timeout: float = 10.0) -> List[Tuple[str, str]]:
    """(path, name) pairs for public top-level names the uncommitted changes
    removed. Empty when the folder is not a git work tree or git fails."""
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
    result: List[Tuple[str, str]] = []
    for path, name in _removed_in_diff(proc.stdout):
        try:
            current = (root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            current = ""  # the file itself was deleted: every public name went with it
        if not _still_present(current, name, path):
            result.append((path, name))
        if len(result) >= _MAX_REPORTED:
            break
    return result


def audit_addendum(removed: List[Tuple[str, str]]) -> str:
    """The extra audit step naming what to restore, or "" when nothing was removed."""
    if not removed:
        return ""
    listed = ", ".join(f"`{name}` ({path})" for path, name in removed)
    return (
        "\n5. Your changes removed public names that other code or tests may still import: "
        f"{listed}. Unless the task asks to remove them, restore each one so that it still holds the right "
        "value whenever code reads it. A frozen copy is not enough when the value comes from settings or state "
        "that can change (including overrides applied in tests): find how this codebase keeps other derived "
        "values current (a change signal, hook or listener) and use the same mechanism, then check it with a "
        "quick script that changes the source and reads the name again."
    )
