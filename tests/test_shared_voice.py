"""Wire-level shared voice tests with a loopback resident double."""

import asyncio
import base64
from contextlib import aclosing
import io
import json
import logging
import re
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
import wave

from fastapi import FastAPI, Request
import httpx
from fastapi.testclient import TestClient
import pytest

from routes.tts_routes import setup_tts_routes
from services.speech_runtime import capabilities
from services.tts.shared_voice import VERSION, SharedVoiceConfig, SharedVoiceUnavailable, effective_provider
from services.tts.tts_service import TTSService


SAMPLE_A = b"\x01\x00\x02\x00"
SAMPLE_B = b"\x03\x00\x04\x00"
VOICE_TOKEN = "qa-synthetic-voice-token"
MESSAGE = "Cuesta 1.500 €. Abre el plano del 27/11."


@pytest.fixture
def resident():
    class Double:
        job = "a" * 32
        reference = "qa-reference-a"
        mode = "speech"
        requests = None
        finish = None

        @property
        def job_path(self):
            return f"/api/voice/jobs/{self.job}"

    double = Double()
    double.finish = Event()
    double.requests = []

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body):
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def record(self, body=None):
            double.requests.append((self.command, self.path, self.headers.get("Authorization"), body))

        def do_POST(self):
            self.record(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if self.path != "/api/voice/speak" or self.headers.get("Authorization") != f"Bearer {VOICE_TOKEN}":
                self.reply(401, {"detail": {"code": "unauthorized"}})
            elif double.mode == "error":
                self.reply(503, {"detail": {"code": "voice_disabled"}})
            else:
                stream = "http://127.0.0.1:9/steal" if double.mode == "wrong_url" else double.job_path + "/stream"
                self.reply(200, {"version": VERSION, "job_id": double.job, "state": "queued", "stream_url": stream})

        def do_GET(self):
            self.record()
            if self.path != double.job_path + "/stream" or self.headers.get("Authorization") != f"Bearer {VOICE_TOKEN}":
                self.reply(401, {"detail": {"code": "unauthorized"}})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()

            def line(body):
                self.wfile.write((json.dumps(body) + "\n").encode("ascii"))
                self.wfile.flush()

            fields = {"version": VERSION, "job_id": double.job}
            try:
                if double.mode == "slow":
                    double.finish.wait(4)
                line({"type": "start", **fields, "encoding": "pcm_s16le", "channels": 1,
                      "sample_rate": 24000, "buffer_frames": 2, "voice_reference": double.reference})
                if double.mode != "empty":
                    line({"type": "audio", "frames": 2, "offset_frames": 0,
                          "data_base64": base64.b64encode(SAMPLE_A).decode("ascii")})
                    if double.mode in {"gated", "idle"}:
                        assert double.finish.wait(4)
                    offset = 0 if double.mode == "repeated" else 2
                    line({"type": "audio", "frames": 2, "offset_frames": offset,
                          "data_base64": base64.b64encode(SAMPLE_B).decode("ascii")})
                line({"type": "end", **fields, "state": "succeeded", "duration_s": 4 / 24000})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def do_DELETE(self):
            self.record()
            assert self.path == double.job_path and self.headers.get("Authorization") == f"Bearer {VOICE_TOKEN}"
            self.reply(200, {"state": "cancelled"})

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        double.url = f"http://127.0.0.1:{server.server_port}"
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        try:
            yield double
        finally:
            double.finish.set()
            server.shutdown()
            worker.join(timeout=2)


@pytest.fixture
def speech(tmp_path, resident, monkeypatch):
    for suffix in ("URL", "TOKEN", "TRANSPORT", "FIRST_PCM_S", "IDLE_S"):
        monkeypatch.delenv(f"FAUSTUS_SHARED_VOICE_{suffix}", raising=False)
    monkeypatch.setenv("FAUSTUS_SHARED_VOICE_FIRST_PCM_S", "0.8")
    monkeypatch.setenv("FAUSTUS_SHARED_VOICE_IDLE_S", "0.55")
    settings = {
        "tts_enabled": True, "tts_provider": "browser", "tts_shared_enabled": True,
        "tts_shared_transport": "direct", "tts_shared_url": resident.url, "tts_shared_token": VOICE_TOKEN,
        "tts_model": "ignored-model", "tts_voice": "ignored-voice", "tts_speed": "2",
    }
    service = TTSService(str(tmp_path / "tts"))
    monkeypatch.setattr(service, "_load_settings", lambda: dict(settings))
    app = FastAPI()

    @app.middleware("http")
    async def qa_owner(request: Request, call_next):
        request.state.current_user = "qa"
        return await call_next(request)

    app.include_router(setup_tts_routes(service))
    with TestClient(app) as client:
        yield client, service, settings


def events(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    return [json.loads(line) for line in response.iter_lines()]


def test_switch_and_legacy_wav(speech, resident, monkeypatch):
    client, service, settings = speech
    caps = client.get("/api/tts/capabilities").json()
    assert caps["provider"] == "shared" and caps["streaming"] and caps["dependency_installed"]
    assert caps["voice"] == caps["model"] == ""
    assert VOICE_TOKEN not in json.dumps(caps)
    assert not resident.requests

    request = {"text": MESSAGE, "language": "es-ES", "expected_provider": "shared"}
    response = client.post("/api/tts/synthesize", json=request)
    assert response.status_code == 200
    with wave.open(io.BytesIO(response.content), "rb") as audio:
        assert audio.getframerate() == 24000 and audio.readframes(4) == SAMPLE_A + SAMPLE_B
    assert not list(service.cache_dir.iterdir())

    settings["tts_shared_enabled"] = False
    assert client.get("/api/tts/capabilities").json()["provider"] == "browser"
    assert events(client.post("/api/tts/stream", json={"text": MESSAGE}))[-1]["reason"] == "speech_provider_changed"
    assert client.post("/api/tts/synthesize", json=request).status_code == 409
    assert len(resident.requests) == 2

    settings.update(tts_shared_enabled=True, tts_enabled=False)
    assert effective_provider(settings) == "disabled" and not service.available
    settings.update(tts_enabled=True, tts_shared_url="", tts_shared_token="")
    assert not capabilities(settings, "tts")["dependency_installed"]
    monkeypatch.setenv("FAUSTUS_SHARED_VOICE_URL", resident.url)
    monkeypatch.setenv("FAUSTUS_SHARED_VOICE_TOKEN", VOICE_TOKEN)
    assert service.available


async def test_first_audio_precedes_completion_and_keeps_raw_text(resident, speech):
    _, service, settings = speech
    resident.mode = "gated"
    config = SharedVoiceConfig.from_settings(settings)
    async with aclosing(service.shared_voice.stream(config, MESSAGE, "es-ES", ("qa", "chat"))) as stream:
        first = await asyncio.wait_for(anext(stream), timeout=3)
        assert first == {"type": "start", "sample_rate": 24000, "buffer_frames": 2}
        frame = await asyncio.wait_for(anext(stream), timeout=3)
        assert frame["offset_frames"] == 0 and base64.b64decode(frame["data_base64"]) == SAMPLE_A
        assert not resident.finish.is_set()
        resident.finish.set()
        last = [event async for event in stream]
    assert [entry["type"] for entry in last] == ["audio", "end"]
    assert last[0]["offset_frames"] == 2 and base64.b64decode(last[0]["data_base64"]) == SAMPLE_B
    assert resident.requests == [
        ("POST", "/api/voice/speak", f"Bearer {VOICE_TOKEN}",
         {"version": VERSION, "text": MESSAGE, "lang": "es-ES", "wait": False}),
        ("GET", resident.job_path + "/stream", f"Bearer {VOICE_TOKEN}", None),
    ]


def test_voice_reference_is_fixed_per_conversation(speech, resident):
    client, _, _ = speech
    request = {"text": MESSAGE, "session_id": "same-chat"}
    assert events(client.post("/api/tts/stream", json=request))[-1]["state"] == "succeeded"
    assert events(client.post("/api/tts/stream", json=request))[-1]["state"] == "succeeded"
    resident.reference = "qa-reference-b"
    assert events(client.post("/api/tts/stream", json=request)) == [
        {"type": "end", "state": "unavailable", "reason": "voice_reference_changed"}
    ]
    assert events(client.post("/api/tts/stream", json={**request, "session_id": "other-chat"}))[-1]["state"] == "succeeded"
    posts = [body for method, _, _, body in resident.requests if method == "POST"]
    assert len(posts) == 4 and all(set(body).isdisjoint({"voice", "engine", "speed"}) for body in posts)


@pytest.mark.parametrize(("mode", "reason", "cancel"), [
    ("error", "voice_disabled", False),
    ("slow", "timeout", True),
    ("idle", "timeout", True),
    ("empty", "empty_voice_audio", False),
    ("repeated", "invalid_voice_stream", True),
    ("wrong_url", "invalid_voice_receipt", True),
])
def test_unavailable_is_text_fallback(speech, resident, caplog, mode, reason, cancel):
    client, _, _ = speech
    resident.mode = mode
    with caplog.at_level(logging.INFO, logger="services.tts.shared_voice"):
        received = events(client.post("/api/tts/stream", json={"text": MESSAGE}))
    assert received[-1] == {"type": "end", "state": "unavailable", "reason": reason}
    assert ("DELETE" in [method for method, _, _, _ in resident.requests]) == cancel
    assert sum(method == "POST" for method, _, _, _ in resident.requests) == 1
    assert "Shared voice unavailable: " + reason in caplog.text
    assert MESSAGE not in caplog.text and VOICE_TOKEN not in caplog.text


def test_connection_refused_leaves_text(speech, monkeypatch):
    client, _, settings = speech
    # Windows may wait for a connection retry before reporting a refusal.
    monkeypatch.setenv("FAUSTUS_SHARED_VOICE_FIRST_PCM_S", "4")
    monkeypatch.setenv("FAUSTUS_SHARED_VOICE_IDLE_S", "4")
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))  # Reserved port with no listening socket.
        settings["tts_shared_url"] = f"http://127.0.0.1:{closed.getsockname()[1]}"
        received = events(client.post("/api/tts/stream", json={"text": MESSAGE}))
    assert received == [{"type": "end", "state": "unavailable", "reason": "service_unreachable"}]


async def test_closing_stream_cancels_current_job(speech, resident):
    _, service, settings = speech
    resident.mode = "gated"
    config = SharedVoiceConfig.from_settings(settings)
    async with aclosing(service.shared_voice.stream(config, MESSAGE)) as stream:
        await anext(stream)
        await anext(stream)
    assert [method for method, _, _, _ in resident.requests] == ["POST", "GET", "DELETE"]


async def test_reference_is_optional_in_current_wire(speech, resident):
    _, service, settings = speech
    resident.reference = None
    config = SharedVoiceConfig.from_settings(settings)
    for _ in range(2):
        frames = [event async for event in service.shared_voice.stream(config, MESSAGE, "en", ("qa", "old-resident"))]
        assert frames[-1] == {"type": "end", "state": "succeeded"}


@pytest.mark.parametrize("entry", ["read-aloud", "spoken-reply"])
async def test_shared_voice_uses_chat_project_privacy(speech, monkeypatch, entry):
    from services import projects
    from src import settings as settings_module

    client, service, settings = speech
    settings["tts_shared_url"] = "https://voice.fixture.invalid"
    resolved = []
    calls = []

    def resolve_project(session_id, owner):
        resolved.append((session_id, owner))
        return {"id": "qa-project", "privacy_profile": "local_only"}

    def unexpected_request(request):
        calls.append(request)
        raise AssertionError("A project-blocked request must stop before HTTP")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(projects, "project_for_session", resolve_project)
    monkeypatch.setattr(settings_module, "get_user_setting", lambda *_: "cloud_allowed")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(
        transport=httpx.MockTransport(unexpected_request), **kw,
    ))

    if entry == "read-aloud":
        result = events(client.post("/api/tts/stream", json={"text": MESSAGE, "session_id": "qa-chat"}))
        assert result == [{"type": "end", "state": "unavailable", "reason": "privacy.blocked_outbound"}]
    else:
        config = SharedVoiceConfig.from_settings(settings)
        with pytest.raises(SharedVoiceUnavailable, match="privacy.blocked_outbound"):
            async for _ in service.shared_voice.stream(config, MESSAGE, "es", ("qa", "qa-chat")):
                pass
    assert resolved == [("qa-chat", "qa")]
    assert not calls


@pytest.mark.parametrize("scenario", ["stream", "cancel", "unknown-app", "nested-code", "ordinary-404", "missing-flow"])
async def test_shared_voice_uses_family_gateway(speech, monkeypatch, scenario):
    _, service, settings = speech
    settings.pop("tts_shared_transport")
    config = SharedVoiceConfig.from_settings(settings)
    assert config.transport == "hub"
    calls = []
    job = "b" * 32
    routes = {app: f"/api/apps/{app}/stream/voice" for app in ("boltagon", "cyrano")}
    app = "cyrano" if scenario == "unknown-app" else "boltagon"
    job_url = routes[app] + f"/jobs/{job}"
    errors = {
        "unknown-app": {"ok": False, "code": "unknown_app", "error": "unknown app"},
        "nested-code": {"detail": {"code": "unknown_app"}},
        "ordinary-404": {"code": "voice_job_not_found"},
        "missing-flow": {"detail": "Not Found"},
    }

    def wire(request):
        assert request.method == "POST"
        assert request.headers["Authorization"] == f"Bearer {VOICE_TOKEN}"
        trace = request.headers["X-Hoard-Trace"]
        assert re.fullmatch(r"[a-f0-9]{32}", trace)
        path = request.url.path
        calls.append((path, trace))
        headers = {"X-Hoard-Trace": trace}
        if path.endswith("/speak"):
            assert request.headers["Content-Type"] == "application/json"
            assert json.loads(request.content) == {
                "version": VERSION, "text": MESSAGE, "lang": "es-ES", "wait": False,
            }
            if path == routes["boltagon"] + "/speak" and scenario in errors:
                return httpx.Response(404, json=errors[scenario], headers=headers)
            assert path == routes[app] + "/speak"
            receipt = {"version": VERSION, "job_id": job, "state": "queued"}
            if scenario != "cancel":
                receipt["stream_url"] = f"/api/voice/jobs/{job}/stream"
            return httpx.Response(200, json=receipt, headers=headers)

        assert request.content == b"" and "content-type" not in request.headers
        if path == job_url + "/cancel":
            return httpx.Response(200, json={"state": "cancelled"}, headers=headers)

        assert path == job_url + "/stream"
        start = {"type": "start", "version": VERSION, "job_id": job, "encoding": "pcm_s16le",
                 "sample_rate": 24000, "channels": 1, "buffer_frames": 2}
        frame = {"type": "audio", "offset_frames": 0, "frames": 2, "data_base64": base64.b64encode(SAMPLE_A).decode("ascii")}
        end = {"type": "end", "version": VERSION, "job_id": job, "state": "succeeded"}
        return httpx.Response(200, text="".join(json.dumps(event) + "\n" for event in [start, frame, end]),
                              headers={**headers, "Content-Type": "application/x-ndjson"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(wire), **kw))
    failure = {"nested-code": "unknown_app", "ordinary-404": "voice_job_not_found", "missing-flow": "http_404"}
    async with aclosing(service.shared_voice.stream(config, MESSAGE, "es-ES")) as stream:
        if scenario in failure:
            with pytest.raises(SharedVoiceUnavailable, match=failure[scenario]):
                await anext(stream)
        else:
            assert (await anext(stream))["type"] == "start"
            assert base64.b64decode((await anext(stream))["data_base64"]) == SAMPLE_A
            if scenario == "stream":
                assert await anext(stream) == {"type": "end", "state": "succeeded"}

    expected = [routes["boltagon"] + "/speak"]
    if scenario == "unknown-app":
        expected.append(routes["cyrano"] + "/speak")
    if scenario not in failure:
        expected.append(job_url + "/stream")
    if scenario in {"cancel", "unknown-app"}:
        expected.append(job_url + "/cancel")
    assert [path for path, _ in calls] == expected
    assert len({trace for _, trace in calls}) == 1

    monkeypatch.setenv("FAUSTUS_SHARED_VOICE_TRANSPORT", "direct")
    assert SharedVoiceConfig.from_settings(settings).transport == "direct"


async def test_unsupported_locale_never_uses_another_renderer(speech, resident):
    _, service, settings = speech
    with pytest.raises(SharedVoiceUnavailable, match="unsupported_voice_language"):
        async for _ in service.shared_voice.stream(SharedVoiceConfig.from_settings(settings), MESSAGE, "fr"):
            pass
    assert not resident.requests
