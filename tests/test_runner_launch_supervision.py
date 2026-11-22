import asyncio
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from routes import agent_runner_routes as routes


@pytest.mark.asyncio
async def test_silent_installer_timeout_finishes_and_kills(monkeypatch):
    monkeypatch.setattr(routes, 'LAUNCH_TIMEOUT_S', 0.2)
    start = time.monotonic()
    chunks = [c async for c in routes._launch_stream([sys.executable, '-c', 'import time; time.sleep(60)'], 'unknown-test-runner')]
    assert time.monotonic() - start < 10
    assert any('exceeded its time limit' in c for c in chunks)
    assert chunks[-1].startswith('event: end')


@pytest.mark.asyncio
async def test_output_does_not_reset_installer_hard_timeout(monkeypatch):
    from src.agent_tools import subprocess_tools

    monkeypatch.setattr(routes, 'LAUNCH_TIMEOUT_S', 2.0)
    times = iter([0.0, 0.0, 0.75, 1.5, 2.0])
    monkeypatch.setattr(routes, 'time', SimpleNamespace(monotonic=lambda: next(times)))
    proc = SimpleNamespace(
        returncode=None,
        stdout=SimpleNamespace(readline=AsyncMock(side_effect=[b'one', b'two', asyncio.TimeoutError()])),
        wait=AsyncMock(return_value=1),
    )
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', AsyncMock(return_value=proc))
    wait_for = AsyncMock(wraps=asyncio.wait_for)
    monkeypatch.setattr(asyncio, 'wait_for', wait_for)
    kill_tree = Mock()
    monkeypatch.setattr(subprocess_tools, '_kill_tree', kill_tree)

    chunks = [c async for c in routes._launch_stream(['fake-runner'], 'unknown-test-runner')]
    assert [call.kwargs["timeout"] for call in wait_for.call_args_list[:3]] == [2.0, 1.25, 0.5]
    assert sum('"event": "output"' in c for c in chunks) == 2
    assert any('exceeded its time limit' in c for c in chunks)
    kill_tree.assert_called_once_with(proc)


@pytest.mark.asyncio
async def test_cancel_during_installer_spawn_reaps(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    processes = []
    original = asyncio.create_subprocess_exec
    async def delayed(*args, **kwargs):
        proc = await original(*args, **kwargs)
        processes.append(proc)
        started.set()
        await release.wait()
        return proc
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', delayed)
    async def collect():
        return [c async for c in routes._launch_stream([sys.executable, '-c', 'import time; time.sleep(60)'], 'unknown-test-runner')]
    task = asyncio.create_task(collect())
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert processes[0].returncode is not None
