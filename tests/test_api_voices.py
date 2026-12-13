"""Local API voice catalog, WAV read-aloud and first complete PCM frame."""
import io
import json
import wave
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import src.database as db
import src.settings as config
from routes.tts_routes import setup_tts_routes
from services.tts import api_voice
from services.tts.tts_service import TTSService

URL = "/api/tts/api-voice"


def wav():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", ""))
        stream.writeframes(b"\x01\x00\x02\x00")
    return buffer.getvalue()


class Chunks(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks


@pytest.fixture
def local(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    db.ModelEndpoint.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(db, "SessionLocal", factory)
    with factory() as session:
        session.add(db.ModelEndpoint(id="sample", name="Speech", base_url="http://127.0.0.1:8000/v1"))
        session.commit()
    settings = dict(tts_provider="endpoint:sample", tts_voice="Nora", tts_model="local-tts", tts_speed="1.25")
    monkeypatch.setattr(config, "load_settings", lambda: settings)
    state = SimpleNamespace(settings=settings, session=factory, calls=[], status=200, chunks=[wav()])

    def handler(request):
        state.calls.append(request)
        return httpx.Response(state.status, stream=Chunks(state.chunks), headers={"Location": "https://example.org"})

    monkeypatch.setattr(api_voice, "pinned_transport", lambda ip: httpx.MockTransport(handler))
    app = FastAPI()
    state.tts = TTSService(tmp_path)
    app.include_router(setup_tts_routes(state.tts))
    with TestClient(app) as client:
        state.client = client
        yield state
    engine.dispose()


def test_catalog_is_explicit_and_never_changes_manual_voice(local):
    assert local.client.get("/api/tts/stats").json()["api_format"] == "mp3"
    assert local.client.post(URL, json={"action": "measure"}).status_code == 503
    assert not local.calls
    local.chunks = [b'{"voices":["Luz",', b'"Luz",{"id":"Sol","secret":"ignored"},false,""]}']
    assert local.client.post(URL, json={"action": "voices"}).json() == {"voices": ["Luz", "Sol"]}
    request, = local.calls
    assert request.method == "GET" and request.url.path == "/v1/audio/voices"
    assert not request.content and "authorization" not in request.headers
    assert local.settings["tts_voice"] == "Nora"


def test_wav_real_synthesis_and_measurement_share_the_request(local, monkeypatch):
    local.settings["tts_api_format"] = "wav"
    # Unknown RIFF/data lengths, a header, half a sample, one complete sample, tail.
    audio = wav()
    unknown = audio[:4] + b"\xff"*4 + audio[8:40] + b"\xff"*4 + audio[44:]
    local.chunks = [unknown[:44], unknown[44:45], unknown[45:46], unknown[46:]]
    clock = iter([0, .001, .020, .033, .090, .095])
    with monkeypatch.context() as patch:
        patch.setattr(api_voice, "time", SimpleNamespace(perf_counter=lambda: next(clock)))
        result = local.client.post(URL, json={"action": "measure"})
    assert result.json() == {"first_audio_ms": 33.0, "total_ms": 95.0}
    for _ in range(2):
        reading = local.client.post("/api/tts/synthesize", json={"text": "Lectura"})
        assert reading.headers["content-type"] == "audio/wav" and reading.content == audio
    assert len(local.calls) == 3
    for index, req in enumerate(local.calls):
        assert req.method == "POST" and req.url.path == "/v1/audio/speech"
        assert json.loads(req.content) == {
            "input": "Lectura" if index else api_voice.SAMPLE_TEXT, "response_format": "wav",
            "voice": "Nora", "model": "local-tts", "speed": 1.25}


def test_mp3_remains_default_and_separate_from_wav(local, monkeypatch):
    sent = []

    def post(url, **kwargs):
        sent.append(kwargs["json"])
        return SimpleNamespace(raise_for_status=lambda: None, content=b"ID3mock")

    monkeypatch.setattr(httpx, "post", post)
    assert local.tts.synthesize("hola") == b"ID3mock"
    assert sent[0]["response_format"] == "mp3"
    local.settings["tts_api_format"] = "wav"
    assert local.tts.synthesize("hola") == wav()
    local.settings["tts_api_format"] = "mp3"
    assert local.tts.synthesize("hola") == b"ID3mock"
    assert len(sent) == len(local.calls) == 1


def test_metadata_bytes_are_not_audio(local, monkeypatch):
    audio = wav()
    extra = b"JUNK" + (8).to_bytes(4, "little") + b"metadata"
    local.chunks = [audio[:4] + (len(audio) - 8 + len(extra)).to_bytes(4, "little") + audio[8:36] + extra,
                    audio[36:44], audio[44:]]
    local.settings["tts_api_format"] = "wav"
    clock = iter([0, .010, .025, .060, .065])
    monkeypatch.setattr(api_voice, "time", SimpleNamespace(perf_counter=lambda: next(clock)))
    assert local.client.post(URL, json={"action": "measure"}).json()["first_audio_ms"] == 60


def test_unknown_format_rejected_before_save_or_egress(local, monkeypatch, tmp_path):
    from routes.auth_routes import setup_auth_routes

    monkeypatch.setattr(config, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    with pytest.raises(config.SettingsError):
        config.update_settings({"tts_api_format": "raw"})
    app = FastAPI()
    app.include_router(setup_auth_routes(SimpleNamespace(local_only=True)))
    with TestClient(app) as client:
        assert client.post("/api/auth/settings", json={"tts_api_format": "raw"}).status_code == 400
    local.settings["tts_api_format"] = "raw"
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("unexpected retry"))
    assert local.tts.synthesize("hola") is None
    assert not local.calls


@pytest.mark.parametrize("body", [wav()[:44], wav()[:-1], b"ID3junk", b'{"detail":"sensitive"}'])
def test_bad_audio_is_not_a_measurement_and_never_retries_mp3(local, body, monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: pytest.fail("unexpected retry"))
    local.settings["tts_api_format"] = "wav"
    local.chunks = [body]
    response = local.client.post(URL, json={"action": "measure"})
    assert response.status_code == 503 and "sensitive" not in response.text
    assert local.tts.synthesize("hola") is None
    assert len(local.calls) == 2


@pytest.mark.parametrize("status,body", [(302, b""), (404, b"secret"), (200, b"bad"), (200, b" " * 65537)],
                         ids=["redirect", "absent", "invalid", "oversize"])
def test_no_catalog_or_redirect_still_allows_manual(local, status, body):
    local.status, local.chunks = status, [body]
    response = local.client.post(URL, json={"action": "voices"})
    assert response.status_code == 503 and len(local.calls) == 1
    assert "secret" not in response.text and local.settings["tts_voice"] == "Nora"


@pytest.mark.parametrize("change", [
    {"endpoint_kind": "api"}, {"endpoint_kind": "proxy"}, {"provider_auth_id": "session"},
    {"is_enabled": False}, {"api_key": "enc:dummy"}, {"base_url": "https://example.org/v1", "endpoint_kind": "local"},
    {"base_url": "http://169.254.169.254/v1"}, {"base_url": "http://user@127.0.0.1/v1"},
    {"base_url": "http://127.0.0.1/v1?x=y"}, {"owner": "person"},
])
def test_unsafe_or_private_endpoints_fail_closed(local, monkeypatch, change):
    monkeypatch.setattr(api_voice, "single_user_mode", lambda: False)
    with local.session() as session:
        session.query(db.ModelEndpoint).update(change)
        session.commit()
    local.settings["tts_api_format"] = "wav"
    for action in ("voices", "measure"):
        assert local.client.post(URL, json={"action": action}).status_code == 503
    assert local.tts.synthesize("hola") is None
    assert not local.calls


def test_privacy_and_every_resolved_ip_are_checked(local, monkeypatch):
    def block(component, base):
        raise RuntimeError("sensitive")

    with monkeypatch.context() as patch:
        patch.setattr(api_voice, "assert_outbound", block)
        response = local.client.post(URL, json={"action": "voices"})
        assert response.status_code == 503 and "sensitive" not in response.text
    monkeypatch.setattr(api_voice, "resolve_public", lambda *args: ["127.0.0.1", "8.8.8.8"])
    assert local.client.post(URL, json={"action": "voices"}).status_code == 503
    assert not local.calls


def test_disabled_changed_shared_nonadmin_or_user_supplied_url_never_contacts_provider(local, monkeypatch):
    for field in ("url", "input", "api_key"):
        assert local.client.post(URL, json={"action": "voices", field: "custom"}).status_code == 422
    assert local.client.post(URL, json={"action": "voices", "expected_provider": "endpoint:other"}).status_code == 503
    for patch in ({"tts_enabled": False}, {"tts_shared_enabled": True}, {"tts_provider": "local"}):
        with monkeypatch.context() as context:
            for key, value in patch.items():
                context.setitem(local.settings, key, value)
            assert local.client.post(URL, json={"action": "voices"}).status_code == 503
    monkeypatch.setenv("AUTH_ENABLED", "true")
    assert local.client.post(URL, json={"action": "voices"}).status_code == 403
    assert not local.calls


@pytest.mark.asyncio
async def test_mcp_requires_explicit_action_and_rejects_text(monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session
    from mcp_servers import voice_server

    requests = []
    real_client = httpx.AsyncClient
    for key in ("FAUSTUS_TOKEN", "FAUSTUS_TOKEN_FILE", "FAUSTUS_INTERNAL_TOOL_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FAUSTUS_INTERNAL_API_URL", "http://voice.test")

    def handle(request):
        requests.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"voices": ["Sol"]})

    monkeypatch.setattr(voice_server.httpx, "AsyncClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs))
    async with create_connected_server_and_client_session(voice_server.server) as client:
        assert "voice_api_local" in {tool.name for tool in (await client.list_tools()).tools}
        assert (await client.call_tool("voice_api_local", {"action": "measure", "input": "custom"})).isError
        assert not requests
        result = await client.call_tool("voice_api_local", {"action": "voices"})
        assert json.loads(result.content[0].text) == {"voices": ["Sol"]}
        assert requests == [("POST", URL, {"action": "voices"})]
