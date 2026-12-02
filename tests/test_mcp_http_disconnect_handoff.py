"""An old HTTP disconnect that finishes late must not remove a newer connection
for the same server id. Network and sessions are synthetic."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import mcp.client.streamable_http

from src import connector_skills, mcp_manager, mcp_oauth

SERVER = "synthetic_handoff"
OLD = "http://127.0.0.1:1/old"
NEW = "http://127.0.0.1:1/new"


async def _scenario():
    before_initialize = asyncio.Event()
    closing_transport = asyncio.Event()
    release_transport = asyncio.Event()
    provider = SimpleNamespace(context=SimpleNamespace(current_tokens=None))

    class Session:
        def __init__(self, url):
            self.url = url

        async def initialize(self):
            if self.url == OLD:
                before_initialize.set()
                await asyncio.Future()
            return SimpleNamespace(serverInfo=SimpleNamespace(version="1"))

        async def list_tools(self, cursor=None):
            return SimpleNamespace(tools=[SimpleNamespace(
                name="sample", description="", inputSchema={"type": "object"},
            )], nextCursor=None)

        async def call_tool(self, name, arguments, **options):
            return SimpleNamespace(
                content=[SimpleNamespace(text="replacement answered")], isError=False,
            )

    @asynccontextmanager
    async def transport(url, **kwargs):
        try:
            yield url, None
        finally:
            if url == OLD:
                closing_transport.set()
                await release_transport.wait()

    @asynccontextmanager
    async def session(client, read, write, *args, **kwargs):
        yield Session(read)

    with (
        patch.object(mcp.client.streamable_http, "streamablehttp_client", transport),
        patch.object(mcp_manager, "_open_client_session", session),
        patch.object(mcp_manager, "_MCP_CLOSE_TIMEOUT_S", 30),
        patch.object(mcp_oauth, "build_provider", return_value=provider),
        patch.object(connector_skills, "schedule"),
    ):
        manager = mcp_manager.McpManager()
        pending = asyncio.create_task(manager.connect_server(SERVER, "Old", "http", url=OLD))
        disconnect = None
        try:
            await asyncio.wait_for(before_initialize.wait(), 20)
            disconnect = asyncio.create_task(manager.disconnect_server(SERVER))
            await asyncio.wait_for(closing_transport.wait(), 20)
            assert await manager.connect_server(SERVER, "Replacement", "http", url=NEW)
            tool = f"mcp__{SERVER}__sample"
            before = await manager.call_tool(tool, {})
            release_transport.set()
            await asyncio.gather(disconnect, pending, return_exceptions=True)
            after = await manager.call_tool(tool, {})
            return before, after, SERVER in manager._sessions, SERVER in manager._owner_tasks
        finally:
            release_transport.set()
            await asyncio.gather(*[t for t in (pending, disconnect) if t], return_exceptions=True)
            await manager.disconnect_server(SERVER)


def test_late_old_disconnect_keeps_the_replacement_connection():
    before, after, has_session, has_owner = asyncio.run(_scenario())
    assert "replacement answered" in repr(before)
    assert has_owner
    assert has_session
    assert "replacement answered" in repr(after), after
