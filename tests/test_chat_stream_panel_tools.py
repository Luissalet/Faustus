"""Exercise panel tool diagnostics over the actual detached chat SSE route."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from mcp.types import CallToolResult, TextContent, ToolAnnotations

import routes.chat_routes as chat_routes
from services import hoard_copilot
from src import agent_loop, hoard_copilot_turn, tool_capabilities, tool_index, tool_utils
from src.mcp_manager import McpManager
from tests.test_foreground_model_routing import _chat_stream_endpoint


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transport", "from_panel"),
    [("http", True), ("mcp", True), ("unanswered", True), ("legacy", True),
     ("unanswered", False), ("mcp-reconnect", True), ("http-reconnect", True)],
    ids=["http", "mcp", "unanswered", "legacy", "studio-with-prior-panel-turn",
         "mcp-reconnect", "http-reconnect"],
)
async def test_canvas_panel_tools_reaches_chat_stream(monkeypatch, tmp_path, transport, from_panel):
    verified = transport in {"http", "mcp"}
    app_url = "http://127.0.0.1:9"
    tool_name = "mcp__canvas__app_project_patch"
    view_name = "mcp__canvas__app_project_canvas_view"
    manager = McpManager()
    manager._connections["canvas"] = {"name": "canvas", "transport": "stdio", "status": "connected"}
    manager._tools["canvas"] = [
        {"name": name, "description": "Work with the open project.",
         "input_schema": {"type": "object", "additionalProperties": True}}
        for name in ("app_project_patch", "app_project_canvas_view")
    ]
    if transport != "legacy":
        manager._tools["canvas"].append({
            "name": "app_copilot_space_get", "description": "Read the current data space.",
            "input_schema": {"type": "object", "additionalProperties": False},
            "annotations": ToolAnnotations(readOnlyHint=True),
        })
    mcp_calls = []

    async def mcp_call(name, arguments):
        mcp_calls.append((name, arguments))
        payload = {"result": {"data_space_id": "panel-space"}} if transport in {"mcp", "mcp-reconnect"} else {}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])

    manager._sessions["canvas"] = SimpleNamespace(call_tool=mcp_call)
    info_calls = []
    diagnosis_events = []
    model_rounds = []
    model_messages = []
    writes = []
    diagnose = agent_loop.panel_tools_event

    def fake_info(url):
        info_calls.append(url)
        return {"data_space_id": "panel-space"} if transport in {"http", "http-reconnect"} else None

    def record_diagnosis(schemas):
        event = diagnose(schemas)
        diagnosis_events.append(event)
        return event

    def sse(event):
        return "data: " + json.dumps(event) + "\n\n"

    async def model(candidates, messages, **kwargs):
        model_messages.extend(messages)
        model_rounds.append({schema["function"]["name"] for schema in kwargs.get("tools") or []})
        if verified and from_panel and len(model_rounds) == 1:
            yield sse({"type": "tool_calls", "calls": [
                {"id": "test-patch", "name": tool_name, "arguments": '{"id":"project"}'},
            ]})
            yield sse({"type": "finish", "finish_reason": "tool_calls"})
        else:
            yield sse({"delta": "Finished."})
            yield sse({"type": "finish", "finish_reason": "stop"})
        yield "data: [DONE]\n\n"

    async def execute(block, *args, **kwargs):
        writes.append(block.tool_type)
        return block.tool_type, {"stdout": '{"revision":"saved","id":"project"}',
                                 "stderr": "", "exit_code": 0}

    endpoint = _chat_stream_endpoint(monkeypatch, "agent", {}, endpoint_url=app_url + "/v1")
    store = hoard_copilot.HoardCopilotStore(str(tmp_path / "panel.sqlite"))
    monkeypatch.setattr(hoard_copilot, "get_store", lambda: store)
    monkeypatch.setattr(hoard_copilot, "refresh_global_model", lambda session: None)
    monkeypatch.setattr(hoard_copilot_turn, "_SPACE_CACHE", {})
    monkeypatch.setattr(hoard_copilot_turn, "_server_env", lambda server: {"APP_URL": app_url})
    monkeypatch.setattr(hoard_copilot_turn, "_fetch_info", fake_info)
    monkeypatch.setattr(chat_routes, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(chat_routes, "stream_agent_loop", agent_loop.stream_agent_loop)
    monkeypatch.setattr(agent_loop, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_utils, "_mcp_manager", manager)
    monkeypatch.setattr(agent_loop, "blocked_tools_for_owner", lambda owner: set())
    monkeypatch.setattr(tool_index, "get_tool_index", lambda: None)
    monkeypatch.setattr(agent_loop, "panel_tools_event", record_diagnosis)
    monkeypatch.setattr(agent_loop, "stream_llm_with_fallback", model)
    monkeypatch.setattr(agent_loop, "execute_tool_block", execute)
    monkeypatch.setattr(agent_loop, "_agent_route_tool_mode", lambda *args, **kwargs: (True, False, True))
    monkeypatch.setattr(tool_capabilities, "get_setting",
                        lambda key, default=None: "full" if key == "tool_approval_mode" else default)

    if transport.endswith("-reconnect"):
        prepare = hoard_copilot_turn.prepare_origin_data_spaces

        async def reconnect_after_proof(*args, **kwargs):
            observed = await prepare(*args, **kwargs)
            assert "canvas" in observed
            manager._sessions["canvas"] = SimpleNamespace(call_tool=mcp_call)
            return observed

        monkeypatch.setattr(hoard_copilot_turn, "prepare_origin_data_spaces", reconnect_after_proof)

    context = {
        "origin": {"app_id": "canvas", "data_space_id": "panel-space"},
        "project": {"external_project_id": "project"},
        "view": {"route": "/canvas/project"},
        "active_objects": [{"kind": "app_project", "object_id": "project"}],
    }
    request = {"session": "session-1", "message": "Change the current project's title.", "mode": "agent"}
    store.attach("session-1", context, "alice")
    if from_panel:
        request["hoard_context"] = context

    app = FastAPI()
    app.add_api_route("/api/chat_stream", endpoint, methods=["POST"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/chat_stream", json=request)
        if transport == "mcp":
            studio = {key: value for key, value in request.items() if key != "hoard_context"}
            for continuation in (studio, request):
                continued = await client.post("/api/chat_stream", json=continuation)
                assert continued.status_code == 200 and "data: [DONE]" in continued.text

    assert response.status_code == 200, response.text
    assert response.headers["x-odysseus-run-id"]
    assert "data: [DONE]" in response.text
    assert info_calls == ([app_url + "/api/copilot/info"] if from_panel else [])
    assert model_rounds and view_name in model_rounds[0]
    if verified and from_panel:
        assert tool_name in model_rounds[0]
        assert writes == [tool_name]
    else:
        assert tool_name not in model_rounds[0]
        assert writes == []
    events = [json.loads(line[6:]) for line in response.text.splitlines()
              if line.startswith("data: {")]
    reports = [event for event in events if event.get("type") == "panel_tools"]
    if not from_panel:
        assert any('"surface": "faustus"' in message["content"]
                   and '"object_id": "project"' in message["content"]
                   for message in model_messages if message.get("role") == "system")
        assert reports == []
        assert diagnosis_events == [None]
        assert mcp_calls == []
        return

    expected = {"type": "panel_tools", "edit_tools": verified,
                "reason": "ok" if verified else "data_space_unanswered", "candidates": 1}
    assert diagnosis_events == ([expected, None, expected] if transport == "mcp" else [expected])
    assert [{key: event[key] for key in expected} for event in reports] == [expected]
    expected_mcp_calls = [("app_copilot_space_get", {})] if transport in {"mcp", "unanswered", "mcp-reconnect"} else []
    assert mcp_calls == expected_mcp_calls
