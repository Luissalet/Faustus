"""A Stop reaches the agent chat stream, and its resume, as exactly one `cancelled` frame."""
import ast
import asyncio
from collections import defaultdict
import json
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from routes import chat_routes
from src import agent_runs
from tests.test_foreground_model_routing import _chat_stream_endpoint


def event_types(node):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Dict):
            for key, value in zip(sub.keys, sub.values):
                if isinstance(key, ast.Constant) and key.value == "type" and isinstance(value, ast.Constant):
                    if isinstance(value.value, str):
                        yield value.value


def sse_types(file):
    source = ast.parse(Path(file).read_text(encoding="utf-8"))
    assignments = defaultdict(list)
    functions = {}
    for node in ast.walk(source):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments[target.id].append(node.value)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions[node.name] = node

    exports = defaultdict(set)
    for node in ast.walk(source):
        if not isinstance(node, ast.Yield) or node.value is None:
            continue
        probable = list(event_types(node.value))
        if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name):
            function = functions.get(node.value.func.id)
            if function is not None:
                probable.extend(event_types(function))
        for call in ast.walk(node.value):
            if not isinstance(call, ast.Call) or not call.args or not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr != "dumps" or not isinstance(call.args[0], ast.Name):
                continue
            for assignment in assignments[call.args[0].id]:
                if isinstance(assignment, ast.Dict):
                    probable.extend(event_types(assignment))
        for kind in probable:
            exports[kind].add(node.lineno)
    return {kind: sorted(lines) for kind, lines in sorted(exports.items())}


@pytest.mark.asyncio
@pytest.mark.parametrize("both", [False, True], ids=["cooperative", "overlap"])
async def test_one_cancelled_frame_on_the_live_route_and_resume(monkeypatch, both):
    files = ("src/agent_loop.py", "src/teacher_escalation.py")
    exports = defaultdict(dict)
    for file in files:
        for kind, lines in sse_types(file).items():
            exports[kind][file] = lines
    held = {"agent_prep", "completion_decision", "tool_discovery"}
    shown = {
        "compacted", "context_compacted", "loop_breaker_stop", "plan_coverage_gap", "escalation_failed",
        "skill_save_failed", "teacher_takeover",
    }
    assert held | shown | {"cancelled"} <= exports.keys()
    assert held <= chat_routes.INTERNAL_TURN_EVENTS
    app_ready = asyncio.Event()
    entered = asyncio.Event()
    resumed = asyncio.Event()
    release = asyncio.Event()
    app = FastAPI()
    setup_routes = chat_routes.setup_chat_routes
    subscribe = agent_runs.subscribe

    def mount(*args, **kwargs):
        router = setup_routes(*args, **kwargs)
        app.include_router(router)
        return router

    async def source(*args, **kwargs):
        yield 'data: {"delta":"Partial fixture reply."}\n\n'
        for kind in sorted(held | shown | {"an_event_added_tomorrow"}):
            yield "data: " + json.dumps({"type": kind, "qa_probe": True}) + "\n\n"
        if both:
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                assert kwargs['pending_cancel']() == 'task_cancelled'
        yield 'data: {"type":"cancelled","reason":"task_cancelled","round":2}\n\n'
        app_ready.set()
        await release.wait()
        # A terminal frame must also be sufficient when the stream closes without [DONE].

    async def observe_subscribe(*args, **kwargs):
        if kwargs.get("from_sequence") is not None:
            resumed.set()
        async for chunk in subscribe(*args, **kwargs):
            yield chunk

    def events(body):
        return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {")]

    monkeypatch.setattr(chat_routes, "setup_chat_routes", mount)
    _chat_stream_endpoint(monkeypatch, "agent", {}, endpoint_url="http://127.0.0.1:9/v1")
    monkeypatch.setattr(chat_routes, "stream_agent_loop", source)
    monkeypatch.setattr(agent_runs, "subscribe", observe_subscribe)
    clients = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        try:
            post = asyncio.create_task(client.post(
                "/api/chat_stream", json={"session": "session-1", "message": "Test.", "mode": "agent"},
            ))
            clients.append(post)
            if both:
                await asyncio.wait_for(entered.wait(), timeout=12)
                current = agent_runs.get_active_run("session-1")
                assert current is not None
                stop_headers = {"X-Odysseus-Run-Id": current.run_id}
                stop = await client.post("/api/chat/stop/session-1", headers=stop_headers)
                assert stop.status_code == 200 and stop.json() == {"stopped": True}
            await asyncio.wait_for(app_ready.wait(), timeout=12)
            run = agent_runs.get_active_run("session-1")
            assert run is not None
            cursor = next(row["sequence"] for row in events("".join(run.buffer)) if "delta" in row)
            resume = asyncio.create_task(client.get(
                "/api/chat/resume/session-1", params={"cursor": cursor, "run_id": run.run_id},
            ))
            clients.append(resume)
            await asyncio.wait_for(resumed.wait(), timeout=8)
            if both:
                stop = await client.post("/api/chat/stop/session-1", headers=stop_headers)
                assert stop.status_code == 200 and stop.json() == {"stopped": True}
            release.set()
            initial, replay = await asyncio.wait_for(asyncio.gather(*clients), timeout=12)
        finally:
            release.set()
            await asyncio.gather(*clients, return_exceptions=True)

    assert initial.status_code == replay.status_code == 200
    initial_events, replay_events = events(initial.text), events(replay.text)
    assert "data: [DONE]" not in initial.text and "data: [DONE]" not in replay.text
    assert [row["delta"] for row in initial_events if "delta" in row] == ["Partial fixture reply."]
    assert not any("delta" in row for row in replay_events)
    assert not any(row.get("type") in held for row in initial_events + replay_events)
    assert shown | {"an_event_added_tomorrow"} <= {row.get("type") for row in initial_events}
    live_cancel = [row for row in initial_events if row.get("type") == "cancelled"]
    replay_cancel = [row for row in replay_events if row.get("type") == "cancelled"]
    expected = 1
    assert len(live_cancel) == len(replay_cancel) == expected, (live_cancel, replay_cancel)
    assert live_cancel == replay_cancel and live_cancel[0]["sequence"] > cursor
    assert live_cancel[0]["reason"] == "task_cancelled"
