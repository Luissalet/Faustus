"""Exercise the free-dictation contract through the normal Faustus routes."""
import base64
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from routes import dictation_routes, stt_routes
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


@pytest.mark.parametrize("natural", [True, False])
def test_audio_transcribe_cleans_spoken_corrections_only_in_natural_mode(setup, monkeypatch, natural):
    client, service, _ = setup
    raw = "Nos vemos el martes, no, el miércoles a las cinco."
    clean = "Nos vemos el miércoles a las cinco."
    calls = []

    def shared(owner, tool, args, *, timeout_s):
        calls.append(tool)
        if tool == "speech_transcribe":
            return {"ok": True, "data": {"text": raw, "language": "es"}}
        assert tool == "dictation_understand"
        assert args["text"] == raw
        assert args["language"] == "es"
        assert args["vocabulary"] == ["Freyja"]
        return {"ok": True, "data": understood(raw, clean)}

    def unexpected(*args, **kwargs):
        pytest.fail("The transcript must come from the fixture")

    monkeypatch.setattr(_famsvc, "call_tool", shared)
    monkeypatch.setattr(natural_dictation, "_polish", unexpected)
    monkeypatch.setattr(STTService, "available", property(lambda _: True))
    monkeypatch.setattr(service, "_raw_segments_local", lambda *args: [{"text": raw}])

    response = client.post("/api/stt/transcribe", files=AUDIO, data={
        "natural": natural, "expected_provider": "local", "language": "es-ES", "project": PROJECT,
    })
    assert response.status_code == 200
    result = response.json()
    assert result["text"] == (clean if natural else raw)
    if natural:
        assert result["raw_text"] == raw
        assert result["language"] == "es"
        assert result["stt_source"] == "dictation"
    else:
        assert "raw_text" not in result
    assert calls == (["speech_transcribe", "dictation_understand"] if natural else [])
    assert dictation_vocabulary.history(OWNER, PROJECT) == []


def test_audio_server_ms_excludes_natural_cleanup(setup, monkeypatch):
    client, service, _ = setup
    clock = 1.0
    monkeypatch.setattr(stt_routes, "time", SimpleNamespace(perf_counter=lambda: clock))

    def recognize(audio, *, metadata, **kwargs):
        nonlocal clock
        clock += 0.125
        metadata.update(raw_text=RAW, language="es", stt_source="dictation")
        return RAW

    async def slow_polish(text, **kwargs):
        nonlocal clock
        assert text == RAW
        clock += 2.0
        return {"text": FINAL}

    monkeypatch.setattr(service, "try_shared_dictation", recognize)
    monkeypatch.setattr(natural_dictation, "polish", slow_polish)

    response = client.post("/api/stt/transcribe", files=AUDIO, data={"natural": True})
    assert response.status_code == 200
    assert response.json()["text"] == FINAL
    assert response.json()["server_ms"] == 125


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
            "natural": True, "defer_cleanup": True, "project": PROJECT, "expected_provider": "local",
            "language": "auto",
        }).json()
        assert capture["raw_text"] == RAW
        assert capture["language"] == "es"
        assert [tool for tool, _ in calls] == ["speech_transcribe"]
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


@pytest.mark.parametrize("warning", ["edit_sentence_delete_disabled", "edit_target_ambiguous", "edit_target_missing"])
def test_spoken_revision_preserves_draft_and_typed_warning(setup, monkeypatch, warning):
    client, _, _ = setup
    draft = "🧭 El martes.\nLa reunión queda confirmada. "
    instruction = "Borra la última frase"

    def shared(owner, tool, args, *, timeout_s):
        assert tool == "dictation_understand"
        assert args["context"] == {"draft": draft, "edit_mode": "command"}
        return {"ok": True, "data": understood(instruction, "", warnings=[warning])}

    async def unexpected(*args, **kwargs):
        pytest.fail("An edit warning must stop revision without reaching the reserve editor")

    monkeypatch.setattr(_famsvc, "call_tool", shared)
    monkeypatch.setattr(natural_dictation, "_polish", unexpected)
    response = client.post("/api/stt/polish", json={
        "mode": "revise", "draft": draft, "text": instruction, "language": "es-ES",
    })
    assert response.status_code == 200
    assert response.json() == {
        "text": draft, "raw_text": instruction, "status": "unchanged", "source": "dictation",
        "warnings": [warning],
    }
    assert client.get("/api/dictation/history").json()["entries"] == []


@pytest.mark.parametrize("invalid", [False, True])
def test_spoken_revision_checks_offsets_against_draft_snapshot(setup, monkeypatch, invalid):
    client, _, _ = setup
    draft = " 🧭 El martes.\n"
    instruction = "Cambia martes por jueves"
    start = draft.index("martes")
    edits = [{"op": "replace", "start": start, "end": start + len("martes"), "text": "jueves"}]
    if invalid:
        edits.append({"op": "replace", "start": start + 1, "end": start + 3, "text": ""})
    monkeypatch.setattr(_famsvc, "call_tool", lambda *a, **kw: {
        "ok": True, "data": understood(instruction, "", edits=edits),
    })
    response = client.post("/api/stt/polish", json={
        "mode": "revise", "draft": draft, "text": instruction, "language": "es-ES",
    })
    assert response.status_code == 200
    result = response.json()
    assert result["text"] == (draft if invalid else " 🧭 El jueves.\n")
    assert result["status"] == ("fallback" if invalid else "edited")
    assert result["source"] == "dictation"


@pytest.mark.parametrize("warning", [None, "edit_unrecognized"])
def test_spoken_revision_keeps_the_existing_editor_as_reserve(setup, monkeypatch, warning):
    client, _, _ = setup
    draft = "La sala está lista."
    instruction = "Hazlo más natural"
    monkeypatch.setattr(_famsvc, "call_tool", lambda *a, **kw: {
        "ok": warning is not None, "data": understood(instruction, "", warnings=[warning]),
    })

    async def legacy(text, mode, snapshot, **kwargs):
        assert (text, mode, snapshot) == (instruction, "revise", draft)
        return {"text": "La sala ya está lista.", "status": "edited"}

    monkeypatch.setattr(natural_dictation, "_polish", legacy)
    response = client.post("/api/stt/polish", json={
        "mode": "revise", "draft": draft, "text": instruction, "language": "es-ES",
    })
    assert response.json() == {"text": "La sala ya está lista.", "status": "edited"}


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


@pytest.mark.parametrize("failure", ["offline", "incompatible", "invalid", "unsafe"])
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
    monkeypatch.setattr(_famsvc, "call_tool", lambda *a, **kw: {"ok": failure != "offline", "data": result})
    edited = []

    async def legacy(text, mode, draft, **kwargs):
        edited.append((text, mode, draft))
        return {"text": text, "raw_text": text, "status": "unchanged", "model": "configured"}

    monkeypatch.setattr(natural_dictation, "_polish", legacy)
    with client:
        response = client.post("/api/stt/polish", json={
            "text": original, "project": PROJECT, "language": "es-ES",
        })
        assert response.status_code == 200
        assert response.json()["raw_text"] == original
        assert response.json()["text"] == "No borres las notas de Freyja -12."
        assert response.json()["model"] == "configured"
    assert edited == [(original, "clean", "")]


@pytest.mark.parametrize("raw,cleaned,expected", [
    ("Revisa el MCP y la API con la GPU antes del PDF.", "Revisa el mcp y la api con la gpu antes del pdf.",
     "Revisa el MCP y la API con la GPU antes del PDF."),
    ("Usa la IA para el SQL y el JSON en el PDF.", "Usa la ia para el sql y el json en el pdf.",
     "Usa la IA para el SQL y el JSON en el PDF."),
    ("API key rotada, LLM listo.", "Api key rotada, llm listo.", "API key rotada, LLM listo."),
    ("OK vale, hablamos por la ONU y la TV.", "Ok vale, hablamos por la onu y la tv.",
     "OK vale, hablamos por la ONU y la TV."),
    ("Habla con FREYA sobre NASA.", "Habla con freya sobre nasa.", "Habla con Freyja sobre NASA."),
    ("Pásame el ARCHIVO de la oficina DE Luis.", "Pásame el archivo de la oficina de Luis.",
     "Pásame el ARCHIVO de la oficina DE Luis."),
    ("Usa MCP y MCP.", "Usa mcp y MCP.", "Usa MCP y MCP."),
    ("Necesito diez, no veinte, de esos tornillos.", "Necesito veinte, de esos tornillos.",
     "Necesito diez, no veinte, de esos tornillos."),
    ("Mándalo a Pedro no a Pablo.", "Mándalo a Pablo.", "Mándalo a Pedro no a Pablo."),
])
def test_shared_cleanup_rejects_changes_to_uppercase_words_or_exclusions(setup, monkeypatch, raw, cleaned, expected):
    client, _, _ = setup
    monkeypatch.setattr(_famsvc, "call_tool", lambda *a, **kw: {"ok": True, "data": understood(raw, cleaned)})

    async def legacy(text, mode, draft, **kwargs):
        assert (text, mode, draft) == (raw, "clean", "")
        return {"text": text, "raw_text": text, "status": "unchanged", "model": "configured"}

    monkeypatch.setattr(natural_dictation, "_polish", legacy)
    response = client.post("/api/stt/polish", json={"text": raw, "project": PROJECT, "language": "es"})
    assert response.status_code == 200
    data = response.json()
    assert (data["raw_text"], data["text"], data["model"]) == (raw, expected, "configured")
    assert "source" not in data


@pytest.mark.parametrize("language", [None, "", "auto", "en-US"])
def test_cleanup_without_confirmed_spanish_uses_the_existing_editor(setup, monkeypatch, language):
    client, _, _ = setup
    original = "Check the MCP and the GPU, um, tomorrow."
    final = "Check the MCP and the GPU tomorrow."

    def unexpected(*args, **kwargs):
        pytest.fail("No Spanish rules should be called without a Spanish language tag")

    async def legacy(text, mode, draft, **kwargs):
        assert (text, mode, draft) == (original, "clean", "")
        return {"text": final, "raw_text": text, "status": "edited"}

    monkeypatch.setattr(_famsvc, "call_tool", unexpected)
    monkeypatch.setattr(natural_dictation, "_polish", legacy)
    body = {"text": original}
    if language is not None:
        body["language"] = language
    result = client.post("/api/stt/polish", json=body).json()
    assert (result["raw_text"], result["text"]) == (original, final)


@pytest.mark.parametrize("original,edited", [
    ("Quiero quiero reservar una mesa.", "Quiero reservar una mesa."),
    ("Voy a la tienda, a la tienda, a comprar pan.", "Voy a la tienda a comprar pan."),
    ("Son diez dólares, no, veinte.", "Son veinte."),
    ("Nos vemos el martes el miércoles.", "Nos vemos el miércoles."),
])
def test_unchanged_longer_spanish_dictation_still_uses_the_editor(setup, monkeypatch, original, edited):
    client, _, _ = setup
    monkeypatch.setattr(_famsvc, "call_tool", lambda *a, **kw: {"ok": True, "data": understood(original, original)})

    async def legacy(text, mode, draft, **kwargs):
        assert (text, mode, draft) == (original, "clean", "")
        return {"text": edited, "raw_text": text, "status": "edited", "model": "configured"}

    monkeypatch.setattr(natural_dictation, "_polish", legacy)
    result = client.post("/api/stt/polish", json={"text": original, "language": "es-ES"}).json()
    assert (result["raw_text"], result["text"], result["model"]) == (original, edited, "configured")


@pytest.mark.parametrize("original,cleaned,expected", [
    ("Ya está.", "Ya está.", "Ya está."),
    ("Eh, quiero reservar, em, una mesa para cuatro.", "quiero reservar, una mesa para cuatro.",
     "Quiero reservar una mesa para cuatro."),
    ("Compra leche nueva línea pan punto y aparte gracias.", "Compra leche\npan.\n\ngracias.",
     "Compra leche\npan.\n\nGracias."),
    ("Eh, la API sigue lista.", "la API sigue lista.", "La API sigue lista."),
    ("Eh, archivo.py sigue aquí.", "archivo.py sigue aquí.", "archivo.py sigue aquí."),
    ("Primero prepara el proyecto.\n\nnpm install, eh, y luego compila.",
     "Primero prepara el proyecto.\n\nnpm install y luego compila.",
     "Primero prepara el proyecto.\n\nnpm install y luego compila."),
])
def test_short_or_meaningfully_cleaned_spanish_keeps_the_rules_result(setup, monkeypatch, original, cleaned, expected):
    client, _, _ = setup
    monkeypatch.setattr(_famsvc, "call_tool", lambda *a, **kw: {"ok": True, "data": understood(original, cleaned)})

    async def unexpected(*args, **kwargs):
        pytest.fail("The existing editor is unnecessary for this rules result")

    monkeypatch.setattr(natural_dictation, "_polish", unexpected)
    result = client.post("/api/stt/polish", json={"text": original, "language": "es-ES"}).json()
    assert (result["raw_text"], result["text"], result["source"]) == (original, expected, "dictation")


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


def test_dictation_works_with_a_catalog_from_before_the_registration(setup, monkeypatch):
    calls = []
    monkeypatch.setattr(_famsvc, "owner_of", lambda key: key)

    def shared(app, tool, args, *, timeout_s):
        calls.append(app)
        return {"ok": True, "data": understood("Vale.", "Vale.")}

    monkeypatch.setattr(_famsvc, "call_tool", shared)
    result = family_services.dictation("dictation_understand", {"text": "Vale."}, owner=OWNER, timeout_s=2)
    assert calls == ["boltagon"]
    assert result["text_clean"] == "Vale."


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
    def shared(app, tool, args, *, timeout_s):
        pytest.fail("An English endpoint's transcript should skip Spanish rules")

    async def legacy(text, mode, draft, **kwargs):
        return {"text": "Visit freya.", "raw_text": text, "status": "edited"}

    monkeypatch.setattr(_famsvc, "call_tool", shared)
    monkeypatch.setattr(natural_dictation, "_polish", legacy)
    with client:
        response = client.post("/api/dictation/transcribe-and-paste", files=AUDIO, data={"project": PROJECT})
        assert response.status_code == 200
        assert response.json()["pasted"] and response.json()["text"] == "Visit Freyja."
        assert response.json()["raw_text"] == original


@pytest.mark.parametrize("provider", ["local", "command"])
def test_audio_uses_configured_reserve_and_preserves_provider_pin(setup, monkeypatch, provider):
    client, service, settings = setup
    settings["stt_provider"] = provider
    service_calls, legacy_calls = [], []
    monkeypatch.setattr(_famsvc, "call_tool", lambda *a, **kw: service_calls.append(a) or {"ok": False})
    monkeypatch.setattr(STTService, "available", property(lambda _: True))

    async def unexpected(*args, **kwargs):
        pytest.fail("Deferred dictation must skip the editor")

    def legacy(audio, **kwargs):
        legacy_calls.append((audio, kwargs))
        return "Texto de reserva"

    monkeypatch.setattr(natural_dictation, "polish", unexpected)
    monkeypatch.setattr(service, "transcribe", legacy)
    with client:
        assert client.post("/api/stt/transcribe", data={
            "natural": True, "expected_provider": "endpoint:changed",
        }, files=AUDIO).status_code == 409
        assert service_calls == legacy_calls == []
        result = client.post("/api/stt/transcribe", data={
            "natural": True, "defer_cleanup": True, "expected_provider": provider,
        }, files=AUDIO).json()
        assert result["text"] == result["raw_text"] == "Texto de reserva"

    assert len(service_calls) == int(provider == "local")
    assert legacy_calls[0][0] == b"recording"
    assert legacy_calls[0][1]["expected_provider"] == provider


@pytest.mark.parametrize("provider", ["funes", "local", "parakeet", "command", "endpoint:fixture"])
def test_natural_audio_cleans_configured_reserve_and_preserves_recognizer_text(setup, monkeypatch, provider):
    from services.stt import command_stt, parakeet_stt

    client, service, settings = setup
    spoken = "Nos vemos el martes, no, el miércoles a las cinco."
    original = spoken + " Pausa de prueba"
    clean = "Nos vemos el miércoles a las cinco."
    settings.update(stt_provider="local" if provider == "funes" else provider,
                    voice_stop_phrases=["pausa de prueba"])
    segments = [{"start": 0, "end": 1, "text": original}]
    calls = []

    def shared(app, tool, args, *, timeout_s):
        calls.append(tool)
        if tool == "speech_transcribe":
            return {"ok": False}
        assert tool == "dictation_understand"
        assert args["text"] == spoken
        assert args["language"] == ("es-ES" if provider == "parakeet" else "es")
        return {"ok": True, "data": understood(spoken, clean)}

    async def unexpected(*args, **kwargs):
        pytest.fail("The fixture provides the natural cleanup result")

    def parakeet(audio, metadata):
        metadata["language"] = ""
        return segments

    monkeypatch.setattr(STTService, "available", property(lambda _: True))
    monkeypatch.setattr(_famsvc, "call_tool", shared)
    monkeypatch.setattr(natural_dictation, "_polish", unexpected)
    monkeypatch.setattr(family_services, "transcribe_bytes",
                        lambda *a, **kw: {"ok": True, "language": "es", "segments": segments})
    if provider == "local":
        monkeypatch.setattr(service, "_raw_segments_local", lambda *a: segments)
    monkeypatch.setattr(parakeet_stt, "transcribe_segments", parakeet)
    monkeypatch.setattr(command_stt, "transcribe_command", lambda *a: original)
    monkeypatch.setattr(service, "_transcribe_api", lambda *a: original)

    response = client.post("/api/stt/transcribe", files=AUDIO, data={
        "natural": True, "expected_provider": settings["stt_provider"], "language": "es-ES",
    })
    assert response.status_code == 200
    result = response.json()
    assert (result["text"], result["raw_text"]) == (clean, original)
    assert result.get("stt_source") == ("family" if provider == "funes" else None)
    assert calls == (["speech_transcribe"] if settings["stt_provider"] == "local" else []) + ["dictation_understand"]
