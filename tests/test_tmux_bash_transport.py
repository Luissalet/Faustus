"""The tmux Bash transport: one typed line per command, the command sourced from a file.

Live, 15-12-2026: commands typed line by line let a child that reads or drains
the terminal swallow the end-marker lines, and the tool waited its full
timeout (an hour) with the work done. These run against a real tmux server and
are skipped where there is none (Windows, CI without tmux).
"""
import asyncio
import shutil
import sys
import time
import uuid

import pytest

pytestmark = pytest.mark.skipif(sys.platform.startswith("win") or not shutil.which("tmux"),
                                reason="needs a real tmux server")

from src.agent_tools import subprocess_tools as st  # noqa: E402


def _run(content, session, tmp_path, timeout=30):
    return asyncio.run(st._run_tmux_bash(content, session_id=session, cwd=str(tmp_path), env=None, timeout=timeout))


@pytest.fixture
def session():
    name = "t" + uuid.uuid4().hex[:8]
    yield name
    asyncio.run(st._run_exec("tmux", "kill-session", "-t", st._tmux_session_name(name), timeout=5))


def test_a_child_reading_stdin_does_not_eat_the_end_marker(session, tmp_path, monkeypatch):
    monkeypatch.setenv("FAUSTUS_BASH_STDIN_NULL", "1")
    started = time.time()
    out, _, rc, timed_out = _run("cat; read a; read b; echo done-$?; (exit 7)", session, tmp_path, timeout=20)
    assert not timed_out and rc == 7 and "done-1" in out
    assert time.time() - started < 15


def test_exit_status_survives_output_larger_than_capture(session, tmp_path):
    count = st.TMUX_CAPTURE_LINES * 2
    command = f"for ((i=0;i<{count};i++)); do echo line-$i; done; (exit 7)"
    out, _, rc, timed_out = _run(command, session, tmp_path, timeout=15)
    assert not timed_out and rc == 7
    assert "truncated" in out and out.endswith(f"line-{count - 1}")
    assert "__ODYSSEUS_CMD_" not in out


def test_state_persists_and_heredocs_work(session, tmp_path):
    _run(f"cd {tmp_path} && mkdir -p sub && cd sub && export ODY_X=42", session, tmp_path)
    out, _, rc, _ = _run("pwd; echo $ODY_X; cat <<'EOF'\nline one\n  line two\nEOF", session, tmp_path)
    assert rc == 0 and out.splitlines()[0].endswith("/sub") and "42" in out and "  line two" in out


def test_a_command_that_does_not_parse_is_not_run(session, tmp_path):
    started = time.time()
    out, _, rc, timed_out = _run('echo "unterminated', session, tmp_path, timeout=20)
    assert rc == 2 and not timed_out and "does not parse" in out
    assert time.time() - started < 10
    out, _, rc, _ = _run("echo still-alive", session, tmp_path)
    assert rc == 0 and "still-alive" in out
