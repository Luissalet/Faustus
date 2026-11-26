"""Exercise the free-dictation contract through the normal Faustus routes."""
import base64

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from routes import dictation_routes
from routes.stt_routes import setup_stt_routes
from routes.voice_stream_routes import setup_voice_stream_routes
from services.voice_stream import VoiceSessionManager
from services.stt import natural_dictation
from services.stt.stt_service import STTService
from src import constants, dictation_paste, dictation_vocabulary, family_services
from src.hoard_link import _famsvc


VERSION = "cyrano.dictation/v0"
RAW = "Eh, visita a Marcos, no, mejor a freya."
CLEAN = "Visita a freya."
FINAL = "Visita a Freyja."
PROJECT = "fiction"
OWNER = "writer"
AUDIO = {"file": ("voice.webm", b"recording", "audio/webm")}


def understood(text, clean=CLEAN, **overrides):
    return {
        "version": VERSION, "raw_transcript": text, "text_clean": clean,
        "fields": {}, "edits": [], "changed": [], "missing": [], "ambiguous": [], "is_final": True,
        "timings_ms": {"transcription": None, "rules": 1, "validation": 1, "total": 2},
        **overrides,
    }


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(family_services, "configure", lambda: {"hub_url": "http://testclient"})
    monkeypatch.setattr(dictation_routes, "owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(dictation_paste, "IS_WINDOWS", True)
    dictation_vocabulary.put_vocabulary("freya", "Freya Global", owner=OWNER)
    dictation_vocabulary.put_vocabulary("freya", "Freyja", owner=OWNER, project=PROJECT)
    dictation_vocabulary.put_vocabulary("nombre", "Otra persona", owner="other", project=PROJECT)
    service = STTService()
    settings = {"stt_provider": "local", "stt_enabled": True, "stt_language": "es", "stt_model": "base"}
    monkeypatch.setattr(service, "_load_settings", lambda: settings)
    app = FastAPI()

    @app.middleware("http")
    async def set_user(request: Request, call_next):
        request.state.current_user = OWNER
        return await call_next(request)

    app.include_router(setup_stt_routes(service))
    app.include_router(dictation_routes.setup_dictation_routes(service))
    app.include_router(setup_voice_stream_routes(VoiceSessionManager(stt=service, tts=None)))
    return TestClient(app, base_url="http://testclient"), service, settings


def test_studio_uses_recognition_hints_and_saves_both_versions(setup, monkeypatch):
    client, service, _ = setup
    calls = []

    def shared(owner, tool, args, *, timeout_s):
        assert owner == _famsvc.owner_of("dictation")
        calls.append((tool, args))
        if tool == "speech_transcribe":
            return {"ok": True, "data": {"text": RAW, "language": "es", "engine": "faster-whisper"}}
        return {"ok": True, "data": understood(args["text"])}

    def unexpected(*args, **kwargs):
        pytest.fail("Common dictation should not load the reserve recognizer or editor")

    monkeypatch.setattr(_famsvc, "call_tool", shared)
    monkeypatch.setattr(service, "_get_whisper", unexpected)
    monkeypatch.setattr(natural_dictation, "_polish", unexpected)

    with client:
        capture = client.post("/api/stt/transcribe", files=AUDIO, data={
            "natural": True, "project": PROJECT, "expected_provider": "local", "language": "auto",
        }).json()
        assert capture["raw_text"] == RAW
        assert capture["language"] == "es"
        response = client.post("/api/stt/polish", json={
            "text": capture["text"], "raw_text": capture["raw_text"], "language": capture["language"], "project": PROJECT,
        })
        assert response.status_code == 200
        result = response.json()
        assert (result["raw_text"], result["text"], result["source"]) == (RAW, FINAL, "dictation")
        history = client.get("/api/dictation/history", params={"project": PROJECT}).json()["entries"]
        assert len(history) == 1
        assert (history[0]["id"], history[0]["raw_text"], history[0]["text"]) == (result["id"], RAW, FINAL)
        assert client.get("/api/dictation/history").json()["entries"] == []

    assert calls == [
        ("speech_transcribe", {
            "audio": {"mime_type": "audio/webm", "data_base64": base64.b64encode(b"recording").decode()},
            "language": "auto", "vocabulary": ["Freyja"], "fallback": False, "timeout_s": 6,
        }),
        ("dictation_understand", {
            "version": VERSION, "text": capture["text"], "language": "es", "vocabulary": ["Freyja"],
        }),
    ]


@pytest.mark.parametrize("cleaned,attempted", [(CLEAN, True), ("", False)])
def test_desktop_preserves_speech_before_paste_or_when_all_fillers(setup, monkeypatch, cleaned, attempted):
    client, _, _ = setup
    raw = RAW if cleaned else "Eh, em"
    calls = []

    def shared(owner, tool, args, *, timeout_s):
        assert args["vocabulary"] == ["Freyja"]
        if tool == "speech_transcribe":
            return {"ok": True, "data": {"text": raw, "language": "es"}}
        return {"ok": True, "data": understood(args["text"], cleaned)}

    def paste(text, **kwargs):
        history = dictation_vocabulary.history(OWNER, PROJECT)
        assert (history[0]["text"], history[0]["raw_text"]) == (text, raw)
        calls.append(text)
        raise OSError("Target closed")

    monkeypatch.setattr(_famsvc, "call_tool", shared)
    monkeypatch.setattr(dictation_paste, "paste_text", paste)
    with client:
        response = client.post("/api/dictation/transcribe-and-paste", files=AUDIO, data={"project": PROJECT})
        assert response.status_code == 200
        result = response.json()
        assert not result["pasted"]
        assert result["raw_text"] == raw
        assert result["text"] == (FINAL if attempted else "")
        assert bool(result.get("recoverable")) is attempted
        assert calls == ([FINAL] if attempted else [])
        assert dictation_vocabulary.history(OWNER, PROJECT)[0]["id"] == result["id"]


@pytest.mark.parametrize("failure", ["offline", "incompatible", "invalid", "unsafe", "english"])
def test_cleanup_falls_back_to_current_editor(setup, monkeypatch, failure):
    client, _, _ = setup
    original = "No borres las notas de freya -12."
    result = understood(original, original)
    if failure == "incompatible":
        result["version"] = "unexpected"
    elif failure == "invalid":
        result["warnings"] = 1
    elif failure == "unsafe":
        result["text_clean"] = original.replace("-12", "12")
    elif failure == "english":
        result["warnings"] = ["unsupported_rules_language"]
    monkeypatch.setattr(_famsvc, "call_tool", lambda *a, **kw: {"ok": failure != "offline", "data": result})
    edited = []

    async def legacy(text, mode, draft, **kwargs):
        edited.append((text, mode, draft))
        return {"text": text, "raw_text": text, "status": "unchanged", "model": "configured"}

    monkeypatch.setattr(natural_dictation, "_polish", legacy)
    with client:
        response = client.post("/api/stt/polish", json={
            "text": original, "project": PROJECT, "language": "en-US" if failure == "english" else "es-ES",
        })
        assert response.status_code == 200
        assert response.json()["raw_text"] == original
        assert response.json()["text"] == "No borres las notas de Freyja -12."
        assert response.json()["model"] == "configured"
    assert edited == [(original, "clean", "")]


def test_streaming_dictation_preserves_the_raw_transcript(setup, monkeypatch):
    client, _, _ = setup
    seen = []

    def shared(owner, tool, args, *, timeout_s):
        seen.append((tool, args["language"], args["vocabulary"]))
        assert args["audio"]["mime_type"] == "audio/wav"
        assert base64.b64decode(args["audio"]["data_base64"]).startswith(b"RIFF")
        return {"ok": True, "data": {"text": RAW, "language": "es"}}

    monkeypatch.setattr(_famsvc, "call_tool", shared)
    with client:
        session = client.post("/api/voice/sessions", json={
            "session_id": "fixture", "send_mode": "client", "partials": False,
        }).json()
        stream = f"/api/voice/sessions/{session['id']}/stream?token={session['token']}"
        with client.websocket_connect(stream) as ws:
            ws.receive_json()
            ws.send_json({"type": "utterance_start", "dictation_project": PROJECT})
            ws.send_bytes(b"\x01\x00" * 4800)
            ws.send_json({"type": "utterance_end"})
            for _ in range(8):
                event = ws.receive_json()
                if event.get("final"):
                    break
            assert event["type"] == "transcript" and event["raw_text"] == RAW and event["language"] == "es"
    assert seen == [("speech_transcribe", "auto", ["Freyja"])]


@pytest.mark.parametrize("kind", ["app_missing", "timeout", "app_down", "tool_missing"])
def test_adapter_tries_the_previous_id_only_for_an_unknown_app(setup, monkeypatch, kind):
    calls = []

    def shared(app, tool, args, *, timeout_s):
        calls.append(app)
        return {"ok": False, "kind": kind} if len(calls) == 1 else {"ok": True, "data": {"text_clean": "Vale"}}

    monkeypatch.setattr(_famsvc, "call_tool", shared)
    result = family_services.dictation("dictation_understand", {"text": "Vale"}, owner=OWNER, timeout_s=2)
    if kind == "app_missing":
        assert calls == ["boltagon", "cyrano"] and result == {"text_clean": "Vale"}
    else:
        assert calls == ["boltagon"] and result is None


def test_dictation_agent_token_can_clean_and_recover_with_sessions_scope():
    from core.authz import api_token_allowed

    assert api_token_allowed("POST", "/api/stt/polish", ["sessions"])[0]
    assert api_token_allowed("DELETE", "/api/dictation/history/entry", ["sessions"])[0]
    assert not api_token_allowed("POST", "/api/stt/polish", ["chat"])[0]
    assert not api_token_allowed("POST", "/api/dictation/transcribe-and-paste", ["sessions"])[0]


def test_desktop_cleanup_receives_the_configured_language_of_an_endpoint(setup, monkeypatch):
    client, service, settings = setup
    original = "Um, visit freya."
    settings.update(stt_provider="endpoint:fixture", stt_language="en")
    monkeypatch.setattr(service, "_transcribe_api", lambda audio, endpoint, model, language: original)
    monkeypatch.setattr(dictation_paste, "paste_text", lambda *args, **kwargs: {})
    seen = []

    def shared(app, tool, args, *, timeout_s):
        seen.append((tool, args["language"]))
        return {"ok": True, "data": understood(original, original, warnings=["unsupported_rules_language"])}

    async def legacy(text, mode, draft, **kwargs):
        return {"text": "Visit freya.", "raw_text": text, "status": "edited"}

    monkeypatch.setattr(_famsvc, "call_tool", shared)
    monkeypatch.setattr(natural_dictation, "_polish", legacy)
    with client:
        response = client.post("/api/dictation/transcribe-and-paste", files=AUDIO, data={"project": PROJECT})
        assert response.status_code == 200
        assert response.json()["pasted"] and response.json()["text"] == "Visit Freyja."
        assert response.json()["raw_text"] == original
    assert seen == [("dictation_understand", "en")]


@pytest.mark.parametrize("provider", ["local", "command"])
def test_audio_uses_configured_reserve_and_preserves_provider_pin(setup, monkeypatch, provider):
    client, service, settings = setup
    settings["stt_provider"] = provider
    service_calls, legacy_calls = [], []
    monkeypatch.setattr(_famsvc, "call_tool", lambda *a, **kw: service_calls.append(a) or {"ok": False})
    monkeypatch.setattr(STTService, "available", property(lambda _: True))

    def legacy(audio, **kwargs):
        legacy_calls.append((audio, kwargs))
        return "Texto de reserva"

    monkeypatch.setattr(service, "transcribe", legacy)
    with client:
        assert client.post("/api/stt/transcribe", data={
            "natural": True, "expected_provider": "endpoint:changed",
        }, files=AUDIO).status_code == 409
        assert service_calls == legacy_calls == []
        assert client.post("/api/stt/transcribe", data={
            "natural": True, "expected_provider": provider,
        }, files=AUDIO).json()["text"] == "Texto de reserva"

    assert len(service_calls) == int(provider == "local")
    assert legacy_calls[0][0] == b"recording"
    assert legacy_calls[0][1]["expected_provider"] == provider
