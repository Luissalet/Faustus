"""Point an unattended fix at the upstream project it works on.

When the workspace is the source tree of a published package (its own
``pyproject.toml``, ``setup.cfg``, ``setup.py`` or ``package.json`` names it),
the maintainers may already have fixed the reported problem in a later
release, with tests that pin the exact behaviour. Agents that looked that up
(issue tracker, fix commit) matched those tests; agents that guessed a
reasonable alternative (a generic MIME type, a different place for the fix)
did not (benchmark, 15-12: three repository fixes lost that way).

A name in local metadata is not evidence of publication: a private
application has a ``pyproject.toml`` with a name too. The project counts as
published only when its metadata, its git remote or its README points at a
page of the project's own name on a public code host or package index, and
nothing in the metadata marks it private. A link to another project (a
dependency fetched from a code host, a tool the README mentions) says
nothing about this one. A private repository on a public host cannot be
told apart from here; the search then finds nothing and the run falls back
on the codebase's own conventions.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable, Optional

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
#: Where a published project's source or releases live.
_PUBLIC_HOST_RE = re.compile(
    r"(?:https?://|git@|git://|ssh://(?:git@)?)(?:www\.)?"
    r"(?:github\.com|gitlab\.com|bitbucket\.org|codeberg\.org|sourceforge\.net|sr\.ht|git\.sr\.ht"
    r"|pypi\.org|pypi\.python\.org|npmjs\.com|registry\.npmjs\.org|crates\.io)[/:]([^\s\"'<>)\]]*)",
    re.IGNORECASE,
)
_README_FILES = ("README.rst", "README.md", "README.txt", "README")
#: A trove classifier or flag that keeps a package off the public index.
_PRIVATE_RE = re.compile(r"Private\s*::|\bDo Not Upload\b", re.IGNORECASE)
_METADATA_FILES = ("pyproject.toml", "setup.cfg", "setup.py", "package.json")


def _read(path: Path, limit: int = 200_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit] if path.is_file() else ""
    except OSError:
        return ""


def _slug(text: str) -> str:
    text = text.lower()
    return re.sub(r"[^a-z0-9]+", "", text[:-4] if text.endswith(".git") else text)


def _public_provenance(root: Path, name: str = "") -> bool:
    """Whether the tree itself says where it is published: a page that
    carries this project's own name on a public code host or package index."""
    metadata = "\n".join(_read(root / filename) for filename in _METADATA_FILES)
    if _PRIVATE_RE.search(metadata):
        return False
    slug = _slug(name.rsplit("/", 1)[-1])
    if len(slug) < 3:
        return False
    sources = [metadata, _read(root / ".git" / "config", 20_000)]
    sources += [_read(root / filename, 100_000) for filename in _README_FILES]
    for text in sources:
        for match in _PUBLIC_HOST_RE.finditer(text):
            if slug in {_slug(part) for part in re.split(r"[/#?]", match.group(1))[:3]}:
                return True
    return False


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
    source, or "" when it is not (no git, no package metadata, private, or
    nothing in it pointing at a public code host or package index)."""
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
            return name if _public_provenance(root, name) else ""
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


#: A tool call that reached a code host, a package index or the web.
_UPSTREAM_CALL_RE = re.compile(
    r"github\.com|githubusercontent|gitlab|bitbucket|codeberg|sourceforge|pypi\.org|npmjs|crates\.io"
    r"|https?://(?!localhost|127\.0\.0\.1)",
    re.IGNORECASE,
)
_WEB_TOOL_RE = re.compile(r"web|fetch|search_internet|browse", re.IGNORECASE)


def looked_upstream(messages: Iterable[dict]) -> bool:
    """Whether any tool call of this task went to a code host or the web."""
    for message in messages or ():
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or ():
            function = (call or {}).get("function") or call or {}
            name = str(function.get("name") or "")
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False, default=str)
            if _WEB_TOOL_RE.search(name) or _UPSTREAM_CALL_RE.search(arguments or ""):
                return True
    return False


def audit_addendum(project: str, looked: Optional[bool] = None) -> str:
    """Extra closing-audit step, or "" without a project.

    Live, 16-12-2026: with the start-of-run line and this step in place, two
    Django runs finished without a single request to the code host and lost
    tests the maintainers' fix pins. When the run's tool calls show no such
    request, the step says so instead of "if you have not yet".
    """
    if not project:
        return ""
    if looked is False:
        return (
            f"\n6. This is the source of the published project `{project}`, and none of your tool calls in this "
            "task has reached its issue tracker, repository or the web. Do that now, before you finish: search for "
            "this report and its fix (for example `curl` against the code host's search API for issues and "
            "commits, then the fix commit's diff), compare it with your change and align behaviour, names, values "
            "and tests with the maintainers'. If the network is unavailable, say so in your final answer."
        )
    return (
        f"\n6. This is the source of the published project `{project}`. If you have not yet compared your change "
        "with the maintainers' own fix for this report (issue tracker, fix commit or pull request, later release), "
        "do it now and align behaviour, names and values with theirs where they differ."
    )
