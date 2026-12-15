"""Point an unattended fix at the upstream project it works on.

When the workspace is the source tree of a published package (its own
``pyproject.toml``, ``setup.cfg``, ``setup.py`` or ``package.json`` names it),
the maintainers may already have fixed the reported problem in a later
release, with tests that pin the exact behaviour. Agents that looked that up
(issue tracker, fix commit) matched those tests; agents that guessed a
reasonable alternative (a generic MIME type, a different place for the fix)
did not (benchmark, 15-12: three repository fixes lost that way).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


def _toml_name(text: str) -> str:
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line.strip("[] ")
            continue
        if section in ("project", "tool.poetry") and line.startswith("name"):
            m = re.match(r"name\s*=\s*[\"']([^\"']+)[\"']", line)
            if m:
                return m.group(1)
    return ""


def _cfg_name(text: str) -> str:
    in_meta = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_meta = line == "[metadata]"
            continue
        if in_meta:
            m = re.match(r"name\s*=\s*(\S+)", line)
            if m:
                return m.group(1)
    return ""


def _setup_py_name(text: str) -> str:
    m = re.search(r"\bsetup\s*\([^)]*?\bname\s*=\s*[\"']([^\"']+)[\"']", text, re.S)
    return m.group(1) if m else ""


def _package_json_name(text: str) -> str:
    try:
        data = json.loads(text)
    except ValueError:
        return ""
    if not isinstance(data, dict) or data.get("private"):
        return ""
    name = data.get("name")
    return name if isinstance(name, str) else ""


def published_project(workspace: str) -> str:
    """The package name of a git work tree that is a published project's
    source, or "" when it is not (no git, no package metadata, private)."""
    if not workspace:
        return ""
    root = Path(workspace)
    if not (root / ".git").exists():
        return ""
    readers = (
        ("pyproject.toml", _toml_name),
        ("setup.cfg", _cfg_name),
        ("setup.py", _setup_py_name),
        ("package.json", _package_json_name),
    )
    for filename, reader in readers:
        path = root / filename
        if not path.is_file():
            continue
        try:
            name = reader(path.read_text(encoding="utf-8", errors="replace")[:200_000]).strip()
        except OSError:
            continue
        if name and _NAME_RE.match(name.lstrip("@").replace("/", "-")):
            return name
    return ""


def upstream_note(project: str) -> str:
    """Directive line for the start of the run, or "" without a project."""
    if not project:
        return ""
    return (
        f"- This workspace is the source of the published project `{project}`. Before you settle on a fix for a "
        "reported problem, check whether its maintainers already fixed it: search the project's issue tracker and "
        "repository (with `curl` against the code host's API or pages, or your web tools) for the report, open the "
        "fix commit or pull request, and match its behaviour, names and tests. If nothing is found or the network "
        "is unavailable, follow the conventions this codebase already uses for the same kind of problem.\n"
    )


def audit_addendum(project: str) -> str:
    """Extra closing-audit step, or "" without a project."""
    if not project:
        return ""
    return (
        f"\n6. This is the source of the published project `{project}`. If you have not yet compared your change "
        "with the maintainers' own fix for this report (issue tracker, fix commit or pull request, later release), "
        "do it now and align behaviour, names and values with theirs where they differ."
    )
