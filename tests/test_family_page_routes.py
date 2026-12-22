"""Studio's way to the family's voice: the shared modules and the Hub's routes, with the Hub's token kept on this side."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import family_page_routes as pages


@pytest.fixture
def studio(monkeypatch):
    asked, state = [], {"up": True}

    def ask(method, path, body=None, *, timeout=30.0):
        asked.append((method, path, body))
        if not state["up"]:
            return 0, "", b""
        if path.endswith(".js"):
            return (200, "application/javascript; charset=utf-8", b"export {};") if "voice" in path else (404, "text/plain", b"")
        return (200, "audio/wav", b"RIFF") if path.endswith("/speech") else (200, "application/json", b'{"ok": true}')

    monkeypatch.setattr(pages, "ask_hub", ask)
    monkeypatch.setattr(pages, "require_admin", lambda request: None)
    monkeypatch.setattr(pages, "_kept", {})
    app = FastAPI()
    app.include_router(pages.setup_family_page_routes())
    client = TestClient(app)
    client.asked, client.state = asked, state
    return client


def test_the_shared_modules_come_from_the_hub_and_the_last_one_stays(studio):
    assert studio.get("/api/family/voice.js").text == "export {};"
    assert studio.get("/api/family/nothing.js").status_code == 404
    assert studio.get("/api/family/..%2Fsecrets.js").status_code == 404
    studio.state["up"] = False
    assert studio.get("/api/family/voice.js").headers["content-type"].startswith("application/javascript")
    assert studio.get("/api/family/voice-mic.js").status_code == 503


def test_only_what_the_voice_needs_goes_through(studio):
    assert studio.get("/api/family/gestures/info").json()["hub"] == "/api/family/hub"
    assert studio.get("/api/family/hub/api/talk").json() == {"ok": True}
    assert studio.post("/api/family/hub/api/talk/read", json={"text": "hola"}).json() == {"ok": True}
    assert studio.asked[-1] == ("POST", "/api/talk/read", b'{"text":"hola"}')
    assert studio.post("/api/family/hub/api/talk/speech", json={"text": "hola"}).content == b"RIFF"
    before = len(studio.asked)
    for method, path in (("GET", "/api/config"), ("POST", "/api/apps/kafka/stop"), ("POST", "/api/talk"), ("GET", "/api/talk/../config")):
        assert studio.request(method, "/api/family/hub" + path).status_code == 404, path
    assert len(studio.asked) == before


def test_a_hub_that_is_away_is_said_and_what_was_said_waits(studio):
    studio.state["up"] = False
    assert studio.get("/api/family/hub/api/talk").json() == {"ok": False, "reason": "hub_unavailable"}
    assert studio.post("/api/family/hub/api/talk/later", json={"pieces": []}).status_code == 503


def test_it_needs_the_person(monkeypatch):
    from fastapi import HTTPException

    def nobody(request):
        raise HTTPException(status_code=403)

    monkeypatch.setattr(pages, "require_admin", nobody)
    app = FastAPI()
    app.include_router(pages.setup_family_page_routes())
    client = TestClient(app)
    for path in ("/api/family/voice.js", "/api/family/theme.css", "/api/family/fonts/literata.woff2", "/api/family/gestures/info", "/api/family/hub/api/talk"):
        assert client.get(path).status_code == 403, path
