"""A file a command changed without the ledger seeing an edit still counts as
the request's change for the closing checks: once per state, and never a file
that already differed when the request began."""
import os
import subprocess

from src import run_footprint
from src.agent_harness import TurnLedger


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _repo(tmp_path):
    root = tmp_path / "shop"
    root.mkdir()
    (root / "cart.py").write_text("def total(items):\n    return sum(items)\n", encoding="utf-8")
    (root / "notes.txt").write_text("to do\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "start")
    return root


def test_counted_once_per_state_and_never_for_recorded_or_earlier_work(tmp_path):
    root = _repo(tmp_path)
    (root / "notes.txt").write_text("to do\nmine, from before\n", encoding="utf-8")       # dirty before the request
    run_footprint.remember("k-unrecorded", str(root))
    ledger = TurnLedger(str(root))
    ledger.record("bash", "python tools/rewrite.py", {"output": "done", "exit_code": 0}, 1)
    assert ledger.mutations == [] and not ledger.tests_need_run()

    own = run_footprint.own_changes("k-unrecorded", str(root))
    assert own is not None and own[0] == []                     # nothing of the request's yet: the note is not its
    assert ledger.note_unrecorded_changes(own[0], 1) == [] and not ledger.tests_need_run()

    (root / "cart.py").write_text("def total(items):\n    return sum(items) or 0\n", encoding="utf-8")  # the script's doing
    own = run_footprint.own_changes("k-unrecorded", str(root))
    assert own[0] == ["cart.py"] and "notes.txt" in own[1]
    epoch = ledger.mutation_epoch
    assert ledger.note_unrecorded_changes(own[0], 2) == ["cart.py"]
    assert ledger.mutated_paths() == ["cart.py"] and ledger.tests_need_run() and ledger.mutation_epoch == epoch + 1

    # asked again with nothing changed since: counted already
    assert ledger.note_unrecorded_changes(own[0], 3) == [] and ledger.mutation_epoch == epoch + 1
    # the same file changed again by another unseen command: a new state
    (root / "cart.py").write_text("def total(items):\n    return sum(items) or 0.0\n", encoding="utf-8")
    os.utime(root / "cart.py", ns=(1, 2_000_000_000_000_000_000))
    assert ledger.note_unrecorded_changes(own[0], 4) == ["cart.py"] and ledger.mutation_epoch == epoch + 2


def test_a_recorded_edit_already_accounts_for_its_file(tmp_path):
    root = _repo(tmp_path)
    run_footprint.remember("k-recorded", str(root))
    ledger = TurnLedger(str(root))
    (root / "cart.py").write_text("def total(items):\n    return 0\n", encoding="utf-8")
    ledger.record("edit_file", '{"path": "cart.py", "old_string": "sum(items)", "new_string": "0"}',
                  {"output": "Edited cart.py", "exit_code": 0}, 1)
    epoch = ledger.mutation_epoch
    own = run_footprint.own_changes("k-recorded", str(root))
    assert own[0] == ["cart.py"]
    assert ledger.note_unrecorded_changes(own[0], 2) == [] and ledger.mutation_epoch == epoch


def test_a_pass_on_an_earlier_state_does_not_speak_for_a_later_unseen_change(tmp_path):
    root = _repo(tmp_path)
    run_footprint.remember("k-later", str(root))
    ledger = TurnLedger(str(root))
    (root / "cart.py").write_text("def total(items):\n    return sum(items) or 0\n", encoding="utf-8")
    ledger.record("edit_file", '{"path": "cart.py", "old_string": "sum(items)", "new_string": "sum(items) or 0"}',
                  {"output": "Edited cart.py", "exit_code": 0}, 1)
    own = run_footprint.own_changes("k-later", str(root))[0]
    assert ledger.note_unrecorded_changes(own, 1) == []                    # the recorded edit accounts for it
    ledger.record_tests({"ran": True, "ok": True, "summary": "2 passed"}, ledger.mutation_epoch)
    assert not ledger.tests_need_run() and ledger.tests["ok"] is True

    # a script the ledger did not read as an edit changes the same file again
    (root / "cart.py").write_text("def total(items):\n    return sum(items) or None\n", encoding="utf-8")
    os.utime(root / "cart.py", ns=(1, 1_900_000_000_000_000_000))
    ledger.record("bash", "python tools/rewrite.py", {"output": "done", "exit_code": 0}, 2)
    assert ledger.note_unrecorded_changes(own, 2) == ["cart.py"]
    assert ledger.tests_need_run() and ledger.tests is None                 # the earlier pass is no longer current
    epoch = ledger.mutation_epoch
    assert ledger.note_unrecorded_changes(own, 3) == [] and ledger.mutation_epoch == epoch     # once

    # a recorded edit after that asks for the checks itself: nothing is added on top
    (root / "cart.py").write_text("def total(items):\n    return sum(items)\n# back\n", encoding="utf-8")
    os.utime(root / "cart.py", ns=(1, 1_950_000_000_000_000_000))
    ledger.record("edit_file", '{"path": "cart.py", "old_string": " or None", "new_string": ""}',
                  {"output": "Edited cart.py", "exit_code": 0}, 4)
    epoch = ledger.mutation_epoch
    assert ledger.note_unrecorded_changes(own, 4) == [] and ledger.mutation_epoch == epoch


def test_a_file_that_went_back_is_looked_at_again_and_one_that_was_committed_is_not_counted(tmp_path):
    root = _repo(tmp_path)
    run_footprint.remember("k-back", str(root))
    ledger = TurnLedger(str(root))
    ledger.record("bash", "python tools/rewrite.py", {"output": "done", "exit_code": 0}, 1)
    original = (root / "cart.py").read_text(encoding="utf-8")
    (root / "cart.py").write_text(original + "# a\n", encoding="utf-8")
    (root / "notes.txt").write_text("to do\nmore\n", encoding="utf-8")
    own = run_footprint.own_changes("k-back", str(root))[0]
    assert sorted(ledger.note_unrecorded_changes(own, 1)) == ["cart.py", "notes.txt"]
    ledger.record_tests({"ran": True, "ok": True, "summary": "2 passed"}, ledger.mutation_epoch)
    assert not ledger.tests_need_run()

    # one of the two goes back to what it was: it leaves the set, in another state than the one that passed
    (root / "cart.py").write_text(original, encoding="utf-8")
    os.utime(root / "cart.py", ns=(1, 1_800_000_000_000_000_000))
    own = run_footprint.own_changes("k-back", str(root))[0]
    assert own == ["notes.txt"]
    assert ledger.note_unrecorded_changes(own, 2) == ["cart.py"]
    assert ledger.tests_need_run() and ledger.tests is None
    ledger.record_tests({"ran": True, "ok": True, "summary": "2 passed"}, ledger.mutation_epoch)

    # the other is committed as it is: it leaves the set with its content untouched, and nothing is counted
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-am", "keep")
    own = run_footprint.own_changes("k-back", str(root))[0]
    assert own == []
    epoch = ledger.mutation_epoch
    assert ledger.note_unrecorded_changes(own, 3) == [] and ledger.mutation_epoch == epoch
    assert not ledger.tests_need_run()


def test_the_state_is_the_content_not_its_size_and_date(tmp_path):
    root = _repo(tmp_path)
    run_footprint.remember("k-content", str(root))
    ledger = TurnLedger(str(root))
    ledger.record("bash", "python tools/rewrite.py", {"output": "done", "exit_code": 0}, 1)
    (root / "cart.py").write_text("def total(items):\n    return sum(items) + 1\n", encoding="utf-8")
    os.utime(root / "cart.py", ns=(1, 1_700_000_000_000_000_000))
    own = run_footprint.own_changes("k-content", str(root))[0]
    assert ledger.note_unrecorded_changes(own, 1) == ["cart.py"]
    epoch = ledger.mutation_epoch
    # another content of the same length, with the same date: a different state
    (root / "cart.py").write_text("def total(items):\n    return sum(items) + 2\n", encoding="utf-8")
    os.utime(root / "cart.py", ns=(1, 1_700_000_000_000_000_000))
    assert ledger.note_unrecorded_changes(own, 2) == ["cart.py"] and ledger.mutation_epoch == epoch + 1
    # the same content with another date: the same state
    os.utime(root / "cart.py", ns=(1, 1_750_000_000_000_000_000))
    assert ledger.note_unrecorded_changes(own, 3) == [] and ledger.mutation_epoch == epoch + 1
