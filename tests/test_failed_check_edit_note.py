"""An existing check edited after it failed gets one note in the edit's own result."""
import src.agent_loop as al
from src import run_footprint
from src.suite_outcome import observe


class _Ledger:
    def __init__(self):
        self.test_runs = {}
        self.notes = []


def _failed(ledger, module="pkg.test_loader"):
    out = f"FAIL: test_a ({module}.T)\nFAILED (failures=1)"
    observe(ledger.test_runs, f"python runtests.py {module}", {"output": out, "exit_code": 1}, 2)


PATCH = "*** Begin Patch\n*** Update File: tests/pkg/test_loader.py\n@@\n-    assert x == 1\n+    assert x == 2\n*** End Patch"
ADDS = "*** Begin Patch\n*** Update File: tests/pkg/test_loader.py\n@@\n+    assert y == 2\n*** End Patch"
EVENT = {"ok": True, "kind": "mutation", "paths": ["tests/pkg/test_loader.py"]}


def _start(tmp_path, key, with_file=True):
    (tmp_path / "tests" / "pkg").mkdir(parents=True)
    if with_file:
        (tmp_path / "tests" / "pkg" / "test_loader.py").write_text("x = 1\n", encoding="utf-8")
    run_footprint.remember(key, str(tmp_path))


def test_the_note_comes_once_with_the_edit_that_changes_the_failed_check(tmp_path):
    _start(tmp_path, "fc-1")
    ledger = _Ledger()
    _failed(ledger)
    note = al._failed_check_edit_note(ledger, EVENT, "apply_patch", PATCH, "fc-1")
    assert "`tests/pkg/test_loader.py` holds a check that failed" in note
    assert al._failed_check_edit_note(ledger, EVENT, "apply_patch", PATCH, "fc-1") == ""     # once per file


def test_no_note_for_additions_new_files_other_files_failed_edits_or_no_failure(tmp_path):
    _start(tmp_path, "fc-2")
    ledger = _Ledger()
    _failed(ledger)
    assert al._failed_check_edit_note(ledger, EVENT, "apply_patch", ADDS, "fc-2") == ""       # it only adds
    assert al._failed_check_edit_note(ledger, dict(EVENT, ok=False), "apply_patch", PATCH, "fc-2") == ""
    assert al._failed_check_edit_note(ledger, dict(EVENT, kind="read"), "apply_patch", PATCH, "fc-2") == ""
    other = dict(EVENT, paths=["pkg/loader.py"])
    assert al._failed_check_edit_note(ledger, other, "apply_patch", PATCH, "fc-2") == ""      # not a check
    assert al._failed_check_edit_note(ledger, EVENT, "apply_patch", PATCH, "fc-unknown") == ""  # start not known
    assert al._failed_check_edit_note(_Ledger(), EVENT, "apply_patch", PATCH, "fc-2") == ""   # nothing failed


def test_a_check_written_during_the_request_is_the_requests_own(tmp_path):
    _start(tmp_path, "fc-3", with_file=False)
    ledger = _Ledger()
    _failed(ledger)
    assert al._failed_check_edit_note(ledger, EVENT, "write_file", "{}", "fc-3") == ""


def test_a_command_that_only_names_the_check_is_not_an_edit_of_it(tmp_path):
    _start(tmp_path, "fc-4")
    ledger = _Ledger()
    _failed(ledger)
    shell = dict(EVENT)          # the ledger read a path out of a compound command that wrote something else
    assert al._failed_check_edit_note(ledger, shell, "bash", "pytest tests/pkg/test_loader.py > report.txt", "fc-4") == ""
    assert ledger.notes == []    # and the one note for that file is still to be given
    assert al._failed_check_edit_note(ledger, EVENT, "apply_patch", PATCH, "fc-4")


def test_correcting_a_check_the_request_just_added_does_not_use_the_note_up(tmp_path):
    import subprocess

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       check=True, capture_output=True)
    (tmp_path / "tests" / "pkg").mkdir(parents=True)
    check = tmp_path / "tests" / "pkg" / "test_loader.py"
    check.write_text("def test_a():\n    assert x == 1\n", encoding="utf-8")
    git("init", "-q"); git("add", "-A"); git("commit", "-q", "-m", "base")
    run_footprint.remember("fc-5", str(tmp_path))
    ledger = _Ledger()
    _failed(ledger)
    # the request adds a check to the file, then corrects the line it added
    check.write_text("def test_a():\n    assert x == 1\n\n\ndef test_b():\n    assert y == 3\n", encoding="utf-8")
    assert al._failed_check_edit_note(ledger, EVENT, "edit_file", "{}", "fc-5", str(tmp_path)) == ""
    assert ledger.notes == []
    # then it changes what the check that was there before expects
    check.write_text("def test_a():\n    assert x == 2\n\n\ndef test_b():\n    assert y == 3\n", encoding="utf-8")
    assert "holds a check that failed" in al._failed_check_edit_note(ledger, EVENT, "edit_file", "{}", "fc-5", str(tmp_path))


def test_an_earlier_line_changed_before_the_failure_does_not_spend_the_note_on_a_later_correction(tmp_path):
    import subprocess

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       check=True, capture_output=True)
    (tmp_path / "tests" / "pkg").mkdir(parents=True)
    check = tmp_path / "tests" / "pkg" / "test_loader.py"
    base = "def test_a():\n    assert x == 1\n\n\ndef test_c():\n    assert z == 5\n"
    check.write_text(base, encoding="utf-8")
    git("init", "-q"); git("add", "-A"); git("commit", "-q", "-m", "base")
    run_footprint.remember("fc-6", str(tmp_path))
    ledger = _Ledger()
    root = str(tmp_path)
    # before anything failed, the request changes one earlier expectation and adds a check
    check.write_text(base.replace("z == 5", "z == 6") + "\n\ndef test_b():\n    assert y == 3\n", encoding="utf-8")
    assert al._failed_check_edit_note(ledger, EVENT, "edit_file", "{}", "fc-6", root) == ""
    _failed(ledger)
    # it corrects the check it added: no earlier line is touched by this edit
    check.write_text(check.read_text(encoding="utf-8").replace("y == 3", "y == 4"), encoding="utf-8")
    assert al._failed_check_edit_note(ledger, EVENT, "edit_file", "{}", "fc-6", root) == ""
    assert ledger.notes == []
    # then it changes another expectation that was there before
    check.write_text(check.read_text(encoding="utf-8").replace("x == 1", "x == 2"), encoding="utf-8")
    assert "holds a check that failed" in al._failed_check_edit_note(ledger, EVENT, "edit_file", "{}", "fc-6", root)
