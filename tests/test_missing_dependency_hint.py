"""A module the interpreter lacks is a fact about the interpreter; where the harness can find one that has it, it says which."""
import pytest

from src import missing_dependency_hint as md
from src import project_interpreter


def _res(output, code=1):
    return {"output": output, "exit_code": code}


@pytest.mark.parametrize("command,output", [
    ("python tests/run.py pkg.test_io", "Traceback (most recent call last):\n  File \"run.py\", line 3\nModuleNotFoundError: No module named 'yaml'"),
    ("cd app && python -m pytest -q", "ImportError while loading conftest\nE   ModuleNotFoundError: No module named 'attr'\nModuleNotFoundError: No module named 'attr'"),
    ("node tools/check.js", "node:internal/modules/cjs/loader:1080\n  throw err;\nError: Cannot find module 'left-pad'"),
    ("python -c \"import tool\" 2>&1 | tail -1", "ModuleNotFoundError: No module named 'tool'"),
])
def test_without_a_located_interpreter_the_note_says_what_to_look_for(command, output):
    note = md.hint("bash", {"command": command}, _res(output), locate=False)
    assert note and md.MARK in note
    assert "a fact about this interpreter, not yet about the code" in note
    assert "look for the environment the project is meant to run in" in note
    assert "before concluding that it cannot be run, or installing anything" in note
    assert "yaml" not in note and "attr" not in note            # no name of any package or tool


def test_the_harness_names_the_interpreter_that_has_the_module(monkeypatch):
    asked = []

    def fake(module, folders=()):
        asked.append((module, list(folders)))
        return "/srv/envs/project/bin/python"
    monkeypatch.setattr(project_interpreter, "on_disk", fake)
    out = "ModuleNotFoundError: No module named 'yaml.loader'"
    note = md.hint("bash", {"command": "cd /srv/app && python run.py"}, _res(out))
    assert asked == [("yaml", ["/srv/app"])]
    assert "The environment of `/srv/envs/project/bin/python` on this machine holds that module among its files" in note
    assert "Install nothing for this" in note and "look for the environment" not in note


def test_when_none_is_found_or_the_search_breaks_the_note_still_goes(monkeypatch):
    monkeypatch.setattr(project_interpreter, "on_disk", lambda *a, **k: None)
    out = "ModuleNotFoundError: No module named 'yaml'"
    assert "look for the environment the project is meant to run in" in md.hint("bash", {"command": "python run.py"}, _res(out))

    def broken(*a, **k):
        raise OSError("no")
    monkeypatch.setattr(project_interpreter, "on_disk", broken)
    assert "look for the environment the project is meant to run in" in md.hint("bash", {"command": "python run.py"}, _res(out))


@pytest.mark.parametrize("tool,command,output", [
    ("bash", "cat build.log", "ModuleNotFoundError: No module named 'yaml'"),          # a log that was only read
    ("bash", "grep -rn 'No module named' logs/", "logs/a.txt:3:ModuleNotFoundError: No module named 'x'"),
    ("bash", "python run.py", "3 passed in 0.2s"),
    ("read_file", "", "ModuleNotFoundError: No module named 'yaml'"),
    ("bash", "python run.py", "ValueError: the module named in the config is missing"),
])
def test_no_note_for_reading_or_for_other_errors(tool, command, output):
    assert md.hint(tool, {"command": command}, _res(output), locate=False) is None


def test_the_search_reads_files_starts_nothing_and_never_offers_the_one_it_runs_on(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    def forbidden(*a, **k):
        raise AssertionError("the search started a process")
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    assert project_interpreter.on_disk("surely_missing_module_xyz_123", [str(tmp_path)]) is None
    assert not project_interpreter.has_module_on_disk(sys.executable, "not a module")     # not a name
    assert not hasattr(project_interpreter, "with_module")                               # the route that asked by running is gone
    own = os.path.realpath(sys.executable)
    assert all(os.path.realpath(c) != own for c in project_interpreter.candidates([str(tmp_path)]))
