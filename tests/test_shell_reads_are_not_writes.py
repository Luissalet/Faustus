"""A command that only looks is not recorded as having changed what it looked at."""
import pytest

from src.agent_harness import TurnLedger, shell_command_looks_mutating


@pytest.mark.parametrize("command,mutating", [
    ("git stash list", False),
    ("git stash show -p stash@{0}", False),
    ("sed -n '1,40p' pkg/tests/test_palette.py; git stash list", False),
    ("git stash", True),
    ("git stash push -m wip", True),
    ("git stash pop", True),
    ("git stash drop", True),
])
def test_listing_or_showing_a_stash_is_a_read(command, mutating):
    assert shell_command_looks_mutating(command) is mutating


def test_a_file_read_beside_a_stash_listing_is_not_a_changed_file(tmp_path):
    ledger = TurnLedger(str(tmp_path))
    ledger.record("bash", "sed -n '1,40p' pkg/tests/test_palette.py; git stash list", {"output": "", "exit_code": 0})
    assert ledger.mutated_paths() == []


@pytest.mark.parametrize("command,changed,untouched", [
    ("rm -rf .pytest_cache && python -m pytest pkg/tests/test_palette.py -q", [], ["pkg/tests/test_palette.py"]),
    ("cat pkg/notes.txt; touch pkg/done.txt", ["pkg/done.txt"], ["pkg/notes.txt"]),
    ("cd pkg && sed -i s/a/b/ mod.py", ["mod.py"], []),
    ("sed -i s/a/b/ pkg/mod.py", ["pkg/mod.py"], []),
    ("cat pkg/a.txt > pkg/b.txt", ["pkg/a.txt", "pkg/b.txt"], []),      # one part: all that is known is the whole of it
    ("cat pkg/a.txt; sed -i 's/a/b/;s/c/d/' pkg/b.py", ["pkg/b.py"], ["pkg/a.txt"]),   # the `;` inside the quotes is the program
    ("cat pkg/a.txt && sed -i \"s/x && y/z/\" pkg/b.py", ["pkg/b.py"], ["pkg/a.txt"]),
])
def test_only_the_parts_that_change_something_name_what_changed(tmp_path, command, changed, untouched):
    ledger = TurnLedger(str(tmp_path))
    ledger.record("bash", command, {"output": "", "exit_code": 0})
    recorded = ledger.mutated_paths()
    for path in changed:
        assert path in recorded, recorded
    for path in untouched:
        assert path not in recorded, recorded


def test_a_chain_is_cut_only_outside_quotes():
    from src.agent_harness import split_shell_parts
    assert split_shell_parts("a; b && c || d\ne") == ["a", " b ", " c ", " d", "e"]
    assert split_shell_parts("echo 'a;b' ; echo \"c && d\"") == ["echo 'a;b' ", " echo \"c && d\""]
    assert split_shell_parts("echo a\\;b; c") == ["echo a\\;b", " c"]
    assert split_shell_parts("a | b; c") == ["a | b", " c"] and split_shell_parts("a | b; c", pipes=True) == ["a ", " b", " c"]
    assert split_shell_parts("echo 'unclosed; rm x") is None
