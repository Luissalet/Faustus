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
