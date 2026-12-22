"""Where a project says its own source is published: local evidence only.

A checkout of a published project is often behind it. Whoever works in that
checkout may read the published history of the files they touch, as a
developer would, but only once it is known WHICH repository that is, and
that is not something to guess. This module reads what the workspace itself
declares and nothing else: no network, no model, nothing run or imported.

Evidence, in the order it is read:

* the remotes in the workspace's own git configuration;
* fields that a packaging format defines for the source repository, read
  with that format's parser: `[project.urls]` and `[tool.poetry]` in
  `pyproject.toml`, `[metadata]` in `setup.cfg`, `repository` in
  `package.json` and in `Cargo.toml`, the `module` line of `go.mod`;
* `setup.py`, through its syntax tree only: the literal `url=` and
  `project_urls=` arguments of the one call to the packaging library's
  `setup`, written as a statement of the module (or under the usual
  `if __name__ == "__main__":`), with that name imported from the library
  and bound nowhere else. The file is never executed. A call that unpacks
  other arguments, a second call spelled `setup`, a method of that name or
  a table with a label written twice tell nothing.

A README, a comment, the folder's name, a dependency's address or a name
that happens to match prove nothing and are not read. A home page is kept
apart from a repository (`kind == "home"`): it is only a possibility.
Two addresses are the same repository when they are the same text once the
host's case is set aside; the case of a path is not assumed away.

A manifest that marks its package private (`"private": true`, a
`Private ::` classifier, `publish = false`) says that package is not sent
to its registry. `pyproject.toml`, `setup.cfg` and `setup.py` describe one
package together: private in one is private for the three. What a private
package's manifests declare is not used, and when no other package of the
project names a repository the project counts as private. A manifest
whose own marking is written twice is taken as private.

"established" is a statement about declarations: one repository is named.
It is neither permission to contact it nor proof that it holds this
workspace's history; that is decided by whoever connects, before and after
connecting (see `src/origin_reader.py`).
"""
from __future__ import annotations

import ast
import configparser
import json
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from src.process_hidden import run_hidden

#: Bytes read of any one file; a larger manifest is not read at all.
MAX_BYTES = 400_000
#: Seconds for the one local git call.
GIT_SECONDS = 5.0

#: Labels under which a table of links names the source repository itself.
_SOURCE_LABELS = frozenset({"source", "sourcecode", "sources", "repository", "repo", "code"})
_HOME_LABELS = frozenset({"homepage", "home", "url"})
#: Libraries whose `setup` describes a package.
_PACKAGING = ("setuptools", "distutils.core")

_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]{1,100}$")
_SCP = re.compile(r"^(?:[A-Za-z0-9._-]+@)?([A-Za-z0-9.-]+):(?!/)([^\s]+)$")
_PRIVATE = re.compile(r"^\s*Private\s*::", re.IGNORECASE)


@dataclass(frozen=True)
class Candidate:
    url: str          #: https address of a repository, normalised
    declared_in: str  #: the file that declares it, relative to the root
    field: str        #: the field of that file that carries it
    kind: str         #: "remote", "declared" (a source field) or "home"


@dataclass(frozen=True)
class Identity:
    """status: "established" (one repository, by a remote or a source field),
    "possible" (only a home page shaped like a repository), "ambiguous"
    (different repositories are named: none is chosen), "private" or "none"."""
    status: str
    url: str = ""
    candidates: Tuple[Candidate, ...] = ()
    private_in: Tuple[str, ...] = ()


def normalise(raw: Any) -> Optional[str]:
    """The https address of the repository `raw` names, or None when it is
    not plainly one: credentials, a port, a query, a fragment, an address
    by number or a path with nothing in it are all refused, not repaired."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 300 or any(c.isspace() for c in text):
        return None
    if text.startswith("git+"):
        text = text[4:]
    port = None
    extra = ""
    if "://" not in text:
        scp = _SCP.match(text)
        if not scp:
            return None
        host, path = scp.group(1), scp.group(2)
    else:
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError:
            return None
        if parts.scheme not in ("https", "http", "ssh", "git"):
            return None
        if parts.password or (parts.username and parts.scheme in ("https", "http")):
            return None
        host, path, extra = parts.hostname or "", parts.path, parts.query + parts.fragment
    if port is not None or extra:
        return None
    host = host.lower().rstrip(".")
    if not _HOST.match(host) or host.rsplit(".", 1)[-1].isdigit():
        return None
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    segments = path.split("/") if path else []
    if not segments or not all(_SEGMENT.match(s) and s not in (".", "..") for s in segments):
        return None
    return "https://" + host + "/" + "/".join(segments)


def _label(text: Any) -> str:
    return re.sub(r"[^a-z]", "", str(text).lower())


def _read(root: Path, name: str) -> Optional[str]:
    """The manifest's text when, links followed, it is a file of the
    workspace's own top folder and no larger than the limit; the limit is
    applied to what is read, not to what the file said its size was."""
    try:
        base = root.resolve(strict=True)
        path = (root / name).resolve(strict=True)
        if path.parent != base or not path.is_file():
            return None
        with open(path, "rb") as handle:
            data = handle.read(MAX_BYTES + 1)
    except (OSError, RuntimeError, ValueError):
        return None
    if len(data) > MAX_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


class _Found:
    def __init__(self) -> None:
        self.candidates: List[Candidate] = []

    def add(self, raw: Any, where: str, name: str, kind: str) -> None:
        url = normalise(raw)
        if url is None:
            return
        # Outside a remote, an address counts only with the shape of a
        # repository's: a host alone, or one word after it, is a site.
        if kind != "remote" and url.count("/") < 4:
            return
        self.candidates.append(Candidate(url, where, name, kind))

    def links(self, table: Any, where: str, name: str) -> None:
        if not isinstance(table, dict):
            return
        for label, value in table.items():
            norm = _label(label)
            if norm in _SOURCE_LABELS:
                self.add(value, where, f"{name}.{label}", "declared")
            elif norm in _HOME_LABELS:
                self.add(value, where, f"{name}.{label}", "home")


#: What a reader returns: what the manifest declares, and whether it marks its package private.
_Told = Tuple[_Found, bool]
_NOTHING: _Told = (_Found(), False)


def _private_classifiers(values: Any) -> bool:
    return isinstance(values, (list, tuple)) and any(isinstance(v, str) and _PRIVATE.match(v) for v in values)


def _pyproject(text: str, where: str) -> _Told:
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError):
        return _NOTHING
    own = _Found()
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    own.links(project.get("urls"), where, "project.urls")
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    poetry = tool.get("poetry") if isinstance(tool.get("poetry"), dict) else {}
    own.add(poetry.get("repository"), where, "tool.poetry.repository", "declared")
    own.add(poetry.get("homepage"), where, "tool.poetry.homepage", "home")
    own.links(poetry.get("urls"), where, "tool.poetry.urls")
    return own, _private_classifiers(project.get("classifiers")) or _private_classifiers(poetry.get("classifiers"))


def _setup_cfg(text: str, where: str) -> _Told:
    parser = configparser.RawConfigParser(strict=True, interpolation=None)
    try:
        parser.read_string(text)
    except (configparser.Error, ValueError):
        return _NOTHING      # a section or an option written twice is one of them
    if not parser.has_section("metadata"):
        return _NOTHING
    own = _Found()
    meta = dict(parser.items("metadata"))
    private = any(_PRIVATE.match(line) for line in (meta.get("classifiers") or "").splitlines())
    table: Dict[str, str] = {}
    for line in (meta.get("project_urls") or "").splitlines():
        label, sep, value = line.partition("=")
        if sep and label.strip():
            if _label(label) in {_label(k) for k in table}:
                return _Found(), private    # a label written twice: which address is meant is not told
            table[label.strip()] = value.strip()
    own.add(meta.get("url"), where, "metadata.url", "home")
    own.links(table, where, "metadata.project_urls")
    return own, private


def _text(node: Optional[ast.AST]) -> Optional[str]:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _table(node: Optional[ast.AST]) -> Optional[Dict[str, str]]:
    """A dictionary written out in full, text to text, no label twice; None otherwise."""
    if not isinstance(node, ast.Dict):
        return None
    out: Dict[str, str] = {}
    for key, value in zip(node.keys, node.values):
        label, address = _text(key), _text(value)
        if label is None or address is None or _label(label) in {_label(k) for k in out}:
            return None
        out[label] = address
    return out


def _is_main_guard(test: ast.AST) -> bool:
    return (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and test.left.id == "__name__"
            and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq) and len(test.comparators) == 1
            and _text(test.comparators[0]) == "__main__")


def _bound(tree: ast.AST) -> Dict[str, int]:
    """How many times each name is given a meaning anywhere in the file."""
    counts: Dict[str, int] = {}
    for node in ast.walk(tree):
        names: List[str] = []
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.asname or alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names = [node.id]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names = list(node.names)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            names = [node.name]
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names = [node.rest]
        for name in names:
            counts[name] = counts.get(name, 0) + 1
    return counts


def _setup_call(tree: ast.Module) -> Optional[ast.Call]:
    """The packaging library's `setup`, called once as a statement of the module."""
    bound = _bound(tree)
    if any(isinstance(node, ast.Attribute) and node.attr == "setup" and isinstance(node.ctx, (ast.Store, ast.Del))
           for node in ast.walk(tree)):
        return None     # the library's own name was given another meaning
    by_name = by_module = 0     # the line of the import that brings the name, 0 when there is none
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in _PACKAGING:
            if any(alias.name == "setup" and alias.asname is None for alias in node.names):
                by_name = by_name or node.lineno
        elif isinstance(node, ast.Import):
            if any(alias.name == "setuptools" and alias.asname is None for alias in node.names):
                by_module = by_module or node.lineno
    statements = list(tree.body)
    for node in tree.body:
        if isinstance(node, ast.If) and not node.orelse and _is_main_guard(node.test):
            statements.extend(node.body)
    calls = []
    for node in statements:
        call = node.value if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) else None
        if call is None:
            continue
        func = call.func
        if isinstance(func, ast.Name) and func.id == "setup" and 0 < by_name < call.lineno and bound.get("setup") == 1:
            calls.append(call)
        elif (isinstance(func, ast.Attribute) and func.attr == "setup" and isinstance(func.value, ast.Name)
              and func.value.id == "setuptools" and 0 < by_module < call.lineno and bound.get("setuptools") == 1):
            calls.append(call)
    spelled = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and (
        (isinstance(node.func, ast.Name) and node.func.id == "setup")
        or (isinstance(node.func, ast.Attribute) and node.func.attr == "setup"))]
    return calls[0] if len(calls) == 1 and len(spelled) == 1 else None


def _setup_py(text: str, where: str) -> _Told:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return _NOTHING
    call = _setup_call(tree)
    if call is None:
        return _NOTHING
    if call.args or any(keyword.arg is None for keyword in call.keywords):
        return _NOTHING  # arguments unpacked from elsewhere may replace what is written here
    given = {keyword.arg: keyword.value for keyword in call.keywords}
    if len(given) != len(call.keywords):
        return _NOTHING  # an argument written twice: the syntax allows it, the call would not run
    classifiers = given.get("classifiers")
    private = isinstance(classifiers, (ast.List, ast.Tuple)) and _private_classifiers([_text(e) for e in classifiers.elts])
    own = _Found()
    own.add(_text(given.get("url")), where, "setup(url=)", "home")
    own.links(_table(given.get("project_urls")), where, "setup(project_urls=)")
    return own, private


class _Twice(ValueError):
    pass


def _once(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise _Twice(key)
        out[key] = value
    return out


def _package_json(text: str, where: str) -> _Told:
    try:
        data = json.loads(text, object_pairs_hook=_once)
    except _Twice:
        return _Found(), True       # a key written twice: what it says about itself cannot be relied on
    except (ValueError, RecursionError):
        return _NOTHING
    if not isinstance(data, dict):
        return _NOTHING
    own = _Found()
    repository = data.get("repository")
    if isinstance(repository, dict):
        repository = repository.get("url")
    own.add(repository, where, "repository", "declared")
    own.add(data.get("homepage"), where, "homepage", "home")
    return own, data.get("private") is True


def _cargo(text: str, where: str) -> _Told:
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError):
        return _NOTHING
    package = data.get("package") if isinstance(data.get("package"), dict) else {}
    own = _Found()
    own.add(package.get("repository"), where, "package.repository", "declared")
    own.add(package.get("homepage"), where, "package.homepage", "home")
    return own, package.get("publish") is False


def _go_mod(text: str, where: str) -> _Told:
    own = _Found()
    for line in text.splitlines():
        words = line.split()
        if len(words) == 2 and words[0] == "module":
            own.add("https://" + words[1].strip('"'), where, "module", "declared")
            break
    return own, False


#: Manifests that describe one package together, by packaging system.
_PACKAGES = ((("pyproject.toml", _pyproject), ("setup.cfg", _setup_cfg), ("setup.py", _setup_py)),
             (("package.json", _package_json),), (("Cargo.toml", _cargo),), (("go.mod", _go_mod),))
MANIFESTS = tuple(name for package in _PACKAGES for name, _ in package)


def _remotes(root: Path, found: _Found) -> None:
    if not (root / ".git").exists():
        return
    try:
        proc = run_hidden(
            ["git", "--no-optional-locks", "-C", str(root), "config", "--local", "--get-regexp", r"^remote\..+\.url$"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=GIT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return
    if proc.returncode != 0:
        return
    for line in proc.stdout.splitlines():
        name, _, value = line.partition(" ")
        found.add(value, ".git/config", name, "remote")


def identify(workspace: str) -> Identity:
    """What the workspace declares about where its source is published."""
    root = Path(workspace or "")
    if not workspace or not root.is_dir():
        return Identity("none")
    found = _Found()
    private: List[str] = []
    _remotes(root, found)
    for package in _PACKAGES:
        told = []
        for name, reader in package:
            text = _read(root, name)
            if text is not None:
                told.append((name, *reader(text, name)))
        marked = [name for name, _, is_private in told if is_private]
        if marked:
            private.extend(marked)      # nothing that package's manifests declare is used
            continue
        for _, own, _ in told:
            found.candidates.extend(own.candidates)
    candidates = tuple(found.candidates)
    private_in = tuple(private)
    named = [c for c in candidates if c.kind != "home"]
    if not named:
        if private_in:
            return Identity("private", candidates=candidates, private_in=private_in)
        homes = {c.url for c in candidates}
        if len(homes) == 1:
            return Identity("possible", candidates[0].url, candidates, private_in)
        return Identity("ambiguous" if homes else "none", candidates=candidates, private_in=private_in)
    if len({c.url for c in named}) > 1:
        return Identity("ambiguous", candidates=candidates, private_in=private_in)
    return Identity("established", named[0].url, candidates, private_in)
