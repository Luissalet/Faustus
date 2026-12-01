"""A connect that is abandoned half-way never leaves a transport owner behind."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import mcp.client.stdio as mcp_stdio
from mcp.types import Tool

from src import mcp_manager as mm


async def test_cancel_during_paginated_discovery_closes_stdio_owner(monkeypatch):
    events = []
    second_page = asyncio.Event()

    @asynccontextmanager
    async def fake_stdio(params, errlog=None):
        events.append("open")
        try:
            yield ("r", "w")
        finally:
            events.append("closed")

    class Session:
        async def initialize(self):
            return SimpleNamespace(serverInfo=SimpleNamespace(version="1"))

        async def list_tools(self, cursor=None):
            if cursor:
                second_page.set()
                await asyncio.Event().wait()  # the second page never arrives
            return SimpleNamespace(tools=[Tool(name="first", inputSchema={})], nextCursor="2")

    @asynccontextmanager
    async def fake_session(*a, **k):
        yield Session()

    monkeypatch.setattr(mcp_stdio, "stdio_client", fake_stdio)
    monkeypatch.setattr(mm, "_open_client_session", fake_session)
    monkeypatch.setattr(mm, "open_stderr_log", lambda server_id: None)
    manager = mm.McpManager()
    connect = asyncio.create_task(manager._connect_stdio("fixture", "Fixture", "fixture-cmd", [], {}))
    await asyncio.wait_for(second_page.wait(), 5)
    connect.cancel()
    try:
        await connect
    except asyncio.CancelledError:
        pass
    for _ in range(50):
        if "closed" in events:
            break
        await asyncio.sleep(0.02)
    assert events == ["open", "closed"]
    assert "fixture" not in manager._owner_tasks
    assert "fixture" not in manager._sessions


async def test_disconnect_all_reaches_connections_still_initializing():
    manager = mm.McpManager()
    close_event = asyncio.Event()

    async def owner():
        await close_event.wait()

    owner_task = asyncio.create_task(owner())
    pending = asyncio.create_task(asyncio.Event().wait())
    manager._owner_tasks["remote"] = (owner_task, close_event)
    manager._connect_tasks["remote"] = pending
    await manager.disconnect_all()
    await asyncio.sleep(0)
    assert close_event.is_set()
    assert owner_task.done()
    assert pending.cancelled() or pending.done()
    assert "remote" not in manager._owner_tasks and "remote" not in manager._connect_tasks


async def test_late_list_changed_refresh_does_not_overwrite_new_session(monkeypatch):
    from src import mcp_tool_cache
    manager = mm.McpManager()
    release = asyncio.Event()
    asked = asyncio.Event()

    class OldSession:
        async def list_tools(self, cursor=None):
            asked.set()
            await release.wait()
            return SimpleNamespace(tools=[Tool(name="old_tool", inputSchema={})], nextCursor=None)

    old = OldSession()
    manager._sessions["swap"] = old
    manager._connections["swap"] = {"status": "connected", "transport": "stdio"}
    refresh = asyncio.create_task(manager._refresh_tools_after_change("swap"))
    await asyncio.wait_for(asked.wait(), 5)
    # The connection is replaced while the old tools/list is in flight.
    new_tools = [{"name": "new_tool", "description": "", "input_schema": {}, "annotations": None, "x-timeout-s": None}]
    manager._sessions["swap"] = object()
    manager._tools["swap"] = new_tools
    mcp_tool_cache.put("swap", "new-key", new_tools)
    release.set()
    await refresh
    assert [t["name"] for t in manager._tools["swap"]] == ["new_tool"]
    assert mcp_tool_cache.get("swap")["version_key"] == "new-key"
