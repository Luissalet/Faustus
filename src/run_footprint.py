"""Describe observed workspace changes without inferring their author.

Compare path, size and modification time at the start and closing audit.
A concurrent writer can change the same tree. Large trees are skipped.

Why it exists. Several lost tasks had the same shape: the work was right and the state left
behind was not what the request described. A test binary and a cache stayed
in a folder that had to hold one file; a value was replaced in a file outside
the scope of the request; a source tree was unpacked next to the folder it
was asked for. Each was patched with its own sentence in the audit. The
general tool is to show the agent its own footprint: the files created,
modified and deleted since the run began, and let it hold that list against
the request.
"""
from __future__ import annotations

import logging
import os
import subprocess
from collections import OrderedDict
from typing import Dict, FrozenSet, List, Optional, Tuple

from src.process_hidden import run_hidden

logger = logging.getLogger(__name__)

MAX_FILES = 40000
MAX_LISTED = 12
_SKIP_DIRS = frozenset({".git", "node_modules", ".faustus", ".faustus-tmp", ".venv", "venv", ".tox"})
_KEEP = 64

Snapshot = Dict[str, Tuple[int, int]]
_START: "OrderedDict[str, Tuple[str, Snapshot]]" = OrderedDict()
#: Files that already differed from the last commit when the run began (None: not known).
_DIRTY: Dict[str, Optional[FrozenSet[str]]] = {}


#: The commit checked out and where each branch and tag pointed when the run began (None: not known).
_REFS: Dict[str, Optional[Tuple[str, Dict[str, str]]]] = {}
_HISTORY_REFS = ("refs/heads/", "refs/tags/", "refs/remotes/")
_MAX_HISTORY_CHECKS = 12


def _git(root: str, *args: str, timeout: float = 15.0) -> Optional[subprocess.CompletedProcess]:
    try:
        return run_hidden(["git", "--no-optional-locks", "-C", root, *args], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _refs(root: str) -> Optional[Tuple[str, Dict[str, str]]]:
    """(commit checked out, {branch or tag: commit}) of the repository at root, or None when it is not one."""
    head = _git(root, "rev-parse", "--verify", "-q", "HEAD")
    listed = _git(root, "for-each-ref", "--format=%(refname) %(objectname) %(*objectname)")
    if head is None or listed is None or listed.returncode != 0:
        return None
    refs = {}
    for line in listed.stdout.splitlines():
        fields = line.split()
        # An annotated tag is an object of its own: what it keeps in history is the commit it points to.
        if len(fields) >= 2 and fields[0].startswith(_HISTORY_REFS):
            refs[fields[0]] = fields[2] if len(fields) >= 3 else fields[1]
    return (head.stdout.strip() if head.returncode == 0 else ""), refs


def history_changes(key: Optional[str], root: Optional[str]) -> Optional[List[str]]:
    """What the run took out of the repository's history, as facts anyone can
    check: branches and tags that were there and are gone, and commits they
    (or the checkout) pointed to that nothing reaches any more. New commits,
    new branches and a change of branch are not in it. None when not known."""
    start = _REFS.get(key) if key and root else None
    began = _START.get(key) if key else None
    if not start or not began or os.path.abspath(root) != began[0]:
        return None
    now = _refs(root)
    if now is None:
        return None
    head_then, refs_then = start
    head_now, refs_now = now
    facts: List[str] = []
    gone = sorted(name for name in refs_then if name not in refs_now)
    if gone:
        facts.append(f"{len(gone)} branch or tag reference(s) that existed at the start are gone: {_listed(gone)}")
    # Only what went or moved can have lost anything: a reference that still
    # points where it did keeps its commit reachable by itself.
    owners: "OrderedDict[str, str]" = OrderedDict()
    if head_then and head_then != head_now:
        owners[head_then] = "the commit checked out at the start"
    for name, sha in sorted(refs_then.items()):
        if refs_now.get(name) != sha:
            owners.setdefault(sha, f"`{name}` at the start")
    for sha, owner in list(owners.items())[:_MAX_HISTORY_CHECKS]:
        # Asked of the bare name: exit 1 is "no such object"; anything else is
        # a failure to read, and nothing is claimed from it.
        there = _git(root, "cat-file", "-e", sha)
        if there is None or there.returncode not in (0, 1):
            continue
        if there.returncode == 1:
            facts.append(f"commit {sha[:10]} ({owner}) is no longer in the repository")
            continue
        probe = _git(root, "rev-list", "-n", "1", sha, "--not", "--all", "HEAD")
        if probe is None or probe.returncode != 0:
            continue                      # could not be read: nothing is claimed
        if probe.stdout.strip():
            facts.append(f"commit {sha[:10]} ({owner}) is still in the repository but no branch or tag reaches it")
    return facts


def history_addendum(facts: Optional[List[str]]) -> str:
    if not facts:
        return ""
    return (
        "\n- The repository's history changed since this request started (possibly by other writers): "
        + "; ".join(facts[:8]) + ". "
        "Find out what did it before touching anything. If this run did and the request did not ask for history "
        "to be removed or rewritten, say so in your answer; a commit nothing reaches may still be listed by the "
        "reflog. Do not remove what would undo a step."
    )


def _dirty_paths(root: str, timeout: float = 30.0, quiet: bool = False) -> Optional[FrozenSet[str]]:
    """Paths under root that differ from the last commit, or None when that
    cannot be told. Reads only: it takes no lock another git command would wait on."""
    try:
        proc = run_hidden(
            ["git", "--no-optional-locks", "-C", root, "diff", "--name-only", "--relative", "-z", "HEAD", "--"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as err:
        logger.info("[harness] start state: what already differed from the last commit is not known (%s)",
                    type(err).__name__)
        return None
    if proc.returncode != 0:
        lines = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]
        # git's own verdict, not the usage text it may print around it
        first = next((line for line in lines if line.startswith(("fatal:", "error:"))), "") or (
            "not a repository, or no commit yet" if any(line.startswith("usage:") for line in lines) else "")
        logger.info("[harness] start state: what already differed from the last commit is not known "
                    "(git exit %s: %s)", proc.returncode, first[:160] or "no message")
        return None
    found = frozenset(p for p in proc.stdout.split("\0") if p)
    if not quiet:
        logger.info("[harness] start state: %d file(s) already differed from the last commit", len(found))
    return found


def scan(root: str) -> Optional[Snapshot]:
    """Relative path -> (size, mtime_ns) for every file under root; None when
    root is missing or holds more than MAX_FILES files."""
    if not root or not os.path.isdir(root):
        return None
    found: Snapshot = {}
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in names:
            full = os.path.join(base, name)
            try:
                st = os.stat(full, follow_symlinks=False)
            except OSError:
                continue
            found[os.path.relpath(full, root).replace(os.sep, "/")] = (st.st_size, st.st_mtime_ns)
            if len(found) > MAX_FILES:
                return None
    return found


def remember(key: Optional[str], root: Optional[str]) -> None:
    """Keep the state of root at the start of the run `key` (first call wins)."""
    if not key or not root or key in _START:
        return
    snap = scan(root)
    if snap is None:
        logger.info("[harness] start state: not kept (no folder, or more than %d files)", MAX_FILES)
        return
    _START[key] = (os.path.abspath(root), snap)
    _DIRTY[key] = _dirty_paths(root)
    _REFS[key] = _refs(root)
    while len(_START) > _KEEP:
        _old = _START.popitem(last=False)[0]
        _DIRTY.pop(_old, None)
        _REFS.pop(_old, None)


def existed(key: Optional[str], path: str) -> bool:
    """Whether `path` (relative to the root) was there when the run began; False when not known."""
    start = _START.get(key) if key else None
    return bool(start) and str(path or "").replace("\\", "/") in start[1]


def own_changes(key: Optional[str], root: Optional[str]) -> Optional[Tuple[List[str], List[str]]]:
    """(own, changed): the files that differ from the last commit now, and of
    those the ones that matched it when the run began, whose difference is
    therefore this run's own. None when either state is not known. It does
    not depend on the scan of the tree: version control answers both."""
    before = _DIRTY.get(key) if key else None
    start = _START.get(key) if key else None
    if before is None or not root or not start or os.path.abspath(root) != start[0]:
        return None
    now = _dirty_paths(root, quiet=True)
    if now is None:
        return None
    changed = sorted(now)
    return [p for p in changed if p not in before], changed


#: What running code leaves behind by itself: not something a request made.
_BYPRODUCT_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis",
                             ".cache", ".ipynb_checkpoints", "htmlcov"})
_BYPRODUCT_SUFFIXES = (".pyc", ".pyo")
_BYPRODUCT_NAMES = frozenset({".coverage", ".DS_Store", "Thumbs.db"})


def created_files(key: Optional[str], root: Optional[str]) -> Optional[List[str]]:
    """Files under root that were not there when the run began, leaving out
    what running code leaves behind by itself. None without a start state."""
    start = _START.get(key) if key and root else None
    if not start or os.path.abspath(root) != start[0]:
        return None
    after = scan(root)
    if after is None:
        return None
    made = []
    for path in after:
        if path in start[1]:
            continue
        parts = path.split("/")
        if parts[-1] in _BYPRODUCT_NAMES or path.endswith(_BYPRODUCT_SUFFIXES) or _BYPRODUCT_DIRS.intersection(parts[:-1]):
            continue
        made.append(path)
    return sorted(made)


def _collapse(paths: List[str], known_dirs: set) -> List[str]:
    """Group files under the shallowest directory that is not in known_dirs."""
    groups: "OrderedDict[str, int]" = OrderedDict()
    for path in sorted(paths):
        parts = path.split("/")
        label = path
        for depth in range(1, len(parts)):
            parent = "/".join(parts[:depth])
            if parent not in known_dirs:
                label = parent + "/"
                break
        groups[label] = groups.get(label, 0) + 1
    return [f"{label} ({count} files)" if label.endswith("/") else label for label, count in groups.items()]


def _dirs_of(snapshot: Snapshot) -> set:
    out = set()
    for path in snapshot:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            out.add("/".join(parts[:depth]))
    return out


def changes(key: Optional[str], root: Optional[str]) -> Optional[Tuple[List[str], List[str], List[str]]]:
    """(created, modified, deleted) since remember(key, root), or None without a start state."""
    start = _START.get(key) if key and root else None
    if not start:
        logger.info("[harness] footprint: no state kept from the start of this request")
        return None
    start_root, before = start
    if os.path.abspath(root) != start_root:
        logger.info("[harness] footprint: the folder is not the one the request started in")
        return None
    after = scan(root)
    if after is None:
        logger.info("[harness] footprint: the folder now holds more than %d files (%d at the start)",
                    MAX_FILES, len(before))
        return None
    created = [p for p in after if p not in before]
    deleted = [p for p in before if p not in after]
    modified = sorted(p for p in after if p in before and after[p] != before[p])
    return _collapse(created, _dirs_of(before)), modified, _collapse(deleted, _dirs_of(after))


def _listed(items: List[str]) -> str:
    if not items:
        return "nothing"
    shown = ", ".join(f"`{i}`" for i in items[:MAX_LISTED])
    return shown + (f" and {len(items) - MAX_LISTED} more" if len(items) > MAX_LISTED else "")


def audit_addendum(changed: Optional[Tuple[List[str], List[str], List[str]]], root: str) -> str:
    if not changed or not any(changed):
        return ""
    created, modified, deleted = changed
    return (
        f"\n- Changes observed under `{root}` since this request started (possibly by other writers). "
        f"Created: {_listed(created)}. Modified: {_listed(modified)}. Deleted: {_listed(deleted)}. "
        "Check scope and ownership before cleanup. Preserve unrelated work."
    )
