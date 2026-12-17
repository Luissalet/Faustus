"""Something that was in a shared temporary folder before the request began is not the run's to remove."""
import os

import pytest

from src import shared_temp as st, tool_capabilities as tc


@pytest.fixture
def shared(tmp_path, monkeypatch):
    root = tmp_path / "shared-tmp"
    root.mkdir()
    (root / "theirs").mkdir()
    (root / "theirs" / "data.bin").write_text("x")
    (root / "report.txt").write_text("theirs")
    monkeypatch.setattr(st, "roots", lambda: [os.path.realpath(str(root))])
    monkeypatch.setattr(tc, "command_guard_mode", lambda: "observe")
    st._AT_START.clear()
    st._HANDED_BACK.clear()
    st.remember("session-1")
    (root / "mine").mkdir()                 # created after the request began: the run's own
    return root


def test_what_was_there_before_the_request_is_handed_back_once(shared):
    command = f"rm -rf {shared / 'theirs'} && mkdir -p {shared / 'theirs'}"
    note = st.first_attempt("bash", command, session_id="session-1", run_id="run-a")
    assert note and "was not run" in note and "when this request began" in note
    assert str(shared / "theirs") in note and "$TMPDIR" in note
    assert st.first_attempt("bash", command, session_id="session-1", run_id="run-a") is None     # sent again: runs
    assert st.first_attempt("bash", command, session_id="session-1", run_id="run-b")              # another request


def test_overwriting_by_redirection_and_removal_inside_it_count_too(shared):
    assert st.first_attempt("bash", f"python build.py > {shared / 'report.txt'}", session_id="session-1", run_id="r1")
    assert st.first_attempt("bash", f"echo \"a;b\" > {shared / 'report.txt'}", session_id="session-1", run_id="r1b")
    inside = st.first_attempt("bash", f"cd {shared} && rm -r theirs/data.bin", session_id="session-1", run_id="r2")
    assert inside and "(inside `" in inside                                    # says what was there: the entry it lies in
    assert st.first_attempt("python", f"import shutil\nshutil.rmtree('{(shared / 'theirs').as_posix()}')",
                            session_id="session-1", run_id="r3")


@pytest.mark.parametrize("make", [
    lambda root: f"rm -rf {root / 'mine'}",                         # the run made it
    lambda root: f"rm -rf {root / 'never-there'}",                  # nothing by that name
    lambda root: f"python build.py > {root / 'mine' / 'out.txt'}",
    lambda root: f"python build.py >> {root / 'report.txt'}",       # appending does not replace what is there
    lambda root: f"ls -la {root / 'theirs'}",                       # looking
    lambda root: f"rm {root / 'report.txt'}x",                      # another name
    lambda root: "rm -rf $SCRATCH/theirs",                          # built by expansion: not resolved, not held
    lambda root: "rm -rf build dist",                               # relative, in the project
    lambda root: f"echo \"send it > {root / 'report.txt'} later\"",   # a quoted sentence is not a destination
    lambda root: f"python build.py > {root / 'theirs' / 'new.txt'}",   # a new file: nothing there to lose
    lambda root: f"rm -rf {root / 'theirs' / 'not-there'}",            # nothing by that name inside it
    lambda root: f"echo \"a;b > {root / 'report.txt'}\"",              # a separator inside the quotes does not make one
    lambda root: f"echo \"a && b > {root / 'report.txt'}\"",
])
def test_the_runs_own_and_what_is_not_touched_go_through(shared, make):
    assert st.first_attempt("bash", make(shared), session_id="session-1", run_id="run-a") is None


def test_nothing_is_added_where_a_card_asks_or_nothing_was_kept(shared, monkeypatch):
    command = f"rm -rf {shared / 'theirs'}"
    assert st.first_attempt("bash", command, session_id="another-session", run_id="r") is None   # no start state
    monkeypatch.setattr(tc, "command_guard_mode", lambda: "enforce")
    assert st.first_attempt("bash", command, session_id="session-1", run_id="r") is None
    monkeypatch.setattr(tc, "command_guard_mode", lambda: "observe")
    assert st.first_attempt("read_file", command, session_id="session-1", run_id="r") is None     # not a command


def test_the_dispatcher_hands_it_back_without_dispatching_and_runs_the_repeat(shared, tmp_path, monkeypatch):
    import asyncio
    import types
    from unittest.mock import AsyncMock

    from src import run_causality, tool_execution as te

    impl = AsyncMock(return_value=("bash: ran", {"output": "", "exit_code": 0}))
    monkeypatch.setattr(te, "_execute_tool_block_impl", impl)
    block = types.SimpleNamespace(tool_type="bash", content=f"rm -rf {shared / 'theirs'}")

    async def send():
        token = run_causality.bind_run("session-1", "request-1")
        try:
            return await te.execute_tool_block(
                block, session_id="session-1", owner="someone", workspace=str(tmp_path),
                security_context=te.NO_TOOL_SECURITY_CONTEXT)
        finally:
            run_causality.reset_run(token)

    _desc, first = asyncio.run(send())
    assert first["policy"] == "shared_temp_first_attempt" and first["blocked"]
    impl.assert_not_awaited()
    assert (shared / "theirs" / "data.bin").exists()
    asyncio.run(send())
    assert impl.await_count == 1
