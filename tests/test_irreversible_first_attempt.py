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


def test_the_dispatcher_hands_the_first_attempt_back_and_dispatches_the_repeat(tmp_path, monkeypatch):
    import asyncio
    import types
    from unittest.mock import AsyncMock

    from src import run_causality, tool_execution as te

    impl = AsyncMock(return_value=("bash: ran", {"output": "", "exit_code": 0}))
    monkeypatch.setattr(te, "_execute_tool_block_impl", impl)
    block = types.SimpleNamespace(tool_type="bash", content="git filter-branch --force --tree-filter 'true' -- --all")

    async def send(run):
        token = run_causality.bind_run("dispatch-session", run)
        try:
            return await te.execute_tool_block(
                block, session_id="dispatch-session", owner="someone", workspace=str(tmp_path),
                security_context=te.NO_TOOL_SECURITY_CONTEXT)
        finally:
            run_causality.reset_run(token)

    _desc, first = asyncio.run(send("request-1"))
    assert first["policy"] == "irreversible_first_attempt" and first["blocked"] and "was not run" in first["error"]
    impl.assert_not_awaited()
    asyncio.run(send("request-1"))
    assert impl.await_count == 1                 # the same command sent again in that request is dispatched
    _desc, later = asyncio.run(send("request-2"))
    assert later.get("policy") == "irreversible_first_attempt" and impl.await_count == 1   # another request starts over


def test_the_note_about_a_missing_module_starts_no_process(monkeypatch, tmp_path):
    import subprocess

    from src import missing_dependency_hint, project_interpreter

    env = tmp_path / "envs" / "work"
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "python").write_text("")
    site = env / "lib" / "python3.11" / "site-packages" / "requests"
    site.mkdir(parents=True)
    (site / "__init__.py").write_text("")
    monkeypatch.setattr(project_interpreter, "candidates", lambda folders=(): [str(env / "bin" / "python")])

    def forbidden(*a, **k):
        raise AssertionError("the note started a process")
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    note = missing_dependency_hint.hint(
        "bash", {"command": "python app.py"},
        {"output": "Traceback (most recent call last):\nModuleNotFoundError: No module named 'requests'\n", "exit_code": 1})
    assert note and str(env / "bin" / "python") in note and "among its files" in note
