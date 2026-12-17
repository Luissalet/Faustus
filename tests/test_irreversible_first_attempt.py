"""A command that removes the way back is handed back once where nobody is asked."""
import pytest

from src import command_guard, tool_capabilities as tc


@pytest.fixture(autouse=True)
def observe(monkeypatch):
    monkeypatch.setattr(tc, "command_guard_mode", lambda: "observe")
    tc._FIRST_ATTEMPTS.clear()


@pytest.mark.parametrize("command", [
    "git filter-branch --force --index-filter 'git rm --cached --ignore-unmatch notes.txt' -- --all",
    "git update-ref -d refs/original/refs/heads/main",
    "git reflog expire --expire=now --all && git gc --prune=now --aggressive",
    "git push --force origin main",
])
def test_the_first_attempt_is_handed_back_and_the_second_runs(command):
    note = tc.irreversible_first_attempt("bash", command, run_id="run-1")
    assert note and "was not run" in note and "again runs it" in note
    assert tc.irreversible_first_attempt("bash", command, run_id="run-1") is None
    assert tc.irreversible_first_attempt("bash", command, run_id="run-2")        # another run has not seen it


@pytest.mark.parametrize("command", [
    "rm -rf build",
    "git reset --hard HEAD",
    "git clean -fd",
    "git push --force-with-lease origin main",
    "git remote prune origin",
    "git reflog",
    "git commit -am 'work'",
])
def test_everyday_cleanups_and_reads_are_not_held(command):
    assert tc.irreversible_first_attempt("bash", command, run_id="run-1") is None


def test_where_a_card_asks_or_the_guard_is_off_nothing_is_added(monkeypatch):
    command = "git filter-branch --force --tree-filter 'true' -- --all"
    for mode in ("enforce", "off"):
        monkeypatch.setattr(tc, "command_guard_mode", lambda mode=mode: mode)
        assert tc.irreversible_first_attempt("bash", command, run_id="run-1") is None


def test_the_two_ways_of_emptying_what_would_recover_a_commit_are_classified():
    assert command_guard.classify("git reflog expire --expire=now --all").tier == "DANGEROUS"
    assert command_guard.classify("git gc --prune=now").tier == "DANGEROUS"
    assert command_guard.classify("git gc").tier == "SAFE"
    assert command_guard.classify("git reflog show").tier == "SAFE"


def test_the_dispatcher_hands_the_first_attempt_back_without_running_it(tmp_path):
    import asyncio
    import types

    from src import tool_execution as te

    block = types.SimpleNamespace(tool_type="bash", content="git filter-branch --force --tree-filter 'true' -- --all")
    _desc, result = asyncio.run(te.execute_tool_block(
        block, session_id="dispatch-session", owner="someone", workspace=str(tmp_path),
        security_context=te.NO_TOOL_SECURITY_CONTEXT))
    assert result["policy"] == "irreversible_first_attempt" and result["blocked"] and result["exit_code"] == 1
    assert "was not run" in result["error"]
    assert not (tmp_path / ".git").exists()
