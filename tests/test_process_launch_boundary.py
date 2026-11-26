"""Keep process creation behind the shared Windows console policy."""

import ast
import asyncio
import subprocess
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import process_hidden

ROOT = Path(__file__).resolve().parents[1]
BOUNDARY = "src/process_hidden.py"
VENDORED = ROOT / "src/hoard_link"
LAUNCHERS = {
    "subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
    "subprocess.check_output", "subprocess.getoutput", "subprocess.getstatusoutput",
    "os.system", "os.popen", "os.startfile", "os.fork", "os.forkpty",
    "webbrowser.open", "webbrowser.open_new", "webbrowser.open_new_tab", "pty.spawn",
    "_winapi.CreateProcess", "win32process.CreateProcess", "anyio.open_process", "anyio.run_process",
}
LAUNCH_PREFIXES = ("asyncio.create_subprocess_", "asyncio.subprocess.create_subprocess_",
                   "os.exec", "os.spawn", "os.posix_spawn")
MODULES = {"os", "subprocess", "asyncio", "asyncio.subprocess", "webbrowser", "pty",
           "_winapi", "win32process", "anyio", "importlib", "builtins"}
IMPORTERS = {"__import__", "builtins.__import__", "importlib.__import__", "importlib.import_module"}
ATTRIBUTE_READERS = {"getattr", "builtins.getattr"}

# The system handler is the feature in each of these explicit open actions.
# Match path, containing function, launcher and argument so additional calls fail.
USER_OPEN = {
    # The desktop launcher opens the UI at startup and from its tray menu.
    ("launcher.py", "open_browser", "webbrowser.open", "url"),
    ("launcher.py", "on_open_browser", "webbrowser.open", "url"),
    ("routes/workspace_routes.py", "open_in_editor", "os.startfile", "target"),
}


def _assigned_names(target, value):
    if isinstance(target, ast.Name):
        yield target.id, value
    elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
        if len(target.elts) == len(value.elts):
            for left, right in zip(target.elts, value.elts):
                yield from _assigned_names(left, right)


def _resolve_names(tree):
    aliases = defaultdict(set)
    imports = {}
    assignments = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                name = item.asname or item.name.split(".")[0]
                aliases[name].add(item.name if item.asname else name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported = [f"{node.module}.{item.name}" for item in node.names]
            imports[node] = imported
            for item, name in zip(node.names, imported):
                aliases[item.asname or item.name].add(name)
                if item.name == "subprocess" and node.module != "asyncio":
                    aliases[item.asname or item.name].add("subprocess")
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                assignments.extend(_assigned_names(target, node.value))

    def names(node):
        if isinstance(node, ast.Name):
            return aliases.get(node.id, {node.id})
        if isinstance(node, ast.Attribute):
            qualified = {f"{base}.{node.attr}" for base in names(node.value)}
            if node.attr == "subprocess":
                # Also catch re-exports such as process_hidden.subprocess.run.
                qualified.add("subprocess")
            return qualified
        if isinstance(node, ast.Call) and node.args:
            functions = names(node.func)
            if functions & IMPORTERS and isinstance(node.args[0], ast.Constant):
                module = node.args[0].value
                return {module} if isinstance(module, str) else set()
            if functions & ATTRIBUTE_READERS and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                attr = node.args[1].value
                if isinstance(attr, str):
                    qualified = {f"{base}.{attr}" for base in names(node.args[0])}
                    if attr == "subprocess":
                        qualified.add("subprocess")
                    return qualified
        return set()

    # Only keep module and loader aliases. Callable launch aliases are already
    # caught by inspecting their assignment or import, even if never used.
    watched = MODULES | IMPORTERS | ATTRIBUTE_READERS
    changed = True
    while changed:
        changed = False
        for target, value in assignments:
            bound = (names(value) & watched) - aliases.get(target, set())
            if bound:
                aliases[target].update(bound)
                changed = True
    return names, imports


def _type_reference(node, parents):
    """Popen is also the class used for type checks on an existing process."""
    parent = parents.get(node)
    while isinstance(parent, ast.Tuple):
        node, parent = parent, parents.get(parent)
    return (isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name)
            and parent.func.id in {"isinstance", "issubclass"}
            and len(parent.args) == 2 and parent.args[1] is node)


def _direct_launches(source, path):
    tree = ast.parse(source, filename=path)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    annotations = set()
    for node in ast.walk(tree):
        for value in (getattr(node, "annotation", None), getattr(node, "returns", None)):
            if value is not None:
                annotations.update(ast.walk(value))

    names, imports = _resolve_names(tree)
    for node in ast.walk(tree):
        if node in annotations:
            continue
        candidates = imports.get(node) if isinstance(node, ast.ImportFrom) else names(node)
        candidates = candidates or set()
        if isinstance(node, ast.Attribute) and node.attr in {"subprocess_exec", "subprocess_shell"}:
            candidates = {*candidates, f"event_loop.{node.attr}"}
        for name in sorted(set(candidates)):
            if (name not in LAUNCHERS and not name.startswith(LAUNCH_PREFIXES)
                    and name not in {"subprocess.*", "asyncio.*", "asyncio.subprocess.*",
                                     "os.*", "webbrowser.*", "event_loop.subprocess_exec",
                                     "event_loop.subprocess_shell"}):
                continue
            if name == "subprocess.Popen" and _type_reference(node, parents):
                continue
            parent = parents.get(node)
            arg = ast.unparse(parent.args[0]) if isinstance(parent, ast.Call) and parent.func is node and parent.args else ""
            while parent is not None and not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                parent = parents.get(parent)
            yield (path, parent.name if parent else "", name, arg), node.lineno


def test_process_launches_use_the_shared_boundary():
    permitted = USER_OPEN.copy()
    violations = []
    files = [ROOT / "launcher.py"]
    for directory in ("core", "evals", "routes", "services", "src"):
        # The vendored library is checked and updated in its upstream repository.
        files.extend(sorted(file for file in (ROOT / directory).rglob("*.py")
                            if not file.is_relative_to(VENDORED)))
    for file in files:
        path = file.relative_to(ROOT).as_posix()
        if path == BOUNDARY:
            continue
        for site, line in _direct_launches(file.read_bytes(), path):
            if site in permitted:
                permitted.remove(site)
            else:
                violations.append(f"{path}:{line}: {site[2]}")
    assert not violations, "Launch through src.process_hidden:\n" + "\n".join(violations)
    assert not permitted, f"Remove unused explicit-open exceptions: {permitted}"


def test_embedded_python_uses_the_shared_boundary():
    from routes.cookbook_helpers import _cached_model_scan_script
    from src import sandbox_probe

    scripts = [
        ("cached model scanner", _cached_model_scan_script(), process_hidden.standalone_launch_source()),
        ("sandbox probe", sandbox_probe._python_script([]), process_hidden.standalone_launch_source()),
        ("sandbox descendants probe", sandbox_probe._DESCENDANTS_PROBE, process_hidden.standalone_launch_source(popen=True)),
    ]
    for label, script, prelude in scripts:
        assert script.startswith(prelude), label
        ast.parse(script, filename=label)
        assert not list(_direct_launches(script.removeprefix(prelude), label)), label


def test_deterministic_evaluation_launch_preserves_its_options(monkeypatch):
    from evals.injection import service

    def simulate_child(argv, **options):
        assert argv[1:3] == ["-m", "evals.injection.runner"]
        assert options["cwd"] == service._REPO_ROOT
        assert options["stdin"] == subprocess.DEVNULL
        assert options["capture_output"] is True
        assert options["timeout"] == service._DETERMINISTIC_TIMEOUT_S
        assert options["creationflags"] == process_hidden.CREATE_NO_WINDOW
        summary = Path(argv[argv.index("--summary-json") + 1])
        summary.write_text('{"cases": 0}', encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(process_hidden, "IS_WINDOWS", True)
    monkeypatch.setattr(subprocess, "run", simulate_child)
    assert service._run_deterministic_isolated([]) == {"cases": 0}


@pytest.mark.parametrize(("snippet", "launcher"), [
    ("from subprocess import *; run(['helper'])", "subprocess.*"),
    ("from subprocess import check_call as launch; launch(['helper'])", "subprocess.check_call"),
    ("import subprocess as sp; sp.getstatusoutput('helper')", "subprocess.getstatusoutput"),
    ("import subprocess; runner = subprocess.run; runner(['helper'])", "subprocess.run"),
    ("import subprocess as sp; module = sp; alias = module; alias.Popen(['helper'])", "subprocess.Popen"),
    ("import subprocess; module, = (subprocess,); module.run(['helper'])", "subprocess.run"),
    ("__import__('subprocess').run(['helper'])", "subprocess.run"),
    ("load = __import__; mod = load('subprocess'); mod.Popen(['helper'])", "subprocess.Popen"),
    ("import importlib as lib; lib.import_module('subprocess').run(['helper'])", "subprocess.run"),
    ("from importlib import import_module as load; mod = load('os'); mod.popen('helper')", "os.popen"),
    ("from src import process_hidden as helper; helper.subprocess.run(['helper'])", "subprocess.run"),
    ("from src.process_hidden import subprocess as sp; sp.Popen(['helper'])", "subprocess.Popen"),
    ("import subprocess; getattr(subprocess, 'run')(['helper'])", "subprocess.run"),
    ("import asyncio as loop; loop.create_subprocess_exec('helper')", "asyncio.create_subprocess_exec"),
    ("from asyncio.subprocess import create_subprocess_shell as start; start('helper')", "asyncio.subprocess.create_subprocess_shell"),
    ("loop.subprocess_exec(factory, 'helper')", "event_loop.subprocess_exec"),
    ("import os; os.system('helper')", "os.system"),
    ("import os as system; system.spawnv(0, 'helper', ['helper'])", "os.spawnv"),
])
def test_guard_detects_launches_and_references(snippet, launcher):
    assert launcher in {site[2] for site, _ in _direct_launches(snippet, "snippet.py")}


def test_guard_permits_process_types_constants_and_wrappers():
    script = """\
import asyncio
import subprocess as sp
from src.process_hidden import popen_hidden, run_hidden

def consume(child: sp.Popen) -> asyncio.subprocess.Process:
    assert isinstance(child, (asyncio.subprocess.Process, sp.Popen))
    popen_hidden(["helper"], stdin=sp.DEVNULL)
    asyncio.run(wait())
    return run_hidden(["helper"], capture_output=True)
"""
    assert not list(_direct_launches(script, "snippet.py"))


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("flags", [None, 0, 0x08 | 0x10 | 0x200 | 0x4000 | 0x1000000])
@pytest.mark.parametrize(("wrapper", "launcher"), [("run_hidden", "run"), ("popen_hidden", "Popen")])
def test_sync_options_are_forwarded(wrapper, launcher, flags, windows, monkeypatch):
    expected = object()
    calls = []

    def spy(*argv, **kwargs):
        calls.append((argv, kwargs))
        return expected

    monkeypatch.setattr(process_hidden, "IS_WINDOWS", windows)
    monkeypatch.setattr(subprocess, launcher, spy)
    args = (["helper", "space in argument"],)
    options = dict(cwd="work dir", env={"A": "B"}, stdin=subprocess.DEVNULL,
                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if launcher == "run":
        options.update(timeout=12, text=True, check=True)
    if flags is not None:
        options["creationflags"] = flags
    assert getattr(process_hidden, wrapper)(*args, **options) is expected
    intended = dict(options)
    if windows:
        intended["creationflags"] = ((flags or 0) & ~(0x08 | 0x10)) | 0x08000000
    assert calls == [(args, intended)]


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize(("wrapper", "launcher", "argv"), [
    ("create_subprocess_exec_hidden", "create_subprocess_exec", ("helper", "space in argument")),
    ("create_subprocess_shell_hidden", "create_subprocess_shell", ("helper argument",)),
])
async def test_async_options_are_forwarded(wrapper, launcher, argv, windows, monkeypatch):
    expected = object()
    calls = []

    async def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return expected

    monkeypatch.setattr(process_hidden, "IS_WINDOWS", windows)
    monkeypatch.setattr(asyncio, launcher, spy)
    flags = 0x08 | 0x10 | 0x200 | 0x4000
    options = dict(cwd="work dir", env={"A": "B"}, stdout=asyncio.subprocess.PIPE,
                   stderr=asyncio.subprocess.STDOUT, creationflags=flags)
    assert await getattr(process_hidden, wrapper)(*argv, **options) is expected
    intended = dict(options)
    if windows:
        intended["creationflags"] = 0x08000000 | 0x200 | 0x4000
    assert calls == [(argv, intended)]


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("popen", [False, True])
def test_standalone_launch_uses_the_target_platform(windows, popen):
    launcher = "Popen" if popen else "run"
    name = "popen_hidden" if popen else "run_hidden"
    calls = []
    argv = ["helper"]
    spy = SimpleNamespace(**{launcher: lambda args, **options: calls.append((args, options))})
    scope = {}
    exec(process_hidden.standalone_launch_source(popen=popen), scope)
    scope.update(os=SimpleNamespace(name="nt" if windows else "posix"), subprocess=spy)
    flags = 0x08 | 0x10 | 0x200 | 0x4000
    options = dict(cwd="work dir", stderr=subprocess.STDOUT, creationflags=flags)
    scope[name](argv, **options)
    expected = dict(options)
    if windows:
        expected["creationflags"] = 0x08000000 | 0x200 | 0x4000
    assert calls == [(argv, expected)]
