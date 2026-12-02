import asyncio
import io
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import connector_relay, connector_skills, mcp_manager as impl, mcp_tool_cache


SERVER = "audit_connector"
URL = "http://127.0.0.1:59761/mcp"


def page(*names, cursor=None):
    return SimpleNamespace(
        tools=[SimpleNamespace(name=name, description="", inputSchema={"type": "object"})
               for name in names],
        nextCursor=cursor,
    )


class SyntheticSession:
    def __init__(self, names=()):
        self.names = names
        self.calls = []

    async def initialize(self):
        return SimpleNamespace(serverInfo=SimpleNamespace(version="1"))

    async def list_tools(self, cursor=None):
        return page(*self.names)

    async def call_tool(self, name, arguments, **options):
        self.calls.append(name)
        return SimpleNamespace(content=[SimpleNamespace(text="synthetic result")], isError=False)


@pytest.fixture
def manager(monkeypatch):
    from src import mcp_path_heal

    monkeypatch.setattr(impl, "_quarantined_for_security", lambda *args: False)
    monkeypatch.setattr(impl.safe_mode, "record_mcp_connection", lambda *args: None)
    monkeypatch.setattr(impl.browser_lanes, "release_all", lambda: None)
    monkeypatch.setattr(connector_relay, "for_server", AsyncMock(return_value=None))
    monkeypatch.setattr(connector_skills, "schedule", lambda *args: None)
    monkeypatch.setattr(connector_skills, "drop", lambda *args: None)
    monkeypatch.setattr(mcp_path_heal, "heal", lambda command, args: (command, args, []))
    mcp_tool_cache.clear()
    yield impl.McpManager()
    mcp_tool_cache.clear()


def configured(transport):
    return SimpleNamespace(id=SERVER, name="Audit", transport=transport,
                           command=sys.executable, args="[]", env="{}",
                           url=URL, inherit_env=False, is_enabled=True)


def test_stdio_pagination_timeout_retires_owner(manager, monkeypatch):
    import mcp.client.stdio

    async def scenario():
        active = asyncio.Event()
        transport_closed = asyncio.Event()
        stderr = io.StringIO()

        class PagedSession(SyntheticSession):
            async def list_tools(self, cursor=None):
                if cursor is None:
                    return page("inspect_example", cursor="next")
                active.set()
                await asyncio.Event().wait()

        @asynccontextmanager
        async def fake_transport(*args, **kwargs):
            try:
                yield None, None
            finally:
                transport_closed.set()

        @asynccontextmanager
        async def fake_session(*args, **kwargs):
            yield PagedSession()

        monkeypatch.setattr(mcp.client.stdio, "stdio_client", fake_transport)
        monkeypatch.setattr(impl, "_open_client_session", fake_session)
        monkeypatch.setattr(impl, "open_stderr_log", lambda _: stderr)

        try:
            await manager._connect_with_timeout(configured("stdio"), timeout=0.25)
            assert active.is_set(), "The timeout must occur on page two"
            assert manager.get_server_status(SERVER)["status"] == "timeout"
            await manager.disconnect_all()
            leaked = [task.get_name() for task in asyncio.all_tasks()
                      if task.get_name() == f"mcp-stdio-{SERVER}"]
            assert (transport_closed.is_set(), stderr.closed, leaked) == (True, True, [])
        finally:
            pending = [task for task in asyncio.all_tasks()
                       if task.get_name() == f"mcp-stdio-{SERVER}"]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(scenario())


def test_notification_refresh_cannot_overwrite_reconnected_catalog(manager, monkeypatch):
    async def scenario():
        old_list_started = asyncio.Event()
        old_list_release = asyncio.Event()

        class OldSession(SyntheticSession):
            reads = 0

            async def list_tools(self, cursor=None):
                self.reads += 1
                if self.reads == 2:
                    old_list_started.set()
                    await old_list_release.wait()
                return page("inspect_previous")

        @asynccontextmanager
        async def transport(session):
            yield session, None

        @asynccontextmanager
        async def open_session(session_cls, read_stream, write_stream, *args, **kwargs):
            yield read_stream

        monkeypatch.setattr(impl, "_open_client_session", open_session)
        previous = OldSession()
        replacement = SyntheticSession(("inspect_current",))
        assert await manager._connect_remote(SERVER, "Audit", URL, "http", lambda: transport(previous))
        manager._on_tools_list_changed(SERVER)
        refresh = manager._tools_refresh_tasks[SERVER]
        try:
            await asyncio.wait_for(old_list_started.wait(), timeout=1)
            await manager.disconnect_server(SERVER)
            assert await manager._connect_remote(
                SERVER, "Audit", URL, "http", lambda: transport(replacement))
            assert mcp_tool_cache.get(SERVER)["tools"][0]["name"] == "inspect_current"
            old_list_release.set()
            await asyncio.wait_for(asyncio.gather(refresh, return_exceptions=True), timeout=1)
            cache_name = mcp_tool_cache.get(SERVER)["tools"][0]["name"]
            result = await manager.call_tool(f"mcp__{SERVER}__inspect_current", {})
            assert (cache_name, result.get("error_code"), replacement.calls) == (
                "inspect_current", None, ["inspect_current"])
        finally:
            old_list_release.set()
            await asyncio.gather(refresh, return_exceptions=True)
            await manager.disconnect_all()

    asyncio.run(scenario())


def synthetic_http(manager, monkeypatch, session, *, transport_hook=None):
    import mcp.client.streamable_http
    from src import mcp_oauth

    closed = asyncio.Event()

    @asynccontextmanager
    async def fake_transport(url, **kwargs):
        try:
            if transport_hook is not None:
                await transport_hook()
            yield session, None
        finally:
            closed.set()

    @asynccontextmanager
    async def fake_session(session_cls, read_stream, write_stream, *args, **kwargs):
        yield read_stream

    monkeypatch.setattr(mcp.client.streamable_http, "streamablehttp_client", fake_transport)
    monkeypatch.setattr(impl, "_open_client_session", fake_session)
    monkeypatch.setattr(mcp_oauth, "build_provider",
                        lambda *args, **kwargs: SimpleNamespace(
                            context=SimpleNamespace(current_tokens=None)))
    return closed


def test_disconnect_all_retires_http_initializing_in_background(manager, monkeypatch):
    async def scenario():
        init_started = asyncio.Event()
        init_release = asyncio.Event()

        class SlowSession(SyntheticSession):
            async def initialize(self):
                init_started.set()
                await init_release.wait()
                return await super().initialize()

        closed = synthetic_http(manager, monkeypatch, SlowSession(("inspect_example",)))
        pending = None
        try:
            assert not await manager._start_http_connect(SERVER, "Audit", URL, wait=0.02)
            pending = manager._connect_tasks[SERVER]
            await asyncio.wait_for(init_started.wait(), timeout=1)
            assert SERVER not in manager._sessions
            await manager.disconnect_all()
            init_release.set()
            await asyncio.wait_for(asyncio.gather(pending, return_exceptions=True), timeout=1)
            assert (manager.get_server_status(SERVER)["status"], closed.is_set()) == (
                "disconnected", True)
        finally:
            init_release.set()
            await manager.disconnect_server(SERVER)
            if pending is not None:
                await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(scenario())


def test_first_remote_failure_can_recover_when_the_server_returns(manager, monkeypatch):
    async def scenario():
        attempts = 0
        online = False

        async def reply_when_online():
            nonlocal attempts
            attempts += 1
            if not online:
                raise ConnectionRefusedError("synthetic transport offline")

        session = SyntheticSession(("inspect_example",))
        synthetic_http(manager, monkeypatch, session, transport_hook=reply_when_online)
        record = configured("http")
        lookup = SimpleNamespace(first=lambda: record)
        query = SimpleNamespace(filter=lambda *args: lookup)
        db = SimpleNamespace(query=lambda *args: query, close=lambda: None)
        monkeypatch.setattr(impl, "SessionLocal", lambda: db)

        try:
            await manager._connect_with_timeout(record)
            assert manager.get_server_status(SERVER)["status"] == "error"
            online = True
            result = await manager.call_tool(f"mcp__{SERVER}__inspect_example", {})
            assert (attempts, result.get("exit_code"), session.calls) == (
                2, 0, ["inspect_example"])
        finally:
            await manager.disconnect_server(SERVER)

    asyncio.run(scenario())

