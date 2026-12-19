"""Resuming a run that finished during a cut still delivers its last events."""
import ast
import asyncio
import json
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from src import agent_runs, api_version


def _frame(kind, **fields):
    return "data: " + json.dumps({"type": kind, **fields}) + "\n\n"


def _route(name, **bindings):
    # The shipped function body, without importing the whole app.
    source = Path("routes/chat_routes.py")
    module = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    (function,) = [node for node in ast.walk(module) if isinstance(node, ast.AsyncFunctionDef) and node.name == name]
    function.decorator_list = []
    namespace = {**globals(), **bindings}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), namespace)
    return namespace[name]


def _finished_run(monkeypatch):
    run = agent_runs._Run()
    agent_runs._publish(run, _frame("delta", content="last fragment"))
    agent_runs._publish(run, "data: [DONE]\n\n")
    run.status = "done"
    monkeypatch.setitem(agent_runs._RUNS, "resume-qa", run)
    return run


async def _get(params):
    app = FastAPI()
    app.get("/api/chat/resume/{session_id}")(_route("chat_resume", _verify_session_owner=lambda *_: None))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://resume.invalid") as client:
        return await client.get("/api/chat/resume/resume-qa", params=params)


def test_finished_run_named_by_id_replays_its_last_events(monkeypatch):
    run = _finished_run(monkeypatch)
    response = asyncio.run(_get({"cursor": 0, "run_id": run.run_id}))
    assert response.status_code == 200
    assert "last fragment" in response.text and "[DONE]" in response.text


def test_finished_run_without_its_id_is_not_resumed(monkeypatch):
    run = _finished_run(monkeypatch)
    assert asyncio.run(_get({"cursor": 0})).status_code == 404
    assert asyncio.run(_get({"cursor": 0, "run_id": "0" * 32})).status_code == 404
