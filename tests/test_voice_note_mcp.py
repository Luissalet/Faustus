"""Exercise the actual voice MCP and STT route without starting a chat or loading a model."""
import base64
import io
import json
import wave

import httpx
import pytest
from fastapi import FastAPI


@pytest.mark.asyncio
async def test_voice_note_preview_and_retry(monkeypatch, tmp_path):
    from mcp.shared.memory import create_connected_server_and_client_session
    from mcp_servers import voice_server
    from routes.stt_routes import setup_stt_routes

    calls = []

    class Speech:
        available = False

        def try_shared_dictation(self, audio, **options):
            return None

        def transcribe(self, audio, **options):
            assert options["include_raw"]
            calls.append((audio, options.get("language_override")))
            return "Continue on the same thread."

    speech = Speech()
    app = FastAPI()
    app.include_router(setup_stt_routes(speech))
    client_type = httpx.AsyncClient
    for key in ("FAUSTUS_TOKEN", "FAUSTUS_TOKEN_FILE", "FAUSTUS_INTERNAL_TOOL_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FAUSTUS_INTERNAL_API_URL", "http://voice.test")
    monkeypatch.setattr(voice_server.httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.ASGITransport(app=app), **kwargs))

    data = io.BytesIO()
    with wave.open(data, "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(3200))
    path = tmp_path / "note.wav"
    path.write_bytes(data.getvalue())
    async with create_connected_server_and_client_session(voice_server.server) as client:
        tools = await client.list_tools()
        schema = next(tool.inputSchema for tool in tools.tools if tool.name == "voice_session")
        assert "transcribe" in schema["properties"]["action"]["enum"]

        async def preview(**args):
            result = await client.call_tool("voice_session", {"action": "transcribe", **args})
            assert not result.isError
            return json.loads(result.content[0].text)

        assert (await preview())["exit_code"] == 1
        assert (await preview(audio_b64="!"))["exit_code"] == 1
        assert (await preview(audio_path=str(path)))["status_code"] == 503
        assert not calls
        speech.available = True
        assert (await preview(audio_path=str(path), language="en"))["text"] == "Continue on the same thread."
        encoded = base64.b64encode(data.getvalue()).decode()
        assert (await preview(audio_b64=encoded))["text"] == "Continue on the same thread."
        assert calls == [(path.read_bytes(), "en"), (path.read_bytes(), "")]
