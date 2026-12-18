"""project_tests.py — run the project's own tests after an agent turn that changed files.

The reliability harness (src/agent_harness.py) proves that the model's *claims*
match what it did and that the changed files still parse. This module adds the
missing step: does the change *work*? It detects the project's test runner,
runs it bounded (timeout, output cap, no interactive input), and returns a
structured verdict the agent loop can act on (one fix round) and the UI can
show in the Verified card.

Detection (first match wins):
  1. an explicit command (project setting / global setting);
  2. pytest   — pytest.ini, pyproject [tool.pytest…], setup.cfg [tool:pytest],
                conftest.py or a tests/ folder with test files;
  3. npm test — package.json with a real "test" script;
  4. cargo test / go test ./... / make test.

Scope: with `scope="related"` (default) pytest only runs the test files that
name a changed module (`test_<stem>*.py`, `<stem>_test.py`, changed test files
themselves); node tests (`test_*.mjs` / `*.test.js`) for changed JS sources
run via `node --test` in the same turn. When nothing Python-related matches,
pytest does not fall back to the whole suite just because a node test exists.
Other runners always run their whole suite.

Stdlib only; never raises.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src import output_oracle
from src.native_env import native_host_environment
from src.process_hidden import run_hidden, popen_hidden

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 300
OUTPUT_CAP = 200_000
TAIL_CHARS = 3_000
_TEST_FILE_RE = re.compile(r"(?:^|/)(?:test_[^/]*\.py|[^/]*_test\.py|tests?\.py)$", re.I)
_JS_TEST_FILE_RE = re.compile(r"\.(?:test|spec)\.(?:[cm]?js|[jt]sx?)$", re.I)
# node --test convention (Silhouettes tests/editor/test_gestures.mjs), not Jest's *.test.js.
_NODE_TEST_FILE_RE = re.compile(r"(?:^|/)(?:test_[^/]*\.(?:mjs|cjs|js)|[^/]*_test\.(?:mjs|cjs|js))$", re.I)


def _is_node_test_file(path: str) -> bool:
    rel = (path or "").replace("\\", "/")
    return bool(_NODE_TEST_FILE_RE.search(rel) or _JS_TEST_FILE_RE.search(rel))


def _is_any_test_file(path: str) -> bool:
    rel = (path or "").replace("\\", "/")
    return bool(_TEST_FILE_RE.search(rel) or _is_node_test_file(rel))


def _setting(key: str, default: Any) -> Any:
    try:
        from src.settings import get_setting
        return get_setting(key, default)
    except Exception:
        return default


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def _python_for(workspace: str) -> Optional[str]:
    """The project's own interpreter when it has a venv (its deps live there);
    None when there is none (the caller decides whether to fall back)."""
    candidates = (
        (".venv", "Scripts", "python.exe"), ("venv", "Scripts", "python.exe"),
        (".venv", "bin", "python"), ("venv", "bin", "python"),
        ("env", "Scripts", "python.exe"), ("env", "bin", "python"),
    )
    for parts in candidates:
        p = os.path.join(workspace, *parts)
        if os.path.isfile(p):
            return p
    return None


def _fallback_python(workspace: str = "") -> Optional[str]:
    """The same interpreter the `python` tool would pick when there is no
    project venv: PATH after Faustus's own venv is scrubbed, never the frozen
    app.

    Preferring `sys.executable` first made pytest run under Faustus's
    site-packages. A workspace that had installed jsonschema into the host
    Python then failed collection, and the agent burned a fix round on a
    ModuleNotFoundError that was not its change. `project_python` is the
    single picker so the two paths cannot drift.

    Never the frozen executable: there it is the app's own Faustus.exe, which
    ignores `-m pytest` and boots a second copy of the application."""
    try:
        from src.agent_tools.subprocess_tools import project_python
        py = project_python(workspace or "", native_host_environment())
    except Exception:                                   # pragma: no cover
        py = None
    if not py:
        try:
            from src.agent_harness import host_python
            py = host_python()
        except Exception:                               # pragma: no cover
            py = None if getattr(sys, "frozen", False) else sys.executable
    if not py:
        return None
    if getattr(sys, "frozen", False):
        try:
            if os.path.realpath(py) == os.path.realpath(sys.executable):
                return None
        except (OSError, ValueError):                   # pragma: no cover
            return None
    return py


def _has_pytest_config(workspace: str) -> bool:
    if os.path.isfile(os.path.join(workspace, "pytest.ini")):
        return True
    if os.path.isfile(os.path.join(workspace, "conftest.py")):
        return True
    for name, marker in (("pyproject.toml", "[tool.pytest"), ("setup.cfg", "[tool:pytest]"), ("tox.ini", "[pytest]")):
        p = os.path.join(workspace, name)
        try:
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    if marker in f.read(200_000):
                        return True
        except OSError:
            continue
    return False


def _has_python_tests(workspace: str) -> bool:
    for d in ("tests", "test"):
        p = os.path.join(workspace, d)
        if not os.path.isdir(p):
            continue
        try:
            for dirpath, dirnames, filenames in os.walk(p):
                dirnames[:] = [x for x in dirnames if not x.startswith(".") and x != "__pycache__"]
                if any(_TEST_FILE_RE.search(fn) for fn in filenames):
                    return True
        except OSError:
            continue
    try:
        return any(_TEST_FILE_RE.search(fn) for fn in os.listdir(workspace) if fn.startswith("test_"))
    except OSError:
        return False


def _npm_test_script(workspace: str) -> Optional[str]:
    p = os.path.join(workspace, "package.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    script = (data.get("scripts") or {}).get("test") if isinstance(data, dict) else None
    if not isinstance(script, str) or not script.strip():
        return None
    if "no test specified" in script:
        return None
    return script.strip()


def _makefile_has_test(workspace: str) -> bool:
    for name in ("Makefile", "makefile", "GNUmakefile"):
        p = os.path.join(workspace, name)
        try:
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    if re.search(r"^test\s*:", f.read(200_000), re.M):
                        return True
        except OSError:
            continue
    return False


def _npm_script_named(workspace: str, name: str) -> Optional[str]:
    """Like `_npm_test_script` but for an arbitrary package.json script name.
    Kept as a separate function (not a shared helper the two funnel through)
    so `_npm_test_script`/`detect_test_command` stay byte-for-byte what they
    were — VER-02 (`detect_command` below) is additive, not a refactor of the
    "tests" path every existing caller already depends on."""
    p = os.path.join(workspace, "package.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    script = (data.get("scripts") or {}).get(name) if isinstance(data, dict) else None
    if not isinstance(script, str) or not script.strip():
        return None
    return script.strip()


def _makefile_target(workspace: str, name: str) -> bool:
    """Like `_makefile_has_test` but for an arbitrary target name."""
    pattern = re.compile(r"^" + re.escape(name) + r"\s*:", re.M)
    for fname in ("Makefile", "makefile", "GNUmakefile"):
        p = os.path.join(workspace, fname)
        try:
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    if pattern.search(f.read(200_000)):
                        return True
        except OSError:
            continue
    return False


#: The four kinds VER-02 asks `run_verifier` (src/verification.py) to cover.
VERIFIER_KINDS = ("tests", "lint", "build", "typecheck")


def detect_command(kind: str, workspace: str, override: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """VER-02's single "what command proves `kind`" front door.

    "tests" is exactly `detect_test_command` (unchanged — every existing
    caller of that function is untouched by this one). For "lint"/"build"/
    "typecheck" there is no equivalent of pytest's config-file sniffing to
    fall back on, so detection stays deliberately narrow: an explicit
    `override`, or an npm script / Makefile target NAMED after the kind. No
    heuristic guesses a project's lint command from file extensions or
    installed linters — a wrong guess here would silently "verify" nothing.
    """
    if kind not in VERIFIER_KINDS:
        raise ValueError(f"unknown verifier kind {kind!r}; expected one of {VERIFIER_KINDS}")
    if kind == "tests":
        return detect_test_command(workspace, override)
    if not workspace or not os.path.isdir(workspace):
        return None
    override = (override or "").strip()
    if override:
        return {"kind": "custom", "shell": override, "label": f"{kind}: {override}"}
    script = _npm_script_named(workspace, kind)
    if script:
        npm = shutil.which("npm.cmd") if os.name == "nt" else shutil.which("npm")
        npm = npm or ("npm.cmd" if os.name == "nt" else "npm")
        return {"kind": "npm", "argv": [npm, "run", kind, "--silent"], "label": f"npm run {kind} ({script[:60]})"}
    if _makefile_target(workspace, kind) and shutil.which("make"):
        return {"kind": "make", "argv": ["make", kind], "label": f"make {kind}"}
    return None


_TEST_LAUNCH_RE = re.compile(
    r"(?:^|[\s;&|(])((?:/|[A-Za-z]:[\\/])[^\s;&|\"'()]*?python[\d.]*(?:\.exe)?)\s+(?:-[A-Za-z]+\s+)*-m\s+(?:pytest|unittest)\b"
    r"|(?:^|[\s;&|(])((?:/|[A-Za-z]:[\\/])[^\s;&|\"'()]*?[\\/])(?:pytest|py\.test)(?:\.exe)?(?=\s|$)")


def interpreter_in(command: str) -> Optional[str]:
    """The interpreter a command names, by its full path, to run a test
    runner (`<python> -m pytest`, or the `pytest` next to it); None otherwise.
    What a request ran its own tests with is the interpreter its project's
    tests are known to start under."""
    found = None
    for match in _TEST_LAUNCH_RE.finditer(str(command or "")):
        if match.group(1):
            path = match.group(1)
        else:
            path = next((p for p in (os.path.join(match.group(2), n) for n in ("python", "python3", "python.exe"))
                         if os.path.isfile(p)), "")
        if path and os.path.isfile(path):
            found = path
    return found


def detect_test_command(workspace: str, override: Optional[str] = None,
                        preferred_python: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Return {"kind", "argv"|"shell", "label", "python"} or None when no runner
    is recognised. `override` is a user-provided shell command (project or
    global setting) and always wins. `preferred_python` is an interpreter
    already seen to start this project's tests (the request ran them with
    it): without an environment inside the project, it is the one to use."""
    if not workspace or not os.path.isdir(workspace):
        return None
    override = (override or "").strip()
    if override:
        return {"kind": "custom", "shell": override, "label": override}
    if _has_pytest_config(workspace) or _has_python_tests(workspace):
        py = _python_for(workspace)
        if py is None and preferred_python and os.path.isfile(preferred_python):
            py = preferred_python
            kind_note = "interpreter the request ran its tests with"
        elif py is None:
            py = _fallback_python(workspace)
            kind_note = "host python"
        else:
            kind_note = "project venv"
        if py is None:
            # Frozen build with no real interpreter anywhere: "could not run"
            # (inconclusive in run_tests), never "your change broke the tests".
            return {
                "kind": "pytest", "python": None, "note": "no interpreter", "argv": [],
                "label": "pytest -x -q",
                "unavailable": "no Python interpreter available to run pytest",
            }
        return {
            "kind": "pytest", "python": py, "note": kind_note,
            # -rfEp: failures and errors as always, plus each test that passed, so that "it passed" is something seen
            "argv": [py, "-m", "pytest", "-x", "-q", "-rfEp", "--no-header", "-p", "no:cacheprovider", "--color=no"],
            "label": "pytest -x -q",
        }
    npm_script = _npm_test_script(workspace)
    if npm_script:
        npm = shutil.which("npm.cmd") if os.name == "nt" else shutil.which("npm")
        npm = npm or ("npm.cmd" if os.name == "nt" else "npm")
        return {"kind": "npm", "argv": [npm, "test", "--silent"], "label": f"npm test ({npm_script[:60]})"}
    if os.path.isfile(os.path.join(workspace, "Cargo.toml")) and shutil.which("cargo"):
        return {"kind": "cargo", "argv": ["cargo", "test", "-q"], "label": "cargo test"}
    if os.path.isfile(os.path.join(workspace, "go.mod")) and shutil.which("go"):
        return {"kind": "go", "argv": ["go", "test", "./..."], "label": "go test ./..."}
    if _makefile_has_test(workspace) and shutil.which("make"):
        return {"kind": "make", "argv": ["make", "test"], "label": "make test"}
    return None


# ---------------------------------------------------------------------------
# Scoping: which tests relate to the changed files
# ---------------------------------------------------------------------------

_IMPORT_SCAN_MAX_FILES = 400
_IMPORT_SCAN_MAX_BYTES = 96_000


def _imports_any(path: str, stems: List[str]) -> bool:
    """True when the test file imports / names one of the changed modules
    (`import server`, `from src.calc import add`, `importlib.import_module("server")`,
    `server.app`)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(_IMPORT_SCAN_MAX_BYTES)
    except OSError:
        return False
    low = text.lower()
    for s in stems:
        if s not in low:
            continue
        if re.search(r"(?:^|\n)\s*(?:from\s+[\w.]*\b" + re.escape(s) + r"\b[\w.]*\s+import|import\s+[\w.]*\b" + re.escape(s) + r"\b)", low):
            return True
        if re.search(r"import_module\(\s*['\"][\w.]*\b" + re.escape(s) + r"\b", low):
            return True
        if re.search(r"\b" + re.escape(s) + r"\.[a-z_]", low):
            return True
    return False


def _observed_test_files(workspace: str, observed: Optional[Iterable[str]]) -> List[str]:
    """Of the targets this request's own test commands named, the ones that
    are test files inside the project: checked against the tree, not taken
    from the text. Anything outside the project, missing, not a test file,
    or run only in part (`file::case`: a run of some cases is evidence about
    those cases, not a reason to run the whole file) is left out."""
    root = os.path.realpath(workspace)
    found: List[str] = []
    for raw in observed or ():
        target = str(raw or "").strip().strip("\"'").replace("\\", "/")
        if not target or target.startswith("-") or "::" in target:
            continue
        full = os.path.realpath(target if os.path.isabs(target) else os.path.join(workspace, target))
        try:
            inside = os.path.commonpath([root, full]) == root
        except ValueError:
            inside = False
        if not inside or not os.path.isfile(full):
            continue
        rel = os.path.relpath(full, root).replace(os.sep, "/")
        if _is_any_test_file(rel) and rel not in found:
            found.append(rel)
    return found


def related_test_files(workspace: str, changed: Iterable[str], limit: int = 12,
                       observed: Optional[Iterable[str]] = None) -> List[str]:
    """Test files (relative, forward slashes) that relate to the changed paths:
    the changed test files themselves + `test_<stem>*.py` / `<stem>_test.py`
    for every changed source module + test files that import / name the
    changed module (a `tests/test_api.py` exercising `server.py` — seen on the
    bench: the name-only match ran test_server.py and missed the failing
    test_api.py).

    Tests are looked for under the project's `tests`/`test` folder and also
    under one beside the changed file or above it (a package that keeps its
    tests inside itself). `observed`: targets the request's own test commands
    ran whole; those that are test files inside the project are candidates.

    Order, which matters when the list is cut to `limit`: test files the
    request edited; then the ones its own commands ran whole; then files
    that share the changed module's name, the nearer to it in the tree the
    earlier; then files that only import or mention it."""
    if not workspace:
        return []
    stems: List[str] = []
    out: List[str] = []
    beside: List[str] = []
    source_dirs: List[str] = []
    for raw in changed:
        if not raw:
            continue
        rel = raw.replace("\\", "/")
        if os.path.isabs(raw):
            try:
                rel = os.path.relpath(raw, workspace).replace(os.sep, "/")
            except ValueError:
                continue
        if rel.startswith("../"):
            continue
        base = rel.rsplit("/", 1)[-1]
        if _is_any_test_file(rel):
            if os.path.isfile(os.path.join(workspace, rel)) and rel not in out:
                out.append(rel)
            continue
        stem = base.rsplit(".", 1)[0] if "." in base else base
        if stem and stem not in ("__init__", "index", "main", "app") and len(stem) >= 3:
            stems.append(stem.lower())
            folder = rel.rsplit("/", 1)[0] if "/" in rel else ""
            if folder not in source_dirs:
                source_dirs.append(folder)
            while folder:               # a tests folder beside the changed file, or above it
                for name in ("tests", "test"):
                    nested = f"{folder}/{name}"
                    if nested not in beside and os.path.isdir(os.path.join(workspace, nested)):
                        beside.append(nested)
                folder = folder.rsplit("/", 1)[0] if "/" in folder else ""
    seen_by_request = _observed_test_files(workspace, observed)
    if not stems:
        return (out + [f for f in seen_by_request if f not in out])[:limit]
    roots = [d for d in ("tests", "test") if os.path.isdir(os.path.join(workspace, d))]
    roots += [d for d in beside if d not in roots]
    if not roots:
        roots = ["."]
    by_content: List[str] = []
    by_name: List[str] = []
    scanned = 0
    for d in roots:
        try:
            for dirpath, dirnames, filenames in os.walk(os.path.join(workspace, d)):
                dirnames[:] = [x for x in dirnames if not x.startswith(".") and x not in ("__pycache__", "node_modules", "venv", ".venv")]
                for fn in filenames:
                    if not _is_any_test_file(fn):
                        continue
                    low = fn.lower()
                    rel = os.path.relpath(os.path.join(dirpath, fn), workspace).replace(os.sep, "/")
                    if any(
                        low in (f"test_{s}.py", f"{s}_test.py", f"test_{s}.mjs", f"test_{s}.js",
                                f"{s}_test.mjs", f"{s}.test.js", f"{s}.spec.js")
                        or low.startswith(f"test_{s}_")
                        or low.startswith(f"test_{s}.")
                        for s in stems
                    ):
                        if rel not in out and rel not in by_name:
                            by_name.append(rel)
                    elif scanned < _IMPORT_SCAN_MAX_FILES:
                        scanned += 1
                        if _imports_any(os.path.join(dirpath, fn), stems) and rel not in by_content:
                            by_content.append(rel)
                if d == ".":
                    break  # top-level only when there is no tests dir
        except OSError:
            continue
    # When the list has to be cut, what is tied to the request goes first:
    # the test files it edited, then the ones its own commands ran whole.
    # A file that only shares a name with the changed module comes after,
    # the nearer to that module in the tree the earlier; one that only
    # mentions it comes last.
    def _nearness(rel: str) -> int:
        parts = rel.split("/")[:-1]
        best = 0
        for folder in source_dirs:
            shared = 0
            for mine, theirs in zip(parts, folder.split("/") if folder else []):
                if mine != theirs:
                    break
                shared += 1
            best = max(best, shared)
        return best
    by_name.sort(key=lambda rel: -_nearness(rel))       # stable: equals keep the order they were found in
    for rel in seen_by_request + by_name + by_content:
        if rel not in out:
            out.append(rel)
    return out[:limit]


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

def _clean_env() -> Dict[str, str]:
    # The project's tests must run against the PROJECT's interpreter. Faustus
    # lives in a virtualenv, so its own environment names that venv in
    # VIRTUAL_ENV, leads PATH with our bin/, and may carry a PYTHONPATH:
    # inherited, all three make the suite's `python`, `pip` and imports resolve
    # to OUR site-packages, and the failure is silent — green here, ImportError
    # on the user's machine. Nothing here depends on that inheritance: the
    # runner is always an absolute path (`_python_for` / `_fallback_python`),
    # and static_checks resolves its tools with `shutil.which` in THIS process
    # before the child environment is built, so neither can become unfindable.
    env = native_host_environment()
    env.setdefault("CI", "1")                   # jest/vitest: no watch mode
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("NO_COLOR", "1")
    env.setdefault("FORCE_COLOR", "0")
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env.pop("PYTEST_CURRENT_TEST", None)
    env.pop("PYTEST_ADDOPTS", None)
    return env


_NO_RUNNER = "pytest is not installed in the project's interpreter"


def run_tests(
    workspace: str,
    spec: Dict[str, Any],
    *,
    changed: Optional[Iterable[str]] = None,
    scope: str = "related",
    timeout_s: Optional[float] = None,
    test_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Run the detected command; when the interpreter picked for it turns out
    not to have the test runner, look once for one on this machine that does
    and run there. A verdict that says "could not verify" because of which
    executable was tried first says nothing about the project, and when no
    interpreter has the runner the verdict names the one that was tried."""
    result = _run_tests_once(workspace, spec, changed=changed, scope=scope,
                             timeout_s=timeout_s, test_files=test_files)
    tried = str(spec.get("python") or "")
    if spec.get("kind") != "pytest" or not tried or not result.get("runner_missing"):
        return result
    # The runner never started there, so nothing was run and nothing is
    # replaced. The other interpreter is found from files: no candidate is
    # launched to ask.
    other = None
    try:
        from src import project_interpreter
        other = project_interpreter.on_disk("pytest", [workspace])
    except Exception:  # noqa: BLE001 - the first verdict stands
        other = None
    same = False
    if other:
        try:
            same = os.path.normcase(os.path.realpath(other)) == os.path.normcase(os.path.realpath(tried))
        except (OSError, ValueError):
            same = True
    if not other or same:
        result["summary"] = f"pytest is not installed in {tried}, the interpreter tried for this project's tests"
        result["interpreter"] = tried
        return result
    argv = list(spec.get("argv") or [])
    again = dict(spec, python=other, note="interpreter with the test runner",
                 argv=[other] + argv[1:])
    second = _run_tests_once(workspace, again, changed=changed, scope=scope,
                             timeout_s=timeout_s, test_files=test_files)
    second["interpreter"] = other
    second["duration_s"] = round(float(second.get("duration_s") or 0) + float(result.get("duration_s") or 0), 1)
    if second.get("runner_missing"):
        second["summary"] = f"pytest is not installed in {tried} nor in {other}"
    return second


def _run_tests_once(
    workspace: str,
    spec: Dict[str, Any],
    *,
    changed: Optional[Iterable[str]] = None,
    scope: str = "related",
    timeout_s: Optional[float] = None,
    test_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Run the detected command. Returns a verdict dict (see module docstring).
    `test_files` forces the exact pytest files to run (relative to `workspace`;
    missing ones are dropped) — used for the baseline run at the checkpoint."""
    t0 = time.time()
    try:
        timeout = float(timeout_s if timeout_s is not None else _setting("agent_project_tests_timeout_seconds", DEFAULT_TIMEOUT_S) or DEFAULT_TIMEOUT_S)
    except (TypeError, ValueError):
        timeout = float(DEFAULT_TIMEOUT_S)
    timeout = max(10.0, min(timeout, 3600.0))
    result: Dict[str, Any] = {
        "ran": False, "kind": spec.get("kind"), "label": spec.get("label"), "scope": "all",
        "ok": None, "exit_code": None, "timed_out": False, "duration_s": 0.0,
        # None = nothing was declared for this run, so nothing was checked.
        # Never collapse it to True: that reads "we never looked" as "it passed".
        "output_matched": None,
        "summary": "", "failures": [], "output_tail": "", "inconclusive": False,
        "command": "", "cwd": workspace,
    }
    argv: Optional[List[str]] = None
    shell_cmd: Optional[str] = None
    if spec.get("shell"):
        shell_cmd = str(spec["shell"])
        result["command"] = shell_cmd
    else:
        argv = list(spec.get("argv") or [])
        if argv and spec.get("kind") == "pytest" and not any(_REPORTS_PASSES_RE.match(str(a)) for a in argv):
            # A spec made elsewhere (or before the runner was asked for it): a
            # later comparison needs the passes named, not deduced.
            cut = argv.index("--") if "--" in argv else len(argv)
            argv = argv[:cut] + ["-rfEp"] + argv[cut:]
        if not argv:
            # Nothing runnable (e.g. no interpreter for pytest): that is
            # "could not verify", not a failing suite.
            result["summary"] = str(spec.get("unavailable") or "no command")
            result["inconclusive"] = True
            return result
        if spec.get("kind") == "pytest" and test_files is not None:
            rel = [f for f in test_files if os.path.isfile(os.path.join(workspace, *f.split("/")))]
            if not rel:
                result["summary"] = "none of the test files exist at this state"
                result["inconclusive"] = True
                return result
            # The baseline must see EVERY failure of these files, not stop at
            # the first one (-x) like the post-turn run does.
            argv = [a for a in argv if a != "-x"] + ["--"] + rel
            result["scope"] = "related"
            result["related_files"] = rel
        elif spec.get("kind") == "pytest" and scope == "related" and changed is not None:
            rel = related_test_files(workspace, changed, observed=spec.get("observed_targets"))
            py_rel = [f for f in rel if f.endswith(".py")]
            if py_rel:
                argv = argv + ["--"] + py_rel
                result["scope"] = "related"
                result["related_files"] = rel
            elif rel or list(changed):
                # JS/node tests only: do not fall back to the whole pytest
                # suite (Silhouettes d20e933f verified 82 unrelated python
                # tests and never ran test_gestures.mjs).
                #
                # 20-09-2026 — same rule when NOTHING maps: a turn that wrote
                # data files in a folder that merely happens to contain a
                # `tests/` directory (a Blender add-on's, in the case that
                # found this) ran that whole stranger suite, for minutes,
                # having changed nothing it covers. "Related" has to mean
                # related: with changes but no related test, there is
                # nothing to verify here. `scope="all"` still runs
                # everything, and a turn with no changed files at all is
                # unaffected.
                result["scope"] = "related"
                result["related_files"] = rel
                result["ran"] = False
                result["ok"] = True
                result["summary"] = (
                    "no related python tests" if rel else "no related tests were found for the files this turn changed"
                )
                result["duration_s"] = round(time.time() - t0, 1)
                return result
        result["command"] = " ".join(shlex.quote(a) if " " in a else a for a in argv)
    kwargs: Dict[str, Any] = dict(
        cwd=workspace, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", env=_clean_env(), stdin=subprocess.DEVNULL,
    )
    if os.name != "nt":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    # EXEC-04: consult the shared `cpu_heavy` budget (src/bg_jobs.py) before
    # spawning — the same pool a `#!bg` build or a local research run draws
    # from, so a test suite does not start alongside several others and a
    # model generation all fighting for the same cores. Best-effort: bg_jobs
    # being unimportable, or the admission wait itself timing out, must never
    # be why a test run silently never happens (this module "never raises"),
    # so a wait that times out is reported as inconclusive rather than as a
    # failing suite, and an unavailable admission module just runs the tests
    # unthrottled, exactly as before EXEC-04 existed.
    _release_cpu_heavy = lambda _ticket: None  # noqa: E731 - overwritten below on success
    cpu_heavy_ticket = None
    try:
        from src.bg_jobs import acquire_cpu_heavy_sync, release_cpu_heavy as _release_cpu_heavy
        wait_budget = max(60.0, min(timeout, 1800.0))
        cpu_heavy_ticket = acquire_cpu_heavy_sync("test_suite", owner=workspace, timeout=wait_budget)
    except TimeoutError as e:
        result.update(ran=False, summary=str(e)[:300], inconclusive=True)
        result["duration_s"] = round(time.time() - t0, 1)
        return result
    except Exception as e:  # noqa: BLE001 - admission is best-effort, never blocking
        logger.debug("project_tests: cpu_heavy admission unavailable, running unthrottled: %s", e)

    try:
        try:
            if shell_cmd is not None:
                proc = popen_hidden(shell_cmd, shell=True, **kwargs)
            else:
                proc = popen_hidden(argv, **kwargs)
        except (OSError, subprocess.SubprocessError) as e:
            result.update(ran=False, summary=f"could not run: {e}"[:300], inconclusive=True)
            result["duration_s"] = round(time.time() - t0, 1)
            return result
        exit_code: Optional[int] = None
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
            exit_code = proc.returncode
            result.update(ran=True, exit_code=exit_code)
        except subprocess.TimeoutExpired:
            # Kill the whole tree: with shell=True (custom commands) the direct
            # child is a shell, and on Windows killing it leaves the real test
            # process running — and holding the pipes — until it finishes on its own.
            _kill_tree(proc)
            try:
                stdout, stderr = proc.communicate(timeout=15)
            except (subprocess.TimeoutExpired, OSError, ValueError):
                stdout, stderr = "", ""
            result.update(ran=True, timed_out=True, exit_code=None, ok=False, inconclusive=True,
                          summary=f"timed out after {int(timeout)} s")
    finally:
        _release_cpu_heavy(cpu_heavy_ticket)
    result["duration_s"] = round(time.time() - t0, 1)
    if spec.get("kind") == "pytest":
        # The tests the runner itself says passed, read before anything is
        # cut. Their lines are then left out so that the tail still shows the
        # failures.
        seen, stdout = _passes_the_runner_named(stdout or "")
        if seen:
            result["passed_ids"] = seen[:PASSED_IDS_MAX]
            result["passed_ids_complete"] = len(seen) <= PASSED_IDS_MAX
    out = (stdout or "") + (("\n" + stderr) if stderr else "")
    out = out[-OUTPUT_CAP:]
    # The excerpt is shown and kept: values go out of the names in it before it
    # is cut, while a name can still be recognised whole. The verdict below is
    # read from the output as it came.
    result["output_tail"] = _tail_of(_hide_values(out))
    if not result["timed_out"]:
        parsed = parse_output(spec.get("kind") or "", exit_code, out)
        result.update(parsed)
        # Exit 0 is not evidence the suite ran: a collection that found nothing
        # and a custom command that succeeded at doing nothing both report it.
        # `expected_output_contains` was declared with the plan, before this
        # run, so its absence is evidence and forces exit 65.
        result["exit_code"], result["output_matched"] = output_oracle.apply(
            result.get("exit_code") or 0, out, spec.get("expected_output_contains"))
        if result["output_matched"] is False:
            # `ok` came from parse_output, which only saw the runner's own
            # exit 0. Left alone it would contradict the code just forced, and
            # a verification layer the verdict disagrees with is worthless.
            result["ok"] = False
    return result


def _kill_tree(proc: "subprocess.Popen") -> None:
    """Best-effort kill of `proc` and everything it spawned."""
    try:
        if os.name == "nt":
            run_hidden(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            import signal
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        logger.debug("[project-tests] kill tree failed: %s", e)
    try:
        proc.kill()
    except (OSError, ProcessLookupError):
        pass


# ---------------------------------------------------------------------------
# Output parsing
# ---------------------------------------------------------------------------

_PYTEST_SUMMARY_RE = re.compile(r"^=*\s*((?:\d+ \w+(?:, )?)+) in [\d.]+s\s*(?:\(.*\))?\s*=*\s*$", re.M)
_PYTEST_FAILED_RE = re.compile(r"^(?:FAILED|ERROR) (\S.*)$", re.M)
_PYTEST_PASSED_RE = re.compile(r"^PASSED (\S+)[^\n]*\n?", re.M)


def _node_and_message(text: str):
    """`(name, message, whole)` from what follows the status word on a line
    of the runner's summary (`name - message`), or None when the line is not
    one. A test's name may carry the values it was run with between
    brackets, and those may hold spaces, dashes and brackets of their own:
    the name ends at the bracket that closes the first one opened, and only
    when the line ends there or goes on with ` - `. When that close cannot
    be found (the line was cut, or the values do not pair their brackets),
    or what follows it holds a closing bracket of its own that nothing
    opened (the values may run on to there), the name is not known whole:
    the whole text is given back as the name, so that two such lines are
    never taken for the same test, with `whole` False."""
    text = (text or "").rstrip()
    first = re.match(r"\S+", text)
    if not first:
        return None
    case = text.find("::")
    opened = text.find("[", case) if case != -1 else -1
    if opened == -1 or opened > first.end():
        # no values in the name: it is the first word, alone or followed by its message
        rest = text[first.end():]
        if rest and not rest.startswith(" - "):
            return None
        return first.group(0), rest[3:].strip(), True
    depth = 0
    for at in range(opened, len(text)):
        if text[at] == "[":
            depth += 1
        elif text[at] == "]":
            depth -= 1
            if depth == 0:
                rest = text[at + 1:]
                if (not rest or rest.startswith(" - ")) and not _closes_unopened(rest):
                    return text[:at + 1], rest[3:].strip(), True
                break
    return text, "", False


def _closes_unopened(text: str) -> bool:
    """The text holds a closing bracket that nothing in it opened."""
    depth = 0
    for char in text:
        if char == "[":
            depth += 1
        elif char == "]":
            if depth == 0:
                return True
            depth -= 1
    return False
_REPORTS_PASSES_RE = re.compile(r"^-r[A-Za-z]*[pA][A-Za-z]*$")
_PYTEST_SUMMARY_BLOCK_RE = re.compile(r"^=+ short test summary info =+[ \t]*\n", re.M)
_PYTEST_PASSED_COUNT_RE = re.compile(r"\b(\d+) passed\b")
PASSED_IDS_MAX = 5000
_PYTEST_IMPORT_RE = re.compile(r"(ModuleNotFoundError|ImportError|No module named)", re.M)
# `python -m pytest` without pytest exits 1 with a message that never contains
# the word "error" — it used to be scored as "your changes broke the tests".
#: The two things an interpreter prints when it cannot start the runner: its
#: own one-line message ("<path to python>: No module named pytest"), and the
#: last line of the traceback of `-m` failing to import it.
_PYTHON_SAYS_RE = re.compile(r"^(?:.*[\\/])?python[\w.\-]*(?:\.exe)?: No module named ['\"]?pytest['\"]?\.?[ \t]*$", re.I)
_IMPORT_FAILED_RE = re.compile(r"^ModuleNotFoundError: No module named ['\"]?pytest['\"]?\.?[ \t]*$")
_STARTUP_FRAME_RE = re.compile(r"<frozen runpy>|[\\/]runpy\.py\b")
_RUNNER_SPOKE_RE = re.compile(r"test session starts|^collected \d+ items?|^(?:FAILED|ERROR|PASSED) \S|^=+ .* =+$", re.M)


def _tail_of(out: str, chars: int = TAIL_CHARS) -> str:
    """The end of a run's output, from the start of a line: a cut in the
    middle of one would leave a piece of whatever it named."""
    tail = out[-chars:]
    if len(out) > chars and "\n" in tail:
        tail = tail.split("\n", 1)[1]
    return tail.strip()


def _passes_the_runner_named(stdout: str):
    """`(ids, stdout without their lines)`: the tests pytest's own closing
    summary names as passed. Only the runner's standard output is read, only
    the last summary block in it, and only when the line that closes the run
    counts exactly as many passes as the block names. The same words anywhere
    else - printed by a test, by a run inside a test, on the error stream -
    are somebody's output, not the runner's verdict; when the block cannot be
    told apart, nothing is read. A reported failure may run over several
    lines, so the block is not required to be status lines only."""
    block = None
    for block in _PYTEST_SUMMARY_BLOCK_RE.finditer(stdout):
        pass
    if block is None:
        return [], stdout
    lines = stdout[block.end():].split("\n")
    last = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].strip()), None)
    if last is None or not re.search(r"\bin [\d.]+ ?s\b", lines[last]):
        return [], stdout
    counted = _PYTEST_PASSED_COUNT_RE.search(lines[last])
    ids: List[str] = []
    named = 0       # lines that name a pass, to check against the closing count
    keep: List[str] = []
    for line in lines[:last]:
        found = _PYTEST_PASSED_RE.match(line + "\n") if line.startswith("PASSED ") else None
        if found:
            named += 1
            # The name whole, values included: two cases of one test are two names.
            # A name that cannot be read whole is counted and proves nothing: it is
            # not evidence that any particular test passed.
            read = _node_and_message(line[len("PASSED "):])
            if read and read[2]:
                ids.append(read[0])
        else:
            keep.append(line)
    if not named or counted is None or int(counted.group(1)) != named:
        return [], stdout
    return ids, stdout[:block.end()] + "\n".join(keep + lines[last:])


def runner_absent(out: str) -> bool:
    """Whether this output is an interpreter failing to start the test
    runner. It takes evidence of that, not the words alone: the last line is
    the interpreter's own message, or it ends the traceback of the module
    launcher failing to import the runner, and nothing a runner prints is
    there. The same words in a warning, in another exception's message or
    inside the output of a run that did start are part of that output."""
    lines = [line.strip() for line in str(out or "").splitlines() if line.strip()]
    if not lines:
        return False
    said = bool(_PYTHON_SAYS_RE.match(lines[-1]))
    failed_to_start = bool(_IMPORT_FAILED_RE.match(lines[-1])) and any(_STARTUP_FRAME_RE.search(l) for l in lines[:-1])
    if not (said or failed_to_start):
        return False
    return not _RUNNER_SPOKE_RE.search(out) and not _PYTEST_SUMMARY_RE.search(out)
_JEST_RE = re.compile(r"^Tests:\s+(.*)$", re.M)
_MOCHA_RE = re.compile(r"^\s*(\d+) (passing|failing|pending)\b", re.M)
_VITEST_RE = re.compile(r"^\s*Tests\s+(.*)$", re.M)
_CARGO_RE = re.compile(r"^test result: (\w+)\. (\d+) passed; (\d+) failed", re.M)
_GO_FAIL_RE = re.compile(r"^(?:--- FAIL: (\S+)|FAIL\s+(\S+))", re.M)


def parse_output(kind: str, exit_code: Optional[int], out: str) -> Dict[str, Any]:
    ok = exit_code == 0
    summary = ""
    failures: List[str] = []
    unclear: List[str] = []     # failures whose name could not be read whole
    inconclusive = False
    if kind == "pytest":
        m = None
        for m in _PYTEST_SUMMARY_RE.finditer(out):
            pass
        if m:
            summary = m.group(1).strip()
        for fm in _PYTEST_FAILED_RE.finditer(out):
            read = _node_and_message(fm.group(1))
            if read is None:
                continue
            node, message, whole = read
            item = node + (f" — {message}" if message else "")
            if item not in failures:
                failures.append(item)
                if not whole:
                    unclear.append(_failure_id(item))
        if exit_code == 5:                     # no tests collected
            ok, inconclusive, summary = True, True, summary or "no tests collected"
        elif exit_code not in (0, 1) and exit_code is not None:
            # 2 = interrupted/usage, 3 = internal error, 4 = usage error
            inconclusive = True
            summary = summary or f"pytest exited with {exit_code}"
        # Collection-time missing modules (jsonschema, a pytest plugin, …)
        # are the runner's environment, not the change. pytest reports them
        # as `ERROR tests/foo.py` and often exits 1 — the same code as a
        # real assertion failure — so the node kind has to be read from the
        # output, not from the exit status. A `FAILED` test that happens to
        # mention ModuleNotFoundError in a traceback is still a real fail.
        has_error_node = bool(re.search(r"^ERROR \S+", out, re.M))
        has_failed_node = bool(re.search(r"^FAILED \S+", out, re.M))
        if not ok and _PYTEST_IMPORT_RE.search(out) and has_error_node and not has_failed_node:
            inconclusive = True
            summary = (summary + " — " if summary else "") + "collection errors (missing modules): environment, not the change"
        elif not ok and not failures and _PYTEST_IMPORT_RE.search(out) and "error" in out.lower():
            inconclusive = True
            summary = summary or "import error during collection (environment?)"
        if exit_code not in (0, None) and m is None and not failures and runner_absent(out):
            # The runner never started, so nothing was verified — never
            # charge the agent a fix round for it. A run that collected or
            # reported anything is judged by what it reported, whatever words
            # its output holds.
            return {"ok": False, "summary": _NO_RUNNER, "failures": [], "inconclusive": True, "runner_missing": True}
    elif kind == "node":
        m = re.search(
            r"# tests\s+(\d+).*?# pass\s+(\d+).*?# fail\s+(\d+)",
            out, re.S,
        )
        if m:
            n_tests, n_pass, n_fail = m.group(1), m.group(2), m.group(3)
            summary = f"{n_pass} passed"
            if n_fail != "0":
                summary += f", {n_fail} failed"
            elif n_tests != n_pass:
                summary += f" of {n_tests}"
        else:
            summary = "passed" if ok else "failed"
        for line in out.splitlines():
            s = line.strip()
            if s.startswith("not ok ") or "AssertionError" in s:
                if s not in failures:
                    failures.append(s[:200])
            if len(failures) >= 20:
                break
    elif kind == "npm":
        m = _JEST_RE.search(out) or _VITEST_RE.search(out)
        if m:
            summary = m.group(1).strip()
        else:
            counts = {k: int(n) for n, k in _MOCHA_RE.findall(out)}
            if counts:
                summary = ", ".join(f"{v} {k}" for k, v in counts.items())
        for line in out.splitlines():
            s = line.strip()
            if s.startswith(("✕", "×", "✗", "FAIL ")) or re.match(r"^\d+\) ", s):
                if s not in failures:
                    failures.append(s[:200])
            if len(failures) >= 20:
                break
    elif kind == "cargo":
        m = None
        for m in _CARGO_RE.finditer(out):
            pass
        if m:
            summary = f"{m.group(2)} passed, {m.group(3)} failed"
        for line in out.splitlines():
            if line.startswith("test ") and line.rstrip().endswith("FAILED"):
                failures.append(line.strip()[:200])
    elif kind == "go":
        for gm in _GO_FAIL_RE.finditer(out):
            failures.append((gm.group(1) or gm.group(2) or "").strip()[:200])
        summary = "ok" if ok else f"{len(failures)} failing" if failures else "FAIL"
    if not summary:
        summary = "passed" if ok else f"exit code {exit_code}"
    parsed = {"ok": ok, "summary": summary[:300], "failures": failures[:20], "inconclusive": inconclusive}
    kept = {_failure_id(f) for f in parsed["failures"]}
    if any(u in kept for u in unclear):
        parsed["unclear_ids"] = [u for u in unclear if u in kept]
    return parsed


# ---------------------------------------------------------------------------
# Glue for the agent loop
# ---------------------------------------------------------------------------

def _split_failure(item: str) -> Tuple[str, str]:
    """`(name, message)` of a failure as it is kept (`name — message`). The
    values in a name may hold that separator too, so a name with values
    ends where its first bracket is closed, not at the first separator; a
    name kept unread-whole (see `_node_and_message`) is the whole item."""
    item = item or ""
    case = item.find("::")
    opened = item.find("[", case) if case != -1 else -1
    if opened != -1 and not re.search(r"\s", item[:opened]):
        depth = 0
        for at in range(opened, len(item)):
            if item[at] == "[":
                depth += 1
            elif item[at] == "]":
                depth -= 1
                if depth == 0:
                    rest = item[at + 1:]
                    if not rest:
                        return item, ""
                    if rest.startswith(" — "):
                        return item[:at + 1], rest[3:].strip()
                    break
        return item.strip(), ""
    name, _, message = item.partition(" — ")
    return name.strip(), message.strip()


def _failure_id(item: str) -> str:
    return _split_failure(item)[0]


def _name_related_test(rel: str, changed: Iterable[str]) -> bool:
    """True when the test file is tied to a changed file by NAME (test_<stem>*.py,
    <stem>_test.py) or is itself one of the changed files — i.e. the test the
    user most plausibly asked about. Pre-existing failures there still get the
    fix round: "fix add()" fails before and after a wrong fix, and that is not
    'somebody else's broken test'."""
    low = rel.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for raw in changed:
        if not raw:
            continue
        crel = raw.replace("\\", "/")
        if crel.lower().endswith("/" + rel.lower()) or crel.lower() == rel.lower():
            return True
        base = crel.rsplit("/", 1)[-1]
        stem = (base.rsplit(".", 1)[0] if "." in base else base).lower()
        if stem and (low in (f"test_{stem}.py", f"{stem}_test.py") or low.startswith(f"test_{stem}_") or low.startswith(f"test_{stem}.")):
            return True
    return False


def _test_files_from_failures(failures: Iterable[str]) -> List[str]:
    """`tests/test_a.py::test_x — AssertionError` → `tests/test_a.py`."""
    out: List[str] = []
    for item in failures:
        node = _failure_id(item)
        path = node.split("::", 1)[0].strip().replace("\\", "/")
        if path and path not in out:
            out.append(path)
    return out


def compare_with_baseline(workspace: str, checkpoint_sha: Optional[str], spec: Dict[str, Any],
                          res: Dict[str, Any], changed: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Tests failed after the turn: run the SAME test files against the
    checkpoint tree (exported to a temp dir) and split the failures into
    `new_failures` (caused by this change) and `pre_existing` (failed before
    too). A pre-existing failure in a test file that is not tied by name to
    the changed files is *exempt*: when every failure is exempt the run is
    flagged `pre_existing_only` and costs no fix round. Only for pytest with a
    known test-file list; never raises.

    A full-suite run has no `related_files`. Without a fallback the star IoU
    (or any other pre-existing fail) was re-charged as a new failure on every
    turn — seen live, surviving three task gates. The files that actually
    failed are enough to re-run against the checkpoint."""
    res.setdefault("new_failures", list(res.get("failures") or []))
    res.setdefault("pre_existing", [])
    # Until the same tests have been run on the earlier state, nothing says
    # whose failure this is: "unknown" is the honest value, and what the
    # agent is told depends on it (failure_message). A check the person
    # declared for the work is different: passing it is what was asked, so
    # its failure is the turn's to resolve whatever the earlier state was.
    res["attribution"] = "declared" if spec.get("kind") == "custom" else "unknown"
    changed = list(changed or [])
    files = list(res.get("related_files") or []) or _test_files_from_failures(res.get("failures") or [])
    # Why the earlier state was not looked at, when it was not: "unknown"
    # with no reason reads the same for a missing checkpoint and for a crash.
    if not checkpoint_sha or spec.get("kind") != "pytest" or not files:
        res["not_compared"] = ("no checkpoint of the earlier state" if not checkpoint_sha else
                               "not a pytest run" if spec.get("kind") != "pytest" else "no test files to run again")
        return res
    if not bool(_setting("agent_project_tests_baseline", True)):
        res["not_compared"] = "the comparison is turned off"
        return res
    import tempfile
    try:
        from src import workspace_checkpoints as wc
    except Exception:
        res["not_compared"] = "checkpoints are not available"
        return res
    tmp = tempfile.mkdtemp(prefix="odysseus-baseline-")
    try:
        res["comparison_tried"] = True
        if not wc.export_tree(workspace, checkpoint_sha, tmp):
            res["baseline"] = {"ran": False, "summary": "checkpoint export failed"}
            res["not_compared"] = "the earlier state could not be rebuilt from its checkpoint"
            return res
        base_spec = dict(spec)
        base = run_tests(tmp, base_spec, test_files=files)
        res["baseline"] = compact(base)
        if not base.get("ran") or base.get("inconclusive"):
            why = " ".join(str(base.get("summary") or "no result").split())[:160]
            res["not_compared"] = f"the same tests on the earlier state did not reach a verdict ({why})"
            return res
        res["attribution"] = "compared"
        before = {_failure_id(f) for f in (base.get("failures") or [])}
        cur = list(res.get("failures") or [])
        cur_ids = {_failure_id(f) for f in cur}
        # A failure whose name was not read whole, now or before, is matched with
        # nothing: the same beginning is not the same test. It stays a failure
        # nobody attributed, beside the ones the comparison did settle.
        unclear = set(res.get("unclear_ids") or []) | set(base.get("unclear_ids") or [])
        loose = [f for f in cur if _failure_id(f) in unclear]
        res["pre_existing"] = [f for f in cur if _failure_id(f) in before and f not in loose]
        res["new_failures"] = [f for f in cur if f not in res["pre_existing"]]
        if loose:
            res["unattributed"] = list(res.get("unattributed") or []) + [f for f in loose
                                                                           if f not in (res.get("unattributed") or [])]
        # Additive (VER-02): the baseline failures that do NOT reappear now —
        # what this turn actually fixed, not just what it left broken. Not
        # failing is not passing: the run may have stopped before reaching a
        # test, skipped it or left it out. "Fixed" is an earlier failure the
        # run itself names as passed; the rest is unconfirmed, whatever the
        # options of the runner suggest.
        absent = [f for f in (base.get("failures") or []) if _failure_id(f) not in cur_ids]
        passed = set(res.get("passed_ids") or []) - unclear     # a name not read whole is no one's pass
        res["fixed"] = [f for f in absent if _failure_id(f) in passed]
        unconfirmed = [f for f in absent if _failure_id(f) not in passed]
        if unconfirmed:
            res["unconfirmed"] = unconfirmed
        exempt = [f for f in res["pre_existing"]
                  if not _name_related_test(_failure_id(f).split("::", 1)[0], changed)]
        res["exempt"] = exempt
        if cur and not res["new_failures"] and len(exempt) == len(cur):
            res["pre_existing_only"] = True
            res["summary"] = (res.get("summary") or "failed") + " — all failing before this change too (pre-existing)"
    except Exception as e:  # noqa: BLE001
        logger.debug("[project-tests] baseline comparison failed: %s", e)
        if res.get("attribution") != "compared":
            res["not_compared"] = f"the comparison broke ({type(e).__name__})"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return res


def _node_executable() -> Optional[str]:
    return shutil.which("node") or shutil.which("node.exe")


def run_node_tests(
    workspace: str,
    files: Iterable[str],
    *,
    timeout_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Run `node --test` on the given related files. Never raises."""
    rel: List[str] = []
    for raw in files:
        if not raw:
            continue
        path = raw.replace("\\", "/")
        if os.path.isfile(os.path.join(workspace, *path.split("/"))) and path not in rel:
            rel.append(path)
    node = _node_executable()
    if not rel:
        return {
            "ran": False, "kind": "node", "label": "node --test", "scope": "related",
            "ok": None, "inconclusive": True, "summary": "no node test files",
            "failures": [], "related_files": [], "command": "", "duration_s": 0.0,
        }
    if not node:
        return {
            "ran": False, "kind": "node", "label": "node --test", "scope": "related",
            "ok": None, "inconclusive": True, "summary": "node is not available",
            "failures": [], "related_files": rel, "command": "", "duration_s": 0.0,
        }
    spec = {
        "kind": "node",
        "argv": [node, "--test", *rel],
        "label": "node --test",
    }
    res = run_tests(workspace, spec, timeout_s=timeout_s)
    res["scope"] = "related"
    res["related_files"] = rel
    return res


_NODE_NOT_COMPARED = "the node tests are not run on the earlier state"


def _merge_node_tests(primary: Optional[Dict[str, Any]], node: Dict[str, Any]) -> Dict[str, Any]:
    """Pytest result plus `node --test`. Overall ok is AND of both runs."""
    related = list(dict.fromkeys(
        list((primary or {}).get("related_files") or [])
        + list(node.get("related_files") or [])
    ))
    node_failed = bool(node.get("ran")) and not (bool(node.get("ok")) and not node.get("inconclusive"))
    if not primary or not primary.get("ran"):
        out = dict(node)
        out["related_files"] = related
        if primary and primary.get("summary"):
            out["pytest_skipped"] = primary.get("summary")
        if node_failed and not node.get("inconclusive"):
            # Nothing ran these on the earlier state: whose failure it is is not known.
            out["attribution"] = "unknown"
            out["not_compared"] = _NODE_NOT_COMPARED
            out["unattributed"] = list(node.get("failures") or [])
        return out
    out = dict(primary)
    out["node_tests"] = {
        k: node.get(k) for k in (
            "ran", "kind", "ok", "summary", "exit_code", "command",
            "failures", "inconclusive", "duration_s", "related_files", "timed_out",
        ) if k in node
    }
    out["related_files"] = related
    node_ran = bool(node.get("ran"))
    node_ok = bool(node.get("ok")) and not node.get("inconclusive")
    # Each run's verdict is weighed on its own. A failure one of them reported
    # in full stands whatever the other did; a run that did not reach a verdict
    # (it timed out) makes the whole undecided only when nothing failed for sure.
    primary_failed_for_sure = primary.get("ok") is False and not primary.get("inconclusive")
    node_failed_for_sure = node_ran and node.get("ok") is False and not node.get("inconclusive")
    undecided = bool(primary.get("inconclusive")) or (node_ran and bool(node.get("inconclusive")))
    out["pytest_verdict"] = {k: primary.get(k) for k in ("ok", "inconclusive", "timed_out", "summary") if k in primary}
    node_sum = node.get("summary") or ("passed" if node_ok else "failed")
    if node_ran:
        out["summary"] = (out.get("summary") or "") + f"; node --test: {node_sum}"
        if node.get("command"):
            prev = out.get("command") or ""
            out["command"] = (prev + " && " if prev else "") + node["command"]
        if not node_ok:
            out["ok"] = False
            out["failures"] = list(out.get("failures") or []) + list(node.get("failures") or [])
            if node_failed_for_sure:
                # Each runner keeps its own attribution. What pytest's comparison
                # found says nothing about these: they are not "pre-existing"
                # because pytest's were, and not "new" because pytest was green.
                out["unattributed"] = list(node.get("failures") or [])
                out["pre_existing_only"] = False
                if not primary_failed_for_sure:
                    out["attribution"] = "unknown"          # every failure there is comes from the uncompared run
                    out["not_compared"] = _NODE_NOT_COMPARED
        if out.get("kind") == "pytest":
            out["kind"] = "pytest+node"
    elif node.get("inconclusive"):
        note = node.get("summary") or "node tests skipped"
        out["summary"] = (out.get("summary") or "") + f"; {note}"
    if node_ran:
        if primary_failed_for_sure or node_failed_for_sure:
            out["ok"], out["inconclusive"] = False, False
        elif undecided:
            out["inconclusive"] = True          # a pass beside a run without a verdict is not a pass of both
    return out


def run_for_turn(workspace: str, changed: Iterable[str], *, override: Optional[str] = None,
                 checkpoint_sha: Optional[str] = None,
                 preferred_python: Optional[str] = None,
                 observed_targets: Optional[Iterable[str]] = None) -> Optional[Dict[str, Any]]:
    """Detect + run. None when the feature is off or no runner exists. With a
    checkpoint, failures are compared against the pre-turn state."""
    if not workspace:
        return None
    if not bool(_setting("agent_project_tests", True)):
        return None
    override = override or str(_setting("agent_project_test_command", "") or "").strip() or None
    spec = detect_test_command(workspace, override, preferred_python=preferred_python)
    if spec and observed_targets:
        spec["observed_targets"] = list(observed_targets)
    changed_list = list(changed)
    scope = str(_setting("agent_project_tests_scope", "related") or "related")
    res: Optional[Dict[str, Any]] = None
    if spec:
        res = run_tests(workspace, spec, changed=changed_list, scope=scope)
        logger.info("[harness] project tests (%s, %s): ok=%s %s in %ss", spec.get("kind"), res.get("scope"),
                    res.get("ok"), res.get("summary"), res.get("duration_s"))
        if res.get("ran") and res.get("ok") is False and not res.get("inconclusive"):
            res = compare_with_baseline(workspace, checkpoint_sha, spec, res, changed=changed_list)
            if res.get("pre_existing_only"):
                logger.info("[harness] project tests: every failure is pre-existing (failed at the checkpoint too)")
    node_files: List[str] = []
    if scope == "related":
        node_files = [f for f in related_test_files(workspace, changed_list) if _is_node_test_file(f)]
    if node_files:
        node_res = run_node_tests(workspace, node_files)
        logger.info("[harness] node tests: ok=%s %s in %ss",
                    node_res.get("ok"), node_res.get("summary"), node_res.get("duration_s"))
        res = _merge_node_tests(res, node_res)
    return res


def repeats_unattributed(ledger: Any, res: Dict[str, Any]) -> bool:
    """Whether this failing result, which the runtime cannot attribute to the
    turn, is one the turn has already been asked about. Asked once, the agent
    can find out whose failure it is; asked again about the same failures, it
    can only be pushed into changing something to make them go away."""
    loose = {_failure_id(f) for f in (res.get("unattributed") or [])}
    known_new = {_failure_id(f) for f in (res.get("new_failures") or [])} - loose
    if res.get("attribution") != "unknown" and not (loose and not known_new):
        return False        # a comparison showed failures this change brought: that is asked for every time
    shown = getattr(ledger, "tests_unattributed_shown", None)
    if shown is None:
        return False
    ids = loose if res.get("attribution") != "unknown" else {_failure_id(f) for f in (res.get("failures") or [])}
    if ids and ids <= shown:
        return True
    shown.update(ids)
    return False


def shown_failure(item: str) -> str:
    """A failure as it is shown: the test's name without the values it was
    run with (the mark every other note uses for them), then its message.
    What is compared is always the failure as it was read, never this."""
    from src.suite_outcome import without_parameters
    node, message = _split_failure(str(item or ""))
    case = node.find("::")
    opened = node.find("[", case) if case != -1 else -1
    if opened != -1:
        # Values are marked only when the name is known to end where they close.
        # A name kept unread-whole shows nothing from the opening on: a mark made
        # from a piece of it would be a mark of nothing.
        depth, close = 0, -1
        for at in range(opened, len(node)):
            if node[at] == "[":
                depth += 1
            elif node[at] == "]":
                depth -= 1
                if depth == 0:
                    close = at
                    break
        if close != len(node) - 1:
            return node[:opened] + "[...]"
    return without_parameters(node) + (" — " + message if message else "")


def whose_failures(res: Dict[str, Any]) -> List[str]:
    """For each failure of a result, in its order, whose it is as far as the
    comparison settled it: "earlier" (it failed before the change too),
    "change" (compared, and it did not fail before), "unknown" (matched with
    nothing, or nothing was compared) or "declared" (the check was declared
    for the work, so its failures are the work's to resolve). Decided on the
    failures as they were read: two that are shown alike are still two, and a
    copy made to be read cannot tell them apart."""
    attribution = res.get("attribution")
    earlier = list(res.get("pre_existing") or [])
    loose = list(res.get("unattributed") or [])
    whose = []
    for failure in res.get("failures") or []:
        if attribution == "compared":
            whose.append("earlier" if failure in earlier else "unknown" if failure in loose else "change")
        else:
            whose.append("declared" if attribution == "declared" else "unknown")
    return whose


def failures_key(res: Dict[str, Any], salt: str = "") -> str:
    """One short mark for the failures of a result as they were read, names
    whole: two results whose failures are shown alike and are not the same
    failures get two marks. It is for telling two results apart. With a
    `salt` the caller keeps to itself, the mark tells nobody else anything,
    not even whether a name they guess is among the failures."""
    import hashlib
    names = sorted(_failure_id(str(f)) for f in (res.get("failures") or []))
    if not names:
        return ""
    return hashlib.sha256("\n".join([str(salt)] + names).encode("utf-8", "replace")).hexdigest()[:16]


def shown_output(text: str) -> str:
    """A run's output as it is shown: no values in the test names it holds."""
    return _hide_values(text)


_NAMED_WITH_VALUES = re.compile(r"(::[^\s\[\]:]+)\[")
_SECTION_HEADING = re.compile(r"^(_{3,} )(.*?)( _{3,})$")


def _hide_values(text: str) -> str:
    """A run's output with the values taken out of every test name in it:
    `file::test[values]` wherever it stands, and the heading of a test's own
    section (`___ test[values] ___`, also the ones for its setup and
    teardown). The mark is the one `shown_failure` gives the same name.
    Where the bracket that closes the values is not on the line, or what
    follows the close may still be part of them (text stuck to it, or a
    closing bracket nothing opened), nothing from the opening to the end of
    the line is kept. Doing it twice changes nothing."""
    from src.suite_outcome import without_parameters
    lines = []
    for line in str(text or "").split("\n"):
        heading = _SECTION_HEADING.match(line)
        if heading and "[" in heading.group(2) and "::" not in heading.group(2):
            inner = heading.group(2)
            opened = inner.index("[")
            if inner.endswith("]"):
                marked = without_parameters("x::y[" + inner[opened + 1:])[len("x::y"):]
            else:
                marked = "[...]"
            lines.append(heading.group(1) + inner[:opened] + marked + heading.group(3))
            continue
        done, at = "", 0
        while True:
            found = _NAMED_WITH_VALUES.search(line, at)
            if not found:
                done += line[at:]
                break
            opened = found.end() - 1
            depth, close = 0, -1
            for i in range(opened, len(line)):
                if line[i] == "[":
                    depth += 1
                elif line[i] == "]":
                    depth -= 1
                    if depth == 0:
                        close = i
                        break
            after = line[close + 1:] if close != -1 else ""
            if close == -1 or (after and not after[0].isspace()) or _closes_unopened(after):
                done += line[at:opened] + "[...]"
                break
            name = "x" + found.group(1) + line[opened:close + 1]
            done += line[at:found.start()] + without_parameters(name)[len("x"):]
            at = close + 1
        lines.append(done)
    return "\n".join(lines)


def failure_message(res: Dict[str, Any]) -> str:
    """The bounded fix-round instruction for the model."""
    if res.get("attribution") == "unknown":
        # No earlier state was compared: the runtime does not know that the
        # change caused this, so it does not say so, and it asks for that to
        # be established before anything is changed on account of it.
        lines = [
            "[Harness check — automatic message from the runtime, not from the user]",
            f"Tests of this project are failing ({res.get('label') or res.get('command')}"
            + (f", scope: {', '.join(res.get('related_files') or [])}" if res.get("related_files") else "") + "):",
            f"Result: {res.get('summary') or 'failed'}",
        ]
        for f in (res.get("failures") or [])[:8]:
            lines.append(f"- {shown_failure(f)}")
        tail = _hide_values(res.get("output_tail") or "").strip()
        if tail:
            lines.append("Output (tail):")
            lines.append(tail[-2500:])
        # Say what is actually known about the comparison: never tried for lack
        # of an earlier state, or tried and without a result, and why.
        reason = str(res.get("not_compared") or "")
        if not reason or reason.startswith("no checkpoint"):
            known = "The runtime has no earlier state of this project to compare with"
        elif res.get("comparison_tried"):
            known = ("The runtime tried to compare with the state before your change and has no result from it: "
                     + reason)
        else:
            known = "No comparison with the state before your change is available (" + reason + ")"
        lines.append(
            known + ", so it does not know whether your "
            "change caused this. Find out before changing anything on account of it: run the failing test on the "
            "code as it was before your change (your change set aside and then put back, or a clean copy) and "
            "compare. If it fails the same way without your change, it is not yours: leave it and the test as they "
            "are, say so in one sentence and continue. If your change causes it, fix the cause. Do NOT delete, skip "
            "or weaken tests to make them pass."
        )
        return "\n".join(lines)
    loose = list(res.get("unattributed") or [])
    brought = [f for f in (res.get("new_failures") or []) if f not in loose]
    lines = [
        "[Harness check — automatic message from the runtime, not from the user]",
        (f"The project's tests FAILED after your changes ({res.get('label') or res.get('command')}" if brought or not loose
         else f"Tests of this project are failing ({res.get('label') or res.get('command')}")
        + (f", scope: {', '.join(res.get('related_files') or [])}" if res.get("related_files") else "") + "):",
        f"Result: {res.get('summary') or 'failed'}",
    ]
    pre = list(res.get("pre_existing") or [])
    unclear = set(res.get("unclear_ids") or [])
    for f in (res.get("failures") or [])[:8]:
        tag = (" (this one already failed before your change)" if f in pre else
               " (its name could not be read whole from the output, so it was matched with nothing from the state "
               "before your change: whose it is is not known)" if f in loose and _failure_id(f) in unclear else
               " (not compared with the state before your change: whose it is is not known)" if f in loose else "")
        lines.append(f"- {shown_failure(f)}{tag}")
    if loose:
        lines.append("For a failure that was not compared, find out whose it is before changing anything on its "
                     "account: run that test on the code as it was before your change and compare.")
    if pre:
        lines.append("A test that already failed before your change may be what the user asked you to fix, or "
                     "someone else's broken test: decide from the request. If it is unrelated, leave it and say so.")
    tail = _hide_values(res.get("output_tail") or "").strip()
    if tail:
        lines.append("Output (tail):")
        lines.append(tail[-2500:])
    lines.append(
        "Fix the CAUSE with edit_file (read the failing test and the code it exercises first). "
        "Do NOT delete, skip or weaken tests to make them pass, and do not re-run the whole suite "
        "yourself — the runtime re-runs it when you finish. If the failure is unrelated to your "
        "change (pre-existing), name the test in ONE sentence and continue the remaining plan. "
        "Do not ask the user whether to investigate it versus accepting it as baseline — that "
        "is not a blocker."
    )
    return "\n".join(lines)


def compact(res: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """What gets persisted with the message / emitted to the UI."""
    if not res:
        return None
    keys = ("ran", "kind", "label", "scope", "ok", "exit_code", "output_matched", "timed_out", "duration_s",
            "summary", "failures", "inconclusive", "command", "related_files", "interpreter", "attribution",
            "new_failures", "pre_existing", "pre_existing_only", "exempt", "baseline", "fixed", "unconfirmed",
            "node_tests", "ui_verify", "verifier_error", "not_compared", "comparison_tried", "unattributed", "observed_runs", "pytest_verdict")
    out = {k: res.get(k) for k in keys if k in res}
    # This copy is read by people and kept: test names go without the values they
    # were run with. The result itself is left as it was read, to compare with.
    for key in _FAILURE_LISTS:
        if isinstance(out.get(key), list):
            out[key] = [shown_failure(f) for f in out[key]]
    for key in ("node_tests", "baseline"):
        inner = out.get(key)
        if isinstance(inner, dict):
            inner = dict(inner)
            for name in _FAILURE_LISTS:
                if isinstance(inner.get(name), list):
                    inner[name] = [shown_failure(f) for f in inner[name]]
            if isinstance(inner.get("output_tail"), str):
                inner["output_tail"] = _hide_values(inner["output_tail"])
            out[key] = inner
    out["output_tail"] = _hide_values(res.get("output_tail") or "")[-1500:]
    return out


_FAILURE_LISTS = ("failures", "new_failures", "pre_existing", "exempt", "fixed", "unconfirmed", "unattributed")
