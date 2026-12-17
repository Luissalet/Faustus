"""A module the interpreter lacks is reported as a fact about the interpreter."""
import pytest

from src import missing_dependency_hint as md


def _res(output, code=1):
    return {"output": output, "exit_code": code}


@pytest.mark.parametrize("command,output", [
    ("python tests/run.py pkg.test_io", "Traceback (most recent call last):\n  File \"run.py\", line 3\nModuleNotFoundError: No module named 'yaml'"),
    ("cd app && python -m pytest -q", "ImportError while loading conftest\nE   ModuleNotFoundError: No module named 'attr'\nModuleNotFoundError: No module named 'attr'"),
    ("node tools/check.js", "node:internal/modules/cjs/loader:1080\n  throw err;\nError: Cannot find module 'left-pad'"),
    ("python -c \"import tool\" 2>&1 | tail -1", "ModuleNotFoundError: No module named 'tool'"),
])
def test_the_note_says_what_the_error_is_about_and_what_to_look_for(command, output):
    note = md.hint("bash", {"command": command}, _res(output))
    assert note and md.MARK in note
    assert "a fact about this interpreter, not yet about the code" in note
    assert "look for the environment the project is meant to run in" in note
    assert "before concluding that it cannot be run, or installing anything" in note
    assert "yaml" not in note and "attr" not in note            # no name of any package or tool


@pytest.mark.parametrize("tool,command,output", [
    ("bash", "cat build.log", "ModuleNotFoundError: No module named 'yaml'"),          # a log that was only read
    ("bash", "grep -rn 'No module named' logs/", "logs/a.txt:3:ModuleNotFoundError: No module named 'x'"),
    ("bash", "python run.py", "3 passed in 0.2s"),
    ("read_file", "", "ModuleNotFoundError: No module named 'yaml'"),
    ("bash", "python run.py", "ValueError: the module named in the config is missing"),
])
def test_no_note_for_reading_or_for_other_errors(tool, command, output):
    assert md.hint(tool, {"command": command}, _res(output)) is None
