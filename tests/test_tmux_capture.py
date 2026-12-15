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

    async def interrupted(name, script, timeout, progress_cb):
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
