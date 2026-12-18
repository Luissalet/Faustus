"""Where the closing check looks for tests: a folder of tests inside the
package that changed, and the test files the request's own commands named,
each checked against the project."""
from src import project_tests as pt
from src import suite_outcome as so
from src.agent_harness import TurnLedger


def _tree(tmp_path):
    root = tmp_path / "paint"
    for folder in ("lib/paint/tests", "tests", "docs"):
        (root / folder).mkdir(parents=True)
    (root / "lib/paint/palette.py").write_text("def mix(a, b):\n    return a + b\n", encoding="utf-8")
    (root / "lib/paint/tests/test_palette.py").write_text("def test_mix():\n    assert True\n", encoding="utf-8")
    (root / "lib/paint/tests/test_brushes.py").write_text("def test_brush():\n    assert True\n", encoding="utf-8")
    (root / "tests/test_palette.py").write_text("def test_top():\n    assert True\n", encoding="utf-8")
    (root / "tests/test_export.py").write_text("def test_export():\n    assert True\n", encoding="utf-8")
    (root / "docs/notes.py").write_text("x = 1\n", encoding="utf-8")
    return root


def test_tests_kept_inside_the_package_are_found_beside_the_changed_file(tmp_path):
    root = _tree(tmp_path)
    found = pt.related_test_files(str(root), ["lib/paint/palette.py"])
    assert "lib/paint/tests/test_palette.py" in found and "tests/test_palette.py" in found   # both of that name
    assert "lib/paint/tests/test_brushes.py" not in found                                     # nothing ties it


def test_what_the_request_itself_ran_is_a_candidate_once_checked_against_the_project(tmp_path):
    root = _tree(tmp_path)
    outside = tmp_path / "elsewhere" / "test_other.py"
    outside.parent.mkdir()
    outside.write_text("def test_o():\n    assert True\n", encoding="utf-8")
    observed = ["lib/paint/tests/test_brushes.py::test_brush",     # some cases of a file: not a reason to run it whole
                "tests/test_export.py", "tests/test_export.py",     # once
                "tests/test_missing.py",                            # not there
                "docs/notes.py",                                    # there, and not a test file
                str(outside), "../elsewhere/test_other.py",         # outside the project
                "-k", "lib/paint"]                                  # a flag, a folder
    found = pt.related_test_files(str(root), ["lib/paint/palette.py"], observed=observed)
    assert found[0] == "tests/test_export.py"                       # what the request ran whole comes first
    assert set(found[1:]) == {"tests/test_palette.py", "lib/paint/tests/test_palette.py"}
    assert found[1] == "lib/paint/tests/test_palette.py"            # of two files of that name, the nearer one
    # without anything observed, as before
    assert "tests/test_export.py" not in pt.related_test_files(str(root), ["lib/paint/palette.py"])
    # only test files changed: what the request ran still counts
    assert pt.related_test_files(str(root), ["tests/test_palette.py"], observed=["tests/test_export.py"]) == [
        "tests/test_palette.py", "tests/test_export.py"]


def test_targets_are_read_from_the_command_and_kept_on_the_ledger():
    assert so.targets("cd lib && python -m pytest paint/tests/test_brushes.py::test_brush -q") == [
        "lib/paint/tests/test_brushes.py::test_brush"]
    # a run narrowed by name, or with something left out, names no targets: its limits cannot travel with them
    assert so.targets("python -m pytest tests/test_export.py -k fine -q") == []
    assert so.targets("python -m pytest --ignore tests/test_slow.py tests/test_fast.py") == []
    assert so.targets("python -m pytest tests --deselect tests/test_export.py::test_big") == []
    assert so.targets("python -m pytest --ignore=tests/test_slow.py tests/test_fast.py") == []
    for narrowed in ("--collect-only", "--co", "--lf", "--last-failed", "-kblue", "-mslow", "--some-plugin-option"):
        assert so.targets(f"python -m pytest tests/test_brush.py {narrowed}") == [], narrowed
    assert so.targets("python -m pytest tests/test_brush.py -q -x --tb=short -n 4") == ["tests/test_brush.py"]   # shown or scheduled
    assert so.targets("python -m pytest tests/test_export.py tests/test_palette.py -x") == [
        "tests/test_export.py", "tests/test_palette.py"]
    assert so.targets("ls tests && cat tests/test_export.py") == []          # not a test run
    ledger = TurnLedger(workspace=None, user_text="")
    ledger.record("bash", "python -m pytest tests/test_export.py -q", {"output": "1 passed in 0.1s", "exit_code": 0}, 1)
    ledger.record("bash", "python -m pytest tests/test_export.py -q", {"output": "1 passed in 0.1s", "exit_code": 0}, 2)
    ledger.record("bash", "git status", {"output": "", "exit_code": 0}, 3)
    assert ledger.test_targets == ["tests/test_export.py"]


def test_the_closing_run_is_given_what_the_request_ran(tmp_path, monkeypatch):
    root = _tree(tmp_path)
    seen = {}

    def _fake(workspace, spec, test_files=None, changed=None, scope="related", **kw):
        seen["files"] = pt.related_test_files(workspace, changed or [], observed=spec.get("observed_targets"))
        return {"ran": True, "ok": True, "kind": "pytest", "summary": "ok", "failures": []}
    monkeypatch.setattr(pt, "detect_test_command", lambda *a, **k: {"kind": "pytest", "argv": ["py", "-m", "pytest"], "label": "pytest"})
    monkeypatch.setattr(pt, "run_tests", _fake)
    monkeypatch.setattr(pt, "_setting", lambda key, default=None: default)
    pt.run_for_turn(str(root), ["lib/paint/palette.py"], observed_targets=["tests/test_export.py"])
    assert "tests/test_export.py" in seen["files"]


def test_what_is_tied_to_the_request_survives_a_short_list(tmp_path):
    root = _tree(tmp_path)
    for n in range(12):                                             # many files of the same name, far from the module
        folder = root / "tests" / f"area{n:02d}"
        folder.mkdir()
        (folder / "test_palette.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    for limit in (2, 3, 12):
        found = pt.related_test_files(str(root), ["lib/paint/palette.py"], limit=limit, observed=["tests/test_export.py"])
        assert len(found) == limit
        assert found[0] == "tests/test_export.py" and found[1] == "lib/paint/tests/test_palette.py", (limit, found)
    # an edited test file comes before everything
    found = pt.related_test_files(str(root), ["lib/paint/palette.py", "tests/area07/test_palette.py"], limit=2,
                                  observed=["tests/test_export.py"])
    assert found == ["tests/area07/test_palette.py", "tests/test_export.py"]
