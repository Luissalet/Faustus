"""Shell completion and staging tests independent of the host's tmux installation."""
import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.agent_tools import subprocess_tools as st


@pytest.mark.parametrize("rc", [0, 7, 124, 255])
def test_exit_status_survives_eviction_of_start_line(rc):
    body, result = st._output_after_marker(f"last line\nEND:{rc}\n$ ", "START", "END:")
    assert result == rc
    assert "truncated" in body and body.endswith("last line")
    assert "END:" not in body


@pytest.mark.parametrize("line", ["END:", "END:256", "END:0foo", "END:-1", "END:²",
                                  "echo END:0", "previous-END:7", "OTHER:0"])
def test_incomplete_or_unrelated_status_is_not_success(line):
    for prefix in ("", "START\n"):
        body, result = st._output_after_marker(prefix + line, "START", "END:")
        assert result is None and body == line


def test_only_latest_invocation_and_no_prompt():
    capture = "START\nold\nEND:9\nSTART\ncurrent"
    assert st._output_after_marker(capture, "START", "END:") == ("current", None)
    assert st._output_after_marker(capture + "\nEND:0\n$ ", "START", "END:") == ("current", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [asyncio.CancelledError, OSError])
async def test_private_script_removed_even_when_interrupted(monkeypatch, failure):
    monkeypatch.setattr(st, "_ensure_tmux_session", AsyncMock())
    paths = []

    async def interrupted(name, script, timeout, progress_cb, **kwargs):
        path = Path(script)
        paths.append(path)
        assert path.read_bytes() == b"echo status\n"
        if os.name == "posix":
            assert path.stat().st_mode & 0o077 == 0
        raise failure()

    monkeypatch.setattr(st, "_run_tmux_script", interrupted)
    with pytest.raises(failure):
        await st._run_tmux_bash("echo status", session_id="test", cwd=".", env=None, timeout=1)
    assert len(paths) == 1 and not paths[0].exists()


@pytest.mark.asyncio
async def test_silent_command_stops_at_the_idle_limit(monkeypatch):
    sent = []
    monkeypatch.setattr(st, "_tmux_send_line", AsyncMock())
    monkeypatch.setattr(st, "_tmux_capture", AsyncMock(return_value="$ "))

    async def fake_exec(*args, timeout=None):
        sent.append(args)
        return "", "", 0

    monkeypatch.setattr(st, "_run_exec", fake_exec)
    out, err, rc, timed_out = await st._run_tmux_script("s", "/tmp/x.sh", 30, None, idle_timeout=1)
    assert timed_out == "idle" and rc == 124
    assert ("tmux", "send-keys", "-t", "s", "C-c") in sent


@pytest.mark.asyncio
async def test_changing_output_is_not_idle(monkeypatch):
    frames = iter(["START\n1", "START\n1\n2", "START\n1\n2\n3", "START\n1\n2\n3\nEND:0\n$ "])
    monkeypatch.setattr(st, "_tmux_send_line", AsyncMock())

    async def capture(name):
        return next(frames)

    async def fake_exec(*args, timeout=None):
        return "", "", 0

    monkeypatch.setattr(st, "_tmux_capture", capture)
    monkeypatch.setattr(st, "_run_exec", fake_exec)
    monkeypatch.setattr(st.secrets, "token_hex", lambda n: "X")
    monkeypatch.setattr(st, "_output_after_marker",
                        lambda cap, start, end: (cap.split("\nEND:")[0].replace("START\n", ""),
                                                 0 if "END:0" in cap else None))
    out, err, rc, timed_out = await st._run_tmux_script("s", "/tmp/x.sh", 30, None, idle_timeout=5)
    assert timed_out is False and rc == 0 and out.endswith("3")