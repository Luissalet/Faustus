"""Native MCP start exposes the same optional context/wake options as the API."""
import asyncio
import importlib.util
import json
from pathlib import Path

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

spec = importlib.util.spec_from_file_location("voice_mcp_options", Path(__file__).resolve().parents[1] / "mcp_servers/voice_server.py")
voice = importlib.util.module_from_spec(spec)
spec.loader.exec_module(voice)


@pytest.mark.parametrize("options,hint,wake", [({}, "", False),
    ({"language_hint": "es", "wake_word": True}, "es", True),
    ({"language_hint": "en", "wake_word": False}, "en", False)])
def test_mcp_start_forwards_optional_context_and_wake(options, hint, wake):
    seen = []

    def handle(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "voice-1", "token": "private", "stream_url": "/stream"})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await voice._voice_session(client, {"action": "start", "session_id": "sid", **options})

    assert asyncio.run(scenario()) == {"id": "voice-1"}
    assert seen[0]["language"] == "auto" and seen[0]["language_hint"] == hint
    assert seen[0]["wake_word"] is wake and seen[0]["send_mode"] == "server"
    tool = next(t for t in voice.TOOLS if t.name == "voice_session")
    assert tool.inputSchema["properties"]["language_hint"]["enum"] == ["es", "en"]
    assert tool.inputSchema["properties"]["wake_word"]["type"] == "boolean"


@pytest.mark.asyncio
async def test_dictation_workspace_clean_and_returned_undo(monkeypatch):
    raw = "Check the MCP and the GPU, um, tomorrow."
    final = "Check the MCP and the GPU tomorrow."
    requests = []
    real_client = httpx.AsyncClient
    monkeypatch.setenv("FAUSTUS_INTERNAL_API_URL", "http://voice-mcp.test")
    monkeypatch.setenv("FAUSTUS_TOKEN", "fixture-token")

    def handle(request):
        requests.append((request.method, request.url.path, request.content))
        assert request.headers["Authorization"] == "Bearer fixture-token"
        if request.method == "POST":
            return httpx.Response(200, json={"id": "dictation-1", "raw_text": raw, "text": final})
        return httpx.Response(200, json={"deleted": True})

    monkeypatch.setattr(voice.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    async with create_connected_server_and_client_session(voice.server) as client:
        tool = next(t for t in (await client.list_tools()).tools if t.name == "dictation_workspace")
        assert "clean" in tool.inputSchema["properties"]["action"]["enum"]
        clean = await client.call_tool("dictation_workspace", {
            "action": "clean", "text": raw, "project": "voice-fixture",
        })
        assert not clean.isError
        clean_result = json.loads(clean.content[0].text)
        assert (clean_result["raw_text"], clean_result["text"]) == (raw, final)
        undo = await client.call_tool("dictation_workspace", clean_result["undo"])
        assert not undo.isError
        assert json.loads(undo.content[0].text) == {"deleted": True}

    assert [(method, path) for method, path, _ in requests] == [
        ("POST", "/api/stt/polish"), ("DELETE", "/api/dictation/history/dictation-1"),
    ]
    assert json.loads(requests[0][2]) == {"text": raw, "project": "voice-fixture"}


@pytest.mark.asyncio
async def test_dictation_workspace_revise_returns_warnings_without_history(monkeypatch):
    response = {"text": "La sala está lista.", "status": "unchanged", "warnings": ["edit_sentence_delete_disabled"]}
    real_client = httpx.AsyncClient
    monkeypatch.setenv("FAUSTUS_INTERNAL_API_URL", "http://voice-mcp.test")

    def handle(request):
        assert request.method == "POST" and request.url.path == "/api/stt/polish"
        assert json.loads(request.content) == {
            "mode": "revise", "text": "Borra la última frase", "draft": response["text"], "language": "es-ES",
        }
        return httpx.Response(200, json=response)

    monkeypatch.setattr(voice.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    async with create_connected_server_and_client_session(voice.server) as client:
        reply = await client.call_tool("dictation_workspace", {
            "action": "revise", "text": "Borra la última frase", "draft": response["text"], "language": "es-ES",
        })
        assert not reply.isError
        assert json.loads(reply.content[0].text) == response
