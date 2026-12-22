"""Where a conversation was left (src/family_places.py): what is told to the Hub, what is asked back, and that without a Hub
nothing fails. All data here is invented."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import hoard_hub_routes
from src import family_memory, family_places


@pytest.fixture
def hub(monkeypatch):
    calls = []
    answers = {"GET": (200, {"ok": True, "uri": "hoard://faustus/chat/a%2Fb", "days": 5.2, "last": {"text": {"es": "Le pediste: «Resúmelo»", "en": "You asked: “Resúmelo”"}, "at": 1.0},
                             "left": [], "since": [], "beside": [{"uri": "hoard://writer/writing/7", "title": "Marea baja"}], "matter": None, "place": {"view": 1}}),
               "POST": (200, {"ok": True})}

    def call(method, path, body, timeout):
        calls.append((method, path, body))
        answer = answers[method]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(family_memory, "hub_call", call)
    return calls, answers


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(hoard_hub_routes, "require_admin", lambda request: None)
    app = FastAPI()
    made = hoard_hub_routes.setup_hoard_hub_routes() if hasattr(hoard_hub_routes, "setup_hoard_hub_routes") else hoard_hub_routes.router
    app.include_router(made)
    return TestClient(app)


def test_it_is_told_and_asked_by_the_address_of_the_conversation(hub, client):
    calls, _ = hub
    told = {"session": "a/b", "title": "Marea", "start": 10.0, "end": 70.0, "spent_s": 40, "did": {"text": {"es": "Le pediste: «Resúmelo»", "en": "x"}}, "left": ["Un mensaje sin enviar: «Y luego»"]}
    assert client.post("/api/family/places", json=told).json() == {"ok": True}
    method, path, body = calls[-1]
    assert (method, path) == ("POST", "/api/places") and body["uri"] == "hoard://faustus/chat/a%2Fb" and body["left"] == told["left"] and body["did"] == told["did"] and "session" not in body
    found = client.get("/api/family/places", params={"session": "a/b"}).json()
    assert found["ok"] and found["days"] == 5.2 and found["beside"][0]["title"] == "Marea baja" and "place" not in found
    assert calls[-1][1] == "/api/places?uri=hoard%3A%2F%2Ffaustus%2Fchat%2Fa%252Fb"


def test_what_was_beside_it_opens_through_the_hub(hub, client):
    calls, _ = hub
    assert client.post("/api/family/places/open", json={"session": "a/b", "only": ["hoard://writer/writing/7"]}).json()["ok"]
    assert calls[-1][1:] == ("/api/places/open", {"uri": "hoard://faustus/chat/a%2Fb", "only": ["hoard://writer/writing/7"]})
    assert client.post("/api/family/places/open", json={"session": "a/b", "only": []}).status_code == 422


@pytest.mark.parametrize("answer", [(None, None), (404, {"ok": False}), (200, "no"), (200, {"ok": True, "last": None}), RuntimeError("down")])
def test_without_a_hub_that_knows_nothing_fails(hub, client, answer):
    _, answers = hub
    answers["GET"] = answers["POST"] = answer
    assert client.get("/api/family/places", params={"session": "s1"}).json()["ok"] is False
    assert client.post("/api/family/places", json={"session": "s1"}).status_code == 200
    assert family_places.reopen("s1", ["hoard://writer/writing/7"]).get("ok") in (False, True)


def test_the_address_of_a_conversation_opens_it():
    status, found = family_memory.resolve(family_places.chat_uri("a/b"))
    assert status == 200 and found["exact"] and found["url"] == "/studio?s=a%2Fb"
