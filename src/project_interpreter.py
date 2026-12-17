"""Find an interpreter on this machine that already has a module.

Why it exists. Measured 17-12-2026 over one full pass: in 17 of 21 runs on
code projects, the first command that ran the project's code used the first
interpreter on the path and failed with a missing module. Most runs then
spent three to five rounds looking for the environment the project was set
up in; some never looked, compiled the file and delivered work whose
behaviour they had not run; one installed packages into the interpreter of
the agent service itself. A note asking the run to look was not enough.
Where a fact can be established by the harness, it is better established
than asked for: which interpreter on the machine can import the module is
such a fact.

Nothing is installed and nothing is changed: each candidate is asked, in a
subprocess with a short time limit, whether it can import the module. The
interpreter the service itself runs on is never offered, so the project's
work does not land in the service's environment.
"""
from __future__ import annotations

import glob
import os
import re
import subprocess
import sys
import time
from typing import Dict, Iterable, List, Optional, Tuple

MAX_CANDIDATES = 14
PER_CANDIDATE_S = 1.5
BUDGET_S = 3.0
_MODULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_CACHE: Dict[Tuple[str, str], Tuple[float, Optional[str]]] = {}
_CACHE_S = 600.0


def _names() -> Tuple[str, ...]:
    return ("python.exe",) if os.name == "nt" else ("python", "python3")


def _in_env(root: str) -> List[str]:
    sub = ("", "Scripts") if os.name == "nt" else ("bin",)
    return [os.path.join(root, s, n) if s else os.path.join(root, n) for s in sub for n in _names()]


def candidates(folders: Iterable[str] = ()) -> List[str]:
    """Interpreters worth asking, nearest to the project first: environments
    inside the given folders, then managed environments in the usual places,
    then whatever is on the path. The service's own interpreter is left out."""
    home = os.path.expanduser("~")
    found: List[str] = []
    for folder in folders:
        if folder and os.path.isdir(folder):
            for name in (".venv", "venv", "env", ".env"):
                found.extend(_in_env(os.path.join(folder, name)))
    roots = [os.environ.get("CONDA_PREFIX") or "", os.environ.get("VIRTUAL_ENV") or ""]
    for base in ("/opt", home, "/usr/local", os.environ.get("LOCALAPPDATA") or "", os.environ.get("ProgramData") or ""):
        if base:
            for name in ("conda", "miniconda3", "anaconda3", "miniforge3", "mambaforge", "micromamba"):
                roots.append(os.path.join(base, name))
    for root in [r for r in roots if r and os.path.isdir(r)]:
        for env in sorted(glob.glob(os.path.join(root, "envs", "*"))):
            found.extend(_in_env(env))
        found.extend(_in_env(root))
    for pattern in (os.path.join(home, ".virtualenvs", "*"), os.path.join(home, ".pyenv", "versions", "*")):
        for env in sorted(glob.glob(pattern)):
            found.extend(_in_env(env))
    for name in _names():
        for folder in (os.environ.get("PATH") or "").split(os.pathsep):
            if folder:
                found.append(os.path.join(folder, name))
    try:
        own = {os.path.realpath(sys.executable), os.path.realpath(getattr(sys, "_base_executable", "") or sys.executable)}
    except OSError:
        own = set()
    out: List[str] = []
    seen = set()
    for path in found:
        if not os.path.isfile(path):
            continue
        try:
            real = os.path.realpath(path)
        except OSError:
            continue
        if real in seen or real in own or os.path.dirname(path) == os.path.dirname(sys.executable):
            continue
        seen.add(real)
        out.append(path)
        if len(out) >= MAX_CANDIDATES:
            break
    return out


_SITE_DIRS = (("lib", "python3*", "site-packages"), ("lib", "python3*", "dist-packages"),
              ("lib", "python3", "dist-packages"), ("local", "lib", "python3*", "dist-packages"),
              ("Lib", "site-packages"))


def has_module_on_disk(python: str, module: str) -> bool:
    """Whether the environment this interpreter belongs to holds `module`,
    told from its files alone: nothing is run to find out."""
    top = str(module or "").split(".")[0]
    if not top or not _MODULE.match(top):
        return False
    here = os.path.dirname(python)
    for root in {here, os.path.dirname(here)}:
        for parts in _SITE_DIRS:
            for site in glob.glob(os.path.join(root, *parts)):
                if os.path.isfile(os.path.join(site, top, "__init__.py")) or os.path.isfile(os.path.join(site, top + ".py")):
                    return True
    return False


def on_disk(module: str, folders: Iterable[str] = ()) -> Optional[str]:
    """The nearest interpreter whose environment holds `module` by its files,
    or None. For callers that may not start a process to ask."""
    for path in candidates(folders):
        if has_module_on_disk(path, module):
            return path
    return None


def with_module(module: str, folders: Iterable[str] = (), budget: float = BUDGET_S) -> Optional[str]:
    """The path of an interpreter that can import `module`, or None when none
    was found within the time budget."""
    module = str(module or "").strip().strip("'\"")
    if not _MODULE.match(module):
        return None
    key = (module, "|".join(sorted(f for f in folders if f)))
    cached = _CACHE.get(key)
    now = time.monotonic()
    if cached and now - cached[0] < _CACHE_S:
        return cached[1]
    answer: Optional[str] = None
    deadline = now + budget
    for path in candidates(folders):
        left = deadline - time.monotonic()
        if left <= 0.1:
            break
        try:
            proc = subprocess.run([path, "-c", f"import {module}"], capture_output=True,
                                  timeout=min(PER_CANDIDATE_S, left))
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            answer = path
            break
    _CACHE[key] = (time.monotonic(), answer)
    return answer

