"""Exercise panel tool diagnostics over the actual detached chat SSE route."""

import asyncio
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
     ("unanswered", False), ("mcp-reconnect", True), ("http-reconnect", True),
     ("mcp-reconnect-in-loop", True), ("http-reconnect-in-preparation", True)],
    ids=["http", "mcp", "unanswered", "legacy", "studio-with-prior-panel-turn",
         "mcp-reconnect", "http-reconnect", "mcp-reconnect-in-loop",
         "http-reconnect-in-preparation"],
)
async def test_canvas_panel_tools_reaches_chat_stream(monkeypatch, tmp_path, transport, from_panel):
    verified = transport in {"http", "mcp"}
    late_reconnect = transport in {"mcp-reconnect-in-loop", "http-reconnect-in-preparation"}
    app_url = "http://127.0.0.1:9"
    server_id = "fixture"
    tool_name = f"mcp__{server_id}__app_project_patch"
    read_name = f"mcp__{server_id}__app_project_get"
    artifacts = {"artifact_search", "read_artifact"}
    deferred = artifacts | {"manage_skills"}
    view_name = f"mcp__{server_id}__app_project_canvas_view"
    manager = McpManager()
    manager._connections[server_id] = {"name": "canvas", "transport": "stdio", "status": "connected"}
    manager._tools[server_id] = [
        {"name": name, "description": "Work with the open project.",
         "input_schema": {"type": "object", "additionalProperties": True}}
        for name in ("app_project_patch", "app_project_update", "app_project_canvas_view", "app_project_get")
    ]
    if transport != "legacy":
        manager._tools[server_id].append({
            "name": "app_copilot_space_get", "description": "Read the current data space.",
            "input_schema": {"type": "object", "additionalProperties": False},
            "annotations": ToolAnnotations(readOnlyHint=True),
        })
    mcp_calls = []

    async def mcp_call(name, arguments):
        mcp_calls.append((name, arguments))
        payload = {"result": {"data_space_id": "panel-space"}} if transport in {"mcp", "mcp-reconnect", "mcp-reconnect-in-loop"} else {}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])

    manager._sessions[server_id] = SimpleNamespace(call_tool=mcp_call)
    info_calls = []
    diagnosis_events = []
    model_rounds = []
    model_messages = []
    candidate_tools = []
    candidate_messages = []
    writes = []
    diagnose = agent_loop.panel_tools_event

    def fake_info(url):
        info_calls.append(url)
        return {"data_space_id": "panel-space"} if transport in {"http", "http-reconnect", "http-reconnect-in-preparation"} else None

    def record_diagnosis(schemas):
        event = diagnose(schemas)
        diagnosis_events.append(event)
        return event

    def sse(event):
        return "data: " + json.dumps(event) + "\n\n"

    async def model(candidates, messages, **kwargs):
        model_messages.extend(messages)
        model_rounds.append({schema["function"]["name"] for schema in kwargs.get("tools") or []})
        if (late_reconnect or (verified and from_panel)) and len(model_rounds) == 1:
            candidate_messages.append(messages)
            for index in (0, 1):
                prepared = await kwargs["candidate_request_factory"](index, app_url + "/v1", "test-model", {})
                candidate_tools.append({schema["function"]["name"] for schema in prepared["kwargs"]["tools"] or []})
                candidate_messages.append(prepared["messages"])
        if verified and from_panel and len(model_rounds) in {1, 2}:
            name = read_name if len(model_rounds) == 1 else tool_name
            yield sse({"type": "tool_calls", "calls": [
                {"id": f"test-{name}", "name": name, "arguments": '{"id":"project"}'},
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
    async def stream_with_deferred(*args, **kwargs):
        kwargs["forced_tools"] = set(kwargs.get("forced_tools") or ()) | deferred
        async for event in agent_loop.stream_agent_loop(*args, **kwargs):
            yield event

    monkeypatch.setattr(chat_routes, "stream_agent_loop", stream_with_deferred)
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

    def reconnect():
        original_session = manager._sessions[server_id]
        manager._sessions[server_id] = SimpleNamespace(call_tool=mcp_call)
        assert manager._sessions[server_id] is not original_session

    if transport.endswith("-reconnect"):
        prepare = hoard_copilot_turn.prepare_origin_data_spaces

        async def reconnect_after_proof(*args, **kwargs):
            observed = await prepare(*args, **kwargs)
            assert server_id in observed
            reconnect()
            return observed

        monkeypatch.setattr(hoard_copilot_turn, "prepare_origin_data_spaces", reconnect_after_proof)
    if transport == "mcp-reconnect-in-loop":
        async def reconnect_before_loop(*args, **kwargs):
            assert tool_name in kwargs["forced_tools"]
            reconnect()
            async for event in stream_with_deferred(*args, **kwargs):
                yield event

        monkeypatch.setattr(chat_routes, "stream_agent_loop", reconnect_before_loop)
    if transport == "http-reconnect-in-preparation":
        from src import chat_mode, studio_lessons

        get_setting = chat_mode.get_setting
        monkeypatch.setattr(chat_mode, "get_setting", lambda name, *args, **kwargs: (
            True if name == "agent_mcp_prompt_full_listing" else get_setting(name, *args, **kwargs)
        ))
        loop = asyncio.get_running_loop()

        async def switch_session():
            reconnect()
            manager._connections[server_id]["name"] = "Different destination"

        def reconnect_during_preparation(owner):
            asyncio.run_coroutine_threadsafe(switch_session(), loop).result(timeout=3)
            return None

        monkeypatch.setattr(studio_lessons, "context_message", reconnect_during_preparation)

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
    if late_reconnect:
        assert len(candidate_tools) == 2
        for names in [model_rounds[0], *candidate_tools]:
            assert {view_name, "lookup_tools"} <= names
            assert not ({tool_name, f"mcp__{server_id}__app_project_update"} & names)
        assert len(candidate_messages) == 3
        for request in candidate_messages:
            text = "\n".join(str(row.get("content")) for row in request)
            assert view_name in text
            assert tool_name not in text
            assert f"mcp__{server_id}__app_project_update" not in text
    if verified and from_panel:
        assert tool_name in model_rounds[0]
        assert writes == [read_name, tool_name]
        assert len(candidate_tools) == 2
        for names in [*model_rounds[:2], *candidate_tools]:
            assert {read_name, tool_name} <= names
            assert not (deferred & names)
        assert artifacts <= model_rounds[2]
    else:
        assert tool_name not in model_rounds[0]
        assert artifacts <= model_rounds[0]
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
    expects_mcp = transport in {"mcp", "unanswered", "mcp-reconnect", "mcp-reconnect-in-loop"}
    assert mcp_calls == ([("app_copilot_space_get", {})] if expects_mcp else [])


def test_panel_offer_rebuilds_the_deferred_catalog_from_allowed_names():
    edit = "mcp__fixture__app_project_patch"
    view = "mcp__fixture__app_project_canvas_view"
    catalog = {}
    prompt = agent_loop._assemble_prompt(
        {"lookup_tools"}, compact=True, deferred_tools={edit, view}, tool_catalog=catalog,
    )
    assert edit in prompt and view in prompt
    user = {"role": "user", "content": f"Show the documentation for {edit}."}
    generated = {
        "role": "system", "content": prompt, "_agent_injected": "merged_prompt",
        "_agent_tool_catalog": catalog,
    }

    filtered, unchanged = agent_loop._filter_panel_offer_messages(
        [generated, user], None, {}, {view, "lookup_tools"}, {edit},
    )

    assert edit not in filtered["content"]
    assert view in filtered["content"] and "lookup_tools" in filtered["content"]
    assert "_agent_tool_catalog" not in filtered
    assert unchanged == user


def test_panel_pre_edit_prompt_omits_general_offers_without_mutating_the_turn():
    from src.agent_loop import untrusted_context_message

    view = "mcp__fixture__app_project_get"
    deferred = {"manage_skills", "read_artifact", "artifact_search"}
    catalog = {}
    prompt = agent_loop._assemble_prompt(
        {"lookup_tools", "manage_skills"}, compact=True,
        deferred_tools={view, "read_artifact", "artifact_search"}, tool_catalog=catalog,
    )
    generated = {
        "role": "system", "content": prompt, "_agent_injected": "prompt",
        "_agent_tool_catalog": catalog,
    }
    skills = untrusted_context_message("skills", "Call manage_skills before doing domain work.")
    skills["_agent_injected"] = "context"
    user = {"role": "user", "content": "Change text containing the literal read_artifact."}

    filtered, unchanged = agent_loop._panel_pre_edit_messages([generated, skills, user])
    assert view in filtered["content"]
    assert all(name in prompt and name not in filtered["content"] for name in deferred)
    assert generated["content"] == prompt
    assert unchanged == user
