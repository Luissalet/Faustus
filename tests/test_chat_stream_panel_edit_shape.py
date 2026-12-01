"""Exercise shape telemetry through the real panel chat stream."""
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from mcp.types import CallToolResult, TextContent, ToolAnnotations

import routes.chat_routes as routes
from services import hoard_copilot
from src import agent_loop, hoard_copilot_turn, tool_capabilities, tool_index, tool_utils
from src.mcp_manager import McpManager
from tests.test_foreground_model_routing import _chat_stream_endpoint


SEP = "｜DSML｜"
PATCH = "mcp__canvas__app_project_patch"
OLD = '<input type="fixture-secret">'
NEW = '<input type="changed-secret">'


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "native-app", "native-short", "text-app", "native-quote", "native-end", "text-marker", "text-end",
    "text-apparent-close", "native-simple-short", "native-simple-eof", "text-simple-app",
    "native-change-app", "native-files-app", "text-change-end",
    "success", "studio", "other",
])
async def test_panel_edit_shape_sse(monkeypatch, tmp_path, case):
    manager = McpManager()
    args = {"id": "project-fixture", "replacements": [{"file": "hidden.html", "old": OLD, "new": NEW}]}
    raw = json.dumps(args)
    expected = {"raw": len(OLD), "parsed": len(OLD)}
    expected_new = {"raw": len(NEW), "parsed": len(NEW)}
    cause, finish, transport = "none", "tool_calls", "native"
    if case == "native-short":
        short = "<input type="
        args["replacements"][0]["old"] = short
        raw = json.dumps(args)
        expected = {"raw": len(short), "parsed": len(short)}
    elif case == "native-quote":
        raw = raw.replace(r'\"fixture-secret\"', '"fixture-secret"')
        expected, expected_new = {"raw": len("<input type="), "parsed": None}, None
        cause = "straight_quote"
    elif case in {"native-end", "text-end"}:
        raw = '{"id":"project-fixture","replacements":[{"old":"fixture'
        expected, expected_new = {"raw": len("fixture"), "parsed": None}, None
        cause, finish = "end_of_stream", "length"
    elif case == "text-marker":
        marked = OLD + f"</{SEP} parameter>"
        args["replacements"][0]["old"] = marked
        expected, cause = {"raw": len(marked), "parsed": len(marked)}, "reserved_marker"
    elif case == "text-apparent-close":
        marked = f"<div class=</{SEP} parameter>  <div class="
        args["replacements"][0].update(old=marked, new=marked)
        expected = expected_new = {"raw": len(marked), "parsed": None}
        cause, finish = "reserved_marker", "stop"
    elif case == "native-change-app":
        args.pop("replacements")
        args["change"] = {"original": OLD, "value": NEW}
        raw = json.dumps(args)
    elif case == "native-files-app":
        args.pop("replacements")
        args["files"] = {"hidden.html": NEW}
        raw = json.dumps(args)
        expected = None
    elif case == "text-change-end":
        expected, expected_new = {"raw": len("fixture"), "parsed": None}, None
        cause, finish = "end_of_stream", "length"
    elif "-simple-" in case:
        args.update(args.pop("replacements")[0])
        if case == "native-simple-short":
            args["old"] = "<input type="
            expected = {"raw": len(args["old"]), "parsed": len(args["old"])}
        raw = json.dumps(args)
        if case == "native-simple-eof":
            raw = '{"id":"project-fixture","file":"hidden.html","old":"fixture'
            expected, expected_new = {"raw": len("fixture"), "parsed": None}, None
            cause, finish = "end_of_stream", "length"

    tool = {
        "native-change-app": "mcp__canvas__app_project_edit_source",
        "native-files-app": "mcp__canvas__app_project_update",
        "text-change-end": "mcp__canvas__app_project_edit_source",
        "other": "mcp__other__app_project_patch",
    }.get(case, PATCH)
    for server in ("canvas", "other"):
        manager._connections[server] = {"name": server, "transport": "stdio", "status": "connected"}
        manager._tools[server] = [
            {"name": "app_project_patch", "description": "Patch.", "input_schema": {"type": "object"}},
            {"name": "app_project_edit_source", "description": "Edit.", "input_schema": {"type": "object"}},
            {"name": "app_project_update", "description": "Update.", "input_schema": {"type": "object"}},
            {"name": "app_project_canvas_view", "description": "Read.", "input_schema": {"type": "object"}},
            {"name": "app_copilot_space_get", "description": "Space.", "input_schema": {"type": "object"},
             "annotations": ToolAnnotations(readOnlyHint=True)},
        ]

    async def identify(*unused):
        return CallToolResult(content=[TextContent(type="text", text='{"data_space_id":"fixture-space"}')])

    manager._sessions["canvas"] = SimpleNamespace(call_tool=identify)
    uses = []
    provider_calls = []

    async def model(candidates, messages, **kwargs):
        provider_calls.append((messages, kwargs.get("tools")))
        if len(provider_calls) != 1:
            yield 'data: {"delta":"Finished."}\n\n'
        elif case.startswith("text-"):
            if case == "text-end":
                body = f'<{SEP}parameter name="replacements">[{{"old":"fixture'
                text = f'<{SEP}tool_calls><{SEP}invoke name="{tool}">{body}'
            elif case == "text-change-end":
                body = f'<{SEP}parameter name="change" string="false">{{"original":"fixture'
                text = f'<{SEP}tool_calls><{SEP}invoke name="{tool}">{body}'
            elif case == "text-simple-app":
                body = "".join(f'<{SEP}parameter name="{key}" string="true">{value}</{SEP}parameter>'
                               for key, value in args.items())
                text = f'<{SEP}tool_calls><{SEP}invoke name="{tool}">{body}</{SEP}invoke></{SEP}tool_calls>'
            else:
                body = json.dumps(args["replacements"], ensure_ascii=case != "text-apparent-close")
                text = (f'<{SEP}tool_calls><{SEP}invoke name="{tool}">'
                        f'<{SEP}parameter name="id">project-fixture</{SEP} parameter>'
                        f'<{SEP}parameter name="replacements">{body}</{SEP} parameter>'
                        f'</{SEP}invoke></{SEP}tool_calls>')
            yield "data: " + json.dumps({"delta": text}) + "\n\n"
        else:
            yield "data: " + json.dumps({"type": "tool_calls", "calls": [
                {"id": "private-call-id", "name": tool, "arguments": raw},
            ]}) + "\n\n"
        yield "data: " + json.dumps({"type": "finish", "finish_reason": finish}) + "\n\n"
        yield "data: [DONE]\n\n"

    async def execute(block, *unused, **kwargs):
        uses.append(block.tool_type)
        if case == "text-simple-app":
            assert json.loads(block.content) == args
        if case == "success":
            return block.tool_type, {"stdout": '{"revision":"saved"}', "exit_code": 0}
        error = {"code": "literal_match", "error": "Source fixture-secret did not match hidden.html"}
        return block.tool_type, {"structured_content": error, "stderr": json.dumps(error), "exit_code": 1}

    endpoint = _chat_stream_endpoint(monkeypatch, "agent", {}, endpoint_url="http://127.0.0.1:9/v1")
    store = hoard_copilot.HoardCopilotStore(str(tmp_path / "panel.sqlite"))
    context = {
        "origin": {"app_id": "canvas", "data_space_id": "fixture-space"},
        "project": {"external_project_id": "project-fixture"},
        "view": {"route": "/canvas/project-fixture"},
        "active_objects": [{"kind": "app_project", "object_id": "project-fixture"}],
    }
    store.attach("session-1", context, "alice")
    monkeypatch.setattr(hoard_copilot, "get_store", lambda: store)
    monkeypatch.setattr(hoard_copilot, "refresh_global_model", lambda session: None)
    monkeypatch.setattr(hoard_copilot_turn, "_SPACE_CACHE", {})
    monkeypatch.setattr(hoard_copilot_turn, "_server_env", lambda server: {"APP_URL": "http://127.0.0.1:9"})
    monkeypatch.setattr(hoard_copilot_turn, "_fetch_info", lambda url: {"data_space_id": "fixture-space"})
    monkeypatch.setattr(routes, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(routes, "stream_agent_loop", agent_loop.stream_agent_loop)
    monkeypatch.setattr(agent_loop, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_utils, "_mcp_manager", manager)
    monkeypatch.setattr(agent_loop, "blocked_tools_for_owner", lambda owner: set())
    monkeypatch.setattr(tool_index, "get_tool_index", lambda: None)
    monkeypatch.setattr(agent_loop, "stream_llm_with_fallback", model)
    monkeypatch.setattr(agent_loop, "execute_tool_block", execute)
    monkeypatch.setattr(agent_loop, "_agent_route_tool_mode", lambda *args, **kwargs: (True, False, True))
    monkeypatch.setattr(tool_capabilities, "get_setting",
                        lambda key, default=None: "full" if key == "tool_approval_mode" else default)

    payload = {"session": "session-1", "message": "Change the current project.", "mode": "agent"}
    if case != "studio":
        payload["hoard_context"] = context
    app = FastAPI()
    app.add_api_route("/api/chat_stream", endpoint, methods=["POST"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/chat_stream", json=payload)

    assert response.status_code == 200 and "data: [DONE]" in response.text
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
    reports = [row for row in events if row.get("type") == "panel_edit_shape"]
    if case in {"success", "studio", "other"}:
        assert not reports
        if case == "success":
            assert uses == [PATCH]
        return

    [report] = reports
    assert report["transport"] == ("text" if case.startswith("text-") else transport)
    assert report["finish_reason"] == finish
    assert report["tools_sent"] == len(provider_calls[0][1] or [])
    assert report["context_tokens"] > 0 and report["round"] == 1
    assert report["cut"] == cause
    argument_form = "top_level_string" if "-simple-" in case else "nested_json"
    for side, lengths in (("old", expected), ("new", expected_new)):
        measurement = dict(lengths or {"raw": None, "parsed": None})
        if measurement["raw"] is not None:
            measurement["argument_form"] = argument_form
        assert report["fields"][0][side] == measurement
    app_rejected = case.endswith(("-app", "-short"))
    assert report["stage"] == ("application" if app_rejected else "parser")
    assert uses == ([tool] if app_rejected else [])
    wire = json.dumps(report)
    for private in ("fixture-secret", "changed-secret", "hidden.html", "project-fixture", "private-call-id", "mcp__"):
        assert private not in wire



def test_native_http_eof_does_not_dispatch_partial_edit(monkeypatch):
    from tests.test_llm_core_streaming_retries import _drive, _events, _Resp, _StreamCtx

    monkeypatch.setattr(hoard_copilot_turn, "panel_edit_shape_origin", lambda: "canvas")
    arguments = '{"replacements":[{"old":"private prefix'
    choice = {"delta": {"tool_calls": [
        {"index": 0, "id": "private_call_id", "type": "function",
         "function": {"name": PATCH, "arguments": arguments}},
    ]}}
    client, chunks = _drive(monkeypatch, [_StreamCtx(resp=_Resp(lines=[
        "data: " + json.dumps({"choices": [choice]}),
    ]))], url="http://127.0.0.1:9/v1/chat/completions")
    events = _events(chunks)
    [error] = [row for row in events if row.get("error_class") == "transport.incomplete_stream"]
    [report] = error["_panel_edit_shapes"]
    assert client.calls == 1
    assert not any(row.get("type") == "tool_calls" for row in events)
    assert report["cut"] == "end_of_stream" and report["finish_reason"] == "unknown"
    assert report["fields"][0]["old"] == {
        "raw": len("private prefix"), "parsed": None, "argument_form": "nested_json",
    }
    assert "private" not in json.dumps(report) and "mcp__" not in json.dumps(report)



@pytest.mark.parametrize(("arguments", "form"), [
    ('{"old":"a"b"}', "top_level_string"),
    ('{"replacements":[{"old":"a"b"}]}', "nested_json"),
])
def test_repeated_parser_scan_does_not_duplicate_a_text_rejection(arguments, form):
    from src.panel_edit_shape import PanelEditRound, observe_text_calls
    from src.tool_parsing import parse_tool_blocks

    recorder = PanelEditRound("canvas", round_num=1, finish_reason="stop",
                              tools_sent=0, context_tokens=10)
    fake = f'<tool_call>{{"name":"{PATCH}","arguments":{arguments}}}</tool_call>'
    with observe_text_calls(recorder):
        assert parse_tool_blocks(fake) == []
    [report] = list(recorder.before_dispatch())
    assert report["cut"] == "straight_quote"
    assert report["fields"][0]["old"] == {"raw": 1, "parsed": None, "argument_form": form}
