"""The built-in browser on a machine without Chrome installed: the Chromium Playwright
has already downloaded is enough. And a connector saved on Windows is not started elsewhere."""
import os
import stat

import pytest

from src import builtin_mcp, mcp_manager

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX layout")


def _program(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


@pytest.fixture
def bare(tmp_path, monkeypatch):
    """A home of its own and an empty PATH."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    for name in ("PLAYWRIGHT_BROWSERS_PATH", "ODYSSEUS_BROWSER_EXECUTABLE"):
        monkeypatch.delenv(name, raising=False)
    real = os.path.isfile
    monkeypatch.setattr(os.path, "isfile", lambda path: str(path).startswith(str(tmp_path)) and real(path))
    return tmp_path


def test_the_newest_chromium_already_here_is_used(bare):
    cache = bare / ".cache" / "ms-playwright"
    _program(cache / "chromium-998" / "chrome-linux" / "chrome")
    newest = _program(cache / "chromium-1248" / "chrome-linux-arm64" / "chrome")
    (cache / "chromium_headless_shell-1300" / "chrome-linux").mkdir(parents=True)
    assert builtin_mcp._find_browser_executable() == newest


async def test_a_connector_saved_on_windows_is_not_started_elsewhere(monkeypatch, caplog):
    pytest.importorskip("mcp")
    manager = mcp_manager.McpManager()
    monkeypatch.setattr(mcp_manager, "open_stderr_log", lambda *_: pytest.fail("it was started"))
    with caplog.at_level("INFO"):
        ok = await manager._connect_stdio("qa1", "Test desk", r"C:\tools\python.exe", [r"E:\desk\server.py"], {})
    state = manager.get_server_status("qa1")
    assert ok is False and state["status"] == "disconnected" and state["reason"] == "other_system"
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]
