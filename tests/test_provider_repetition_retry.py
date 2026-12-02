"""Provider repetition responses are retried without committing that round."""
import asyncio
import json

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException

from routes import chat_routes
from src import agent_loop, hoard_copilot_turn, host_tools, llm_core, llm_trace, tool_capabilities, tool_utils
from src.mcp_manager import McpManager
from tests.test_foreground_model_routing import _chat_stream_endpoint
from tests.test_llm_core_streaming_retries import _events

URL = "https://retry-provider.example.test/v1/chat/completions"
USER = [{"role": "user", "content": "Cambia los textos del formulario de reservas."}]
ABORT = {"error": {"message": "loop_abort: guard repetition (period=1, output_tokens=80)"}}
STOP = {"choices": [{"delta": {"content": "discard this as well"}, "matched_stop": "repetition"}]}
OK = {"choices": [{"message": {"content": "Recovered."}, "finish_reason": "stop"}]}
PATCH = "mcp__canvas__app_project_patch"


def delta(value):
    return {"choices": [{"delta": {"content": value}}]}


def reasoning(value):
    return {"choices": [{"delta": {"reasoning_content": value}}]}


def native_call(ident, old, *, complete_arguments=True):
    args = {"id": "project", "replacements": [{"old": old, "new": "Updated"}]}
    encoded = json.dumps(args)
    if not complete_arguments:
        encoded = encoded[:-1]
    return {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": ident, "type": "function",
             "function": {"name": PATCH, "arguments": encoded}}]}}]}


def finish(reason="stop"):
    return {"choices": [{"delta": {}, "finish_reason": reason}]}


def sse(*frames):
    body = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


@pytest_asyncio.fixture
async def scripted_provider(monkeypatch):
    responses = []
    requests = []

    async def provide(request):
        assert request.method == "POST" and request.url.path == "/v1/chat/completions"
        assert request.url.host == "retry-provider.example.test"
        requests.append(json.loads(request.content))
        return responses.pop(0)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provide), trust_env=False) as client:
        monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
        monkeypatch.setattr(llm_core, "note_model_activity", lambda *a: None)
        monkeypatch.setattr(llm_core, "_is_host_dead", lambda *a: False)
        monkeypatch.setattr(llm_core, "_clear_host_dead", lambda *a: None)
        monkeypatch.setattr(llm_core, "_response_cache", {})
        yield responses, requests


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [ABORT, STOP, finish("repetition")])
async def test_stream_repeats_once_before_exposing_complete_tool_calls(scripted_provider, stop):
    responses, requests = scripted_provider
    responses.extend([sse(delta("discarded "), native_call("discarded-id", "do not execute"), stop),
                      sse(delta("Recovered."), finish())])
    events = _events([chunk async for chunk in llm_core.stream_llm(URL, "fixture", USER)])
    assert len(requests) == 2 and not responses
    assert [row["type"] for row in events if row.get("type") == "provider_repetition_reset"] == ["provider_repetition_reset"]
    assert not any(row.get("type") == "tool_calls" or "error" in row for row in events)
    assert events[-2]["delta"] == "Recovered."
    assert requests[0]["messages"] == USER
    assert requests[1]["messages"][1:] == USER
    assert "repetition guard" in requests[1]["messages"][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400, 503])
async def test_nonstream_retries_explicit_abort_once(scripted_provider, status):
    responses, requests = scripted_provider
    responses.extend([httpx.Response(status, json=ABORT), httpx.Response(200, json=OK)])
    answer = await llm_core.llm_call_async(URL, "fixture", USER, max_retries=1)
    assert answer == "Recovered." and len(requests) == 2 and not responses
    assert requests[1]["messages"][1:] == requests[0]["messages"]
    assert "repetition guard" in requests[1]["messages"][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("foreground", [True, False])
async def test_nonstream_second_stop_is_localized_and_never_uses_another_candidate(scripted_provider, foreground):
    responses, requests = scripted_provider
    stop = {"choices": [{"matched_stop": "repetition", "message": {"content": "discarded"}}]}
    responses.extend([httpx.Response(200, json=stop), httpx.Response(200, json=ABORT)])
    candidates = [(URL, "fixture", {}), (URL, "fallback", {})]
    with pytest.raises(HTTPException, match="volvió a repetir") as raised:
        if foreground:
            await llm_core.llm_call_async_with_route_fallback(
                candidates, USER, max_retries=1, fallback_statuses={422},
            )
        else:
            await llm_core.llm_call_async_with_fallback(candidates, USER, max_retries=1)
    assert raised.value.status_code == 422
    assert len(requests) == 2 and not responses


@pytest.mark.asyncio
async def test_text_about_a_provider_error_is_not_an_abort(scripted_provider):
    responses, requests = scripted_provider
    message = ABORT["error"]["message"]
    responses.append(sse(delta(message), finish()))
    events = _events([chunk async for chunk in llm_core.stream_llm(URL, "fixture", USER)])
    assert len(requests) == 1
    assert events[0]["delta"] == message


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [True, False])
async def test_plain_chat_replaces_failed_attempt_before_saving(monkeypatch, scripted_provider, recovered):
    responses, requests = scripted_provider
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", captured, endpoint_url=URL, capture_completion=True)
    monkeypatch.setattr(chat_routes, "stream_llm_with_fallback", llm_core.stream_llm_with_fallback)
    discarded_thinking = "discard this reasoning 🧪"
    responses.extend([sse(reasoning(discarded_thinking), delta("discard this"), ABORT),
                      sse(delta("Recovered."), finish()) if recovered else sse(delta("discard again"), STOP)])
    app = FastAPI()
    app.add_api_route("/api/chat_stream", endpoint, methods=["POST"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/chat_stream", json={"session": "session-1", "message": "Hello", "mode": "chat"})
    frames = _events([response.text])
    assert len(requests) == 2
    assert any(row.get("type") == "response_replace" and row.get("text") == ""
               and row.get("discarded_thinking_chars") == len(discarded_thinking) for row in frames)
    assert "discard" not in repr(captured.get("saved", []))
    if recovered:
        assert any(row.get("delta") == "Recovered." for row in frames)
        assert any("Recovered." in repr(row) for row in captured["saved"])
    else:
        errors = [row for row in frames if row.get("error_class") == "provider_repetition_exhausted"]
        assert len(errors) == 1 and "repeated its response again" in errors[0]["error"]


@pytest.mark.asyncio
async def test_direct_greeting_analyzes_only_the_successful_attempt(monkeypatch, scripted_provider):
    responses, requests = scripted_provider
    discarded_thinking = "Discarded reasoning."
    responses.extend([
        sse(reasoning(discarded_thinking), delta("Discarded."), ABORT),
        sse(delta("Recovered."), finish()),
    ])
    analyzed = []

    def parse(text):
        analyzed.append(text)
        return []

    manager = McpManager()
    monkeypatch.setattr(host_tools, "desktop_app_running", lambda: False)
    monkeypatch.setattr(agent_loop, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(agent_loop, "get_setting", lambda key, default=None: default)
    monkeypatch.setattr(agent_loop, "estimate_tokens", lambda *args, **kwargs: 10)
    monkeypatch.setattr(agent_loop, "parse_tool_blocks", parse)

    chunks = [chunk async for chunk in agent_loop.stream_agent_loop(
        endpoint_url=URL, model="fixture", messages=[{"role": "user", "content": "Hi"}],
        headers={}, owner="admin", context_length=32768, max_rounds=4,
        harness_options={"checkpoints": False, "run_tests": False, "repo_map": False},
    )]

    events = _events(chunks)
    metrics = next(row["data"] for row in events if row.get("type") == "metrics")
    assert metrics["direct_low_signal"] is True
    assert analyzed == ["Recovered."]
    assert {
        "type": "response_replace", "text": "",
        "discarded_thinking_chars": len(discarded_thinking),
    } in events
    assert len(requests) == 2 and not responses


@pytest.mark.asyncio
@pytest.mark.parametrize("complete_arguments", [True, False], ids=["complete", "partial"])
async def test_panel_repeats_the_inference_after_an_edit_without_dispatching_it_twice(
    monkeypatch, scripted_provider, complete_arguments,
):
    responses, requests = scripted_provider
    discarded_thinking = "discard this reasoning 🧪"
    responses.extend([
        sse(reasoning("Reasoning before the saved edit."), delta("Before the saved edit."),
            native_call("saved-id", "saved"), finish("tool_calls")),
        sse(reasoning(discarded_thinking), delta("discard this"),
            native_call("discarded-id", "discarded", complete_arguments=complete_arguments), ABORT),
        sse(delta("The form is updated."), finish()),
    ])
    manager = McpManager()
    manager._connections["canvas"] = {"name": "canvas", "transport": "stdio"}
    manager._tools["canvas"] = [{"name": "app_project_patch", "description": "Edit the project.",
                                 "input_schema": {"type": "object", "additionalProperties": True}}]
    context = {
        "origin": {"app_id": "canvas", "data_space_id": "space"},
        "view": {"route": "/canvas/project", "locale": "es"},
        "active_objects": [{"kind": "app_project", "object_id": "project"}],
    }
    dispatched = []

    async def execute(block, *args, **kwargs):
        dispatched.append((block.tool_type, json.loads(block.content)["replacements"][0]["old"]))
        return block.tool_type, {"stdout": '{"revision":"saved_revision"}', "stderr": "", "exit_code": 0}

    monkeypatch.setattr(host_tools, "desktop_app_running", lambda: False)
    monkeypatch.setattr(hoard_copilot_turn, "server_data_spaces", lambda ids: {"canvas": "space"})
    monkeypatch.setattr(agent_loop, "execute_tool_block", execute)
    monkeypatch.setattr(agent_loop, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_utils, "_mcp_manager", manager)
    monkeypatch.setattr(tool_capabilities, "get_setting",
                        lambda key, default=None: "full" if key == "tool_approval_mode" else default)
    monkeypatch.setattr(agent_loop, "estimate_tokens", lambda *a, **k: 10)
    monkeypatch.setattr(agent_loop, "get_setting", lambda key, default=None: default)
    monkeypatch.setattr(agent_loop, "_agent_route_tool_mode", lambda *a, **k: (True, False, True))
    monkeypatch.setattr(agent_loop, "blocked_tools_for_owner", lambda owner: set())

    hoard_copilot_turn.remember_origin_server(manager, context)
    try:
        chunks = [frame async for frame in agent_loop.stream_agent_loop(
            endpoint_url=URL, model="fixture", messages=USER, headers={}, owner="admin",
            context_length=32768, max_rounds=4, relevant_tools={PATCH}, forced_tools={PATCH},
            harness_options={"checkpoints": False, "run_tests": False, "repo_map": False},
        )]
    finally:
        hoard_copilot_turn.remember_origin_server(manager, None)
    events = _events(chunks)
    assert dispatched == [(PATCH, "saved")]
    assert len(requests) == 3 and not responses
    assert "saved_revision" in json.dumps(requests[1]["messages"])
    assert "saved_revision" in json.dumps(requests[2]["messages"])
    assert "discarded-id" not in json.dumps(requests[2]["messages"])
    assert any(row.get("type") == "response_replace" and "discard" not in row["text"]
               and row.get("discarded_thinking_chars") == len(discarded_thinking) for row in events)
    assert any(row.get("delta") == "The form is updated." for row in events)
    metrics = next(row["data"] for row in events if row.get("type") == "metrics")
    assert "Reasoning before the saved edit." in repr(metrics)
    assert discarded_thinking not in repr(metrics)


@pytest.mark.asyncio
async def test_stream_http_abort_then_abort_without_content_is_terminal(scripted_provider):
    responses, requests = scripted_provider
    responses.extend([httpx.Response(400, json=ABORT), sse(ABORT)])
    frames = _events([chunk async for chunk in llm_core.stream_llm_with_fallback(
        [(URL, "fixture", {}), (URL, "other", {})], USER, fallback_statuses={422},
    )])
    assert len(requests) == 2 and not responses
    errors = [event for event in frames if "error" in event]
    assert len(errors) == 1
    assert errors[0]["error_class"] == "provider_repetition_exhausted"
    assert "volvió a repetir" in errors[0]["error"]


def test_sync_nonstream_retries_without_caching_the_aborted_body(monkeypatch):
    outcomes = iter([httpx.Response(200, json={"matched_stop": "repetition"}),
                     httpx.Response(200, json=OK)])
    requests = []

    def post(url, headers, *, json, **kwargs):
        requests.append(json)
        return next(outcomes)

    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware", post)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *a: None)
    monkeypatch.setattr(llm_core, "_response_cache", {})
    assert llm_core.llm_call(URL, "fixture", USER) == "Recovered."
    assert llm_core.llm_call(URL, "fixture", USER) == "Recovered."
    assert len(requests) == 2
    assert "repetition guard" in requests[1]["messages"][0]["content"]



@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [True, False])
async def test_stream_trace_keeps_only_the_final_attempt(monkeypatch, scripted_provider, recovered):
    responses, _requests = scripted_provider
    responses.extend([
        sse(reasoning("Discarded reasoning."), delta("Discarded text."), ABORT),
        sse(reasoning("Kept reasoning."), delta("Recovered."), finish()) if recovered
        else sse(reasoning("Also discarded."), delta("Also discarded."), STOP),
    ])
    records = []
    monkeypatch.setattr(llm_trace, "tracing_enabled", lambda: True)
    monkeypatch.setattr(llm_trace, "record_call", lambda **record: records.append(record))
    _ = [chunk async for chunk in llm_core.stream_llm(URL, "fixture", USER, session_id="retry-trace")]
    [trace] = records
    assert trace["response_text"] == ("Recovered." if recovered else "")
    assert trace["thinking_text"] == ("Kept reasoning." if recovered else "")
    if recovered:
        assert trace["error"] is None
    else:
        assert "volvió a repetir" in trace["error"]


def test_sync_nonstream_never_uses_a_fallback_after_two_repetition_aborts(monkeypatch):
    attempted = []

    def post(url, headers, *, json, **kwargs):
        attempted.append(json["model"])
        return httpx.Response(200, json=ABORT)

    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware", post)
    monkeypatch.setattr(llm_core, "note_model_activity", lambda *a: None)
    monkeypatch.setattr(llm_core, "_response_cache", {})
    candidates = [(URL, "fixture", {}), (URL, "fallback", {})]
    with pytest.raises(HTTPException, match="volvió a repetir") as raised:
        llm_core.llm_call_with_fallback(candidates, USER)
    assert raised.value.status_code == 422
    assert attempted == ["fixture", "fixture"]


@pytest.mark.asyncio
async def test_cancellation_closes_the_repetition_retry(scripted_provider):
    responses, requests = scripted_provider
    retry_started = asyncio.Event()
    closed = []

    class FirstAttempt(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield ("data: " + json.dumps(ABORT) + "\n\n").encode()

        async def aclose(self):
            closed.append("first")

    class PendingRetry(httpx.AsyncByteStream):
        async def __aiter__(self):
            retry_started.set()
            await asyncio.Future()
            yield b""

        async def aclose(self):
            closed.append("retry")

    headers = {"content-type": "text/event-stream"}
    responses.extend([httpx.Response(200, stream=FirstAttempt(), headers=headers),
                      httpx.Response(200, stream=PendingRetry(), headers=headers)])

    async def consume():
        async for _ in llm_core.stream_llm(URL, "fixture", USER):
            pass

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(retry_started.wait(), timeout=15)
        assert closed == ["first"]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed == ["first", "retry"]
    assert len(requests) == 2 and not responses


async def _run_panel(monkeypatch):
    manager = McpManager()
    manager._connections["canvas"] = {"name": "canvas", "transport": "stdio"}
    manager._tools["canvas"] = [{"name": "app_project_patch", "description": "Edit the project.",
                                 "input_schema": {"type": "object", "additionalProperties": True}}]
    context = {
        "origin": {"app_id": "canvas", "data_space_id": "space"},
        "view": {"route": "/canvas/project", "locale": "es"},
        "active_objects": [{"kind": "app_project", "object_id": "project"}],
    }
    dispatched = []

    async def execute(block, *args, **kwargs):
        dispatched.append((block.tool_type, json.loads(block.content)["replacements"][0]["old"]))
        return block.tool_type, {"stdout": '{"revision":"saved_revision"}', "stderr": "", "exit_code": 0}

    monkeypatch.setattr(host_tools, "desktop_app_running", lambda: False)
    monkeypatch.setattr(hoard_copilot_turn, "server_data_spaces", lambda ids: {"canvas": "space"})
    monkeypatch.setattr(agent_loop, "execute_tool_block", execute)
    monkeypatch.setattr(agent_loop, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_utils, "_mcp_manager", manager)
    monkeypatch.setattr(tool_capabilities, "get_setting",
                        lambda key, default=None: "full" if key == "tool_approval_mode" else default)
    monkeypatch.setattr(agent_loop, "estimate_tokens", lambda *a, **k: 10)
    monkeypatch.setattr(agent_loop, "get_setting", lambda key, default=None: default)
    monkeypatch.setattr(agent_loop, "_agent_route_tool_mode", lambda *a, **k: (True, False, True))
    monkeypatch.setattr(agent_loop, "blocked_tools_for_owner", lambda owner: set())
    hoard_copilot_turn.remember_origin_server(manager, context)
    try:
        chunks = [frame async for frame in agent_loop.stream_agent_loop(
            endpoint_url=URL, model="fixture", messages=USER, headers={}, owner="admin",
            context_length=32768, max_rounds=4, relevant_tools={PATCH}, forced_tools={PATCH},
            harness_options={"checkpoints": False, "run_tests": False, "repo_map": False},
        )]
    finally:
        hoard_copilot_turn.remember_origin_server(manager, None)
    return dispatched, _events(chunks)


@pytest.mark.asyncio
async def test_retry_asking_again_for_a_completed_write_does_not_run_it_twice(
    monkeypatch, scripted_provider,
):
    responses, requests = scripted_provider
    responses.extend([
        sse(delta("Saved edit."), native_call("original", "saved"), finish("tool_calls")),
        sse(delta("Discard attempt one."),
            native_call("incomplete", "discarded", complete_arguments=False), ABORT),
        sse(native_call("new-call-id", "saved"), finish("tool_calls")),
        sse(delta("Complete."), finish()),
    ])
    dispatched, events = await _run_panel(monkeypatch)
    assert dispatched == [(PATCH, "saved")]
    assert [row.get("error_class") for row in events if "error" in row] == [
        "provider_repetition_exhausted"]


@pytest.mark.asyncio
async def test_retry_may_still_ask_for_a_different_call(monkeypatch, scripted_provider):
    responses, requests = scripted_provider
    responses.extend([
        sse(delta("Saved edit."), native_call("original", "saved"), finish("tool_calls")),
        sse(delta("Discard attempt one."),
            native_call("incomplete", "discarded", complete_arguments=False), ABORT),
        sse(native_call("next-id", "another"), finish("tool_calls")),
        sse(delta("Complete."), finish()),
    ])
    dispatched, events = await _run_panel(monkeypatch)
    assert dispatched == [(PATCH, "saved"), (PATCH, "another")]
    assert not any("error" in row for row in events)


@pytest.mark.asyncio
async def test_loop_abort_for_another_reason_is_not_retried(scripted_provider):
    responses, requests = scripted_provider
    time_limit = {"error": {"code": "loop_abort", "message": "loop_abort: guard time limit"}}
    responses.extend([sse(time_limit), sse(time_limit)])
    events = _events([chunk async for chunk in llm_core.stream_llm(URL, "fixture", USER, max_retries=1)])
    assert len(requests) == 1
    assert not any(row.get("type") == "provider_repetition_reset" for row in events)
    assert "guard time limit" in json.dumps(events)
    assert "loop_abort: guard repetition" not in json.dumps(events)


def test_loop_abort_classification():
    assert llm_core._provider_repetition({"error": {"code": "loop_abort"}})
    assert llm_core._provider_repetition(
        {"error": {"code": "loop_abort", "message": "loop_abort: guard repetition (period=1)"}})
    assert not llm_core._provider_repetition(
        {"error": {"code": "loop_abort", "message": "loop_abort: guard time limit"}})
    assert llm_core._provider_repetition({"error": {"type": "repetition", "message": "anything"}})


@pytest.mark.asyncio
async def test_council_contribution_keeps_only_the_retried_attempt(scripted_provider):
    from src.council.adapters import _consume_stream

    responses, requests = scripted_provider
    responses.extend([sse(delta("Discarded council answer."), ABORT),
                      sse(delta("Recovered council answer."), finish())])
    answer, _usage, error = await _consume_stream(llm_core.stream_llm(URL, "fixture", USER, max_retries=1))
    assert (answer, error, len(requests)) == ("Recovered council answer.", "", 2)


@pytest.mark.asyncio
async def test_dojo_round_grades_only_the_retried_attempt(monkeypatch, scripted_provider):
    from src.dojo import runner

    responses, requests = scripted_provider
    responses.extend([sse(reasoning("Discarded reasoning."), delta("Discarded answer."), ABORT),
                      sse(reasoning("Kept reasoning."), delta("Recovered."), finish())])

    def plain_stream(url, model, messages, **kwargs):
        kwargs.pop("resident_preflight", None)
        return llm_core.stream_llm(url, model, messages, **kwargs)

    monkeypatch.setattr(runner, "stream_llm", plain_stream)
    text, calls, _usage, finish_reason, thought = await runner.read_round(
        (URL, "fixture", {}), USER, [], {"max_tokens": 64, "language": "en"}, "attempt-1")
    assert (text, thought, calls, finish_reason) == ("Recovered.", "Kept reasoning.", [], "stop")
    assert len(requests) == 2
