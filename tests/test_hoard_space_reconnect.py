"""The panel must verify identity on the session that will receive edits."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ErrorData
import pytest

from src import hoard_copilot_turn as turn
from src.mcp_manager import McpManager


SERVER = "editor-fixture"
IDENTITY = "app_copilot_space_get"
EDIT = f"mcp__{SERVER}__app_project_patch"
CONTEXT = {"origin": {"app_id": "editor", "data_space_id": "space"},
           "view": {"route": "/canvas/project"},
           "active_objects": [{"kind": "app_project", "object_id": "project"}]}


@pytest.fixture
def relay(monkeypatch):
    manager = McpManager()
    session = SimpleNamespace(call_tool=AsyncMock(side_effect=McpError(
        ErrorData(code=32600, message="Session terminated"),
    )))
    manager._sessions[SERVER] = session
    manager._connections[SERVER] = {
        "status": "connected", "name": "Editor", "transport": "http",
        "hub_app": "editor", "url": "http://127.0.0.1:9/api/mcp/apps/editor/mcp",
    }
    manager._tools[SERVER] = [
        {"name": IDENTITY, "annotations": {"readOnlyHint": True}},
        {"name": "app_project_patch"},
    ]
    monkeypatch.setattr(turn, "_SPACE_CACHE", {})
    monkeypatch.setattr(turn, "_server_env", lambda _: {})
    return manager, session


def _reason(manager, proof):
    turn.remember_origin_server(
        manager, CONTEXT, offered={EDIT}, observations=proof,
        data_spaces=lambda keys: turn.current_origin_data_spaces(manager, proof, keys),
    )
    try:
        excluded = turn.finalize_panel_tool_offer(manager)
        event = turn.panel_tools_event([{"function": {"name": EDIT}}] if EDIT not in excluded else [])
        return event["reason"], event["edit_tools"]
    finally:
        turn.remember_origin_server(manager, None)


@pytest.mark.asyncio
async def test_closed_relay_uses_identity_read_from_its_replacement(relay, monkeypatch):
    manager, expired = relay
    current = SimpleNamespace(call_tool=AsyncMock(return_value=CallToolResult(
        content=[], structuredContent={"data_space_id": "space"},
    )))

    async def replace(server_id, failed_session):
        assert server_id == SERVER and failed_session is expired
        manager._sessions[SERVER] = current
        return True

    reconnect = AsyncMock(side_effect=replace)
    monkeypatch.setattr(manager, "reconnect_live_relay", reconnect, raising=False)
    proof = await turn.prepare_origin_data_spaces(manager, CONTEXT)

    assert _reason(manager, proof) == ("ok", True)
    assert proof[SERVER].session is current
    expired.call_tool.assert_awaited_once_with(IDENTITY, {})
    current.call_tool.assert_awaited_once_with(IDENTITY, {})
    reconnect.assert_awaited_once_with(SERVER, expired)
    manager._sessions[SERVER] = expired
    assert turn.current_origin_data_spaces(manager, proof, [SERVER]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["relay-unavailable", "reconnect-failed", "unannotated", "closed-again"])
async def test_closed_relay_diagnosis_keeps_edit_tools_out(relay, monkeypatch, outcome):
    manager, expired = relay
    current = SimpleNamespace(call_tool=AsyncMock(side_effect=expired.call_tool.side_effect))

    async def replace(server_id, failed_session):
        assert server_id == SERVER and failed_session is expired
        if outcome == "relay-unavailable":
            return False
        if outcome == "reconnect-failed":
            manager._sessions.clear()
            manager._tools.clear()
            manager._connections.clear()
            return False
        manager._sessions[SERVER] = current
        if outcome == "unannotated":
            manager._tools[SERVER][0]["annotations"] = {}
        return True

    reconnect = AsyncMock(side_effect=replace)
    monkeypatch.setattr(manager, "reconnect_live_relay", reconnect, raising=False)
    proof = await turn.prepare_origin_data_spaces(manager, CONTEXT)

    assert _reason(manager, proof) == ("data_space_session_closed", False)
    reconnect.assert_awaited_once_with(SERVER, expired)
    if outcome == "closed-again":
        current.call_tool.assert_awaited_once_with(IDENTITY, {})
    else:
        current.call_tool.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("enabled", "mapped_url"), [
    (False, "same"), (True, "missing"), (True, "other"),
])
async def test_relay_recovery_never_starts_another_route(relay, monkeypatch, enabled, mapped_url):
    from src import connector_relay, mcp_manager

    manager, expired = relay
    entry = SimpleNamespace(is_enabled=enabled, transport="stdio", command="example", args="[]")
    db = SimpleNamespace(query=lambda _: SimpleNamespace(
        filter=lambda _: SimpleNamespace(first=lambda: entry)),
        close=lambda: None,
    )
    monkeypatch.setattr(mcp_manager, "SessionLocal", lambda: db)
    url = manager._connections[SERVER]["url"] if mapped_url == "same" else "http://127.0.0.1:9/other"
    monkeypatch.setattr(connector_relay, "for_server", AsyncMock(
        return_value=None if mapped_url == "missing" else {"id": "editor", "url": url},
    ))
    disconnect = AsyncMock()
    start = AsyncMock()
    monkeypatch.setattr(manager, "disconnect_server", disconnect)
    monkeypatch.setattr(manager, "_connect_stdio", start)

    assert not await manager.reconnect_live_relay(SERVER, expired)
    assert manager._sessions[SERVER] is expired
    disconnect.assert_not_awaited()
    start.assert_not_awaited()
