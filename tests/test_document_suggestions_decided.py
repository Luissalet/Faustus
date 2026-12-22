"""Keeping or discarding a suggested change on a document teaches the family what the person wants, and undoing takes it back."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import document_comments_routes as routes
from src import family_taste


def test_a_decision_is_told_once_and_taken_back(monkeypatch):
    doc = SimpleNamespace(id="d1", title="Chapter 7", owner=None, session_id=None)
    query = SimpleNamespace(filter=lambda *a: SimpleNamespace(first=lambda: doc))
    monkeypatch.setattr(routes, "SessionLocal", lambda: SimpleNamespace(query=lambda *_a: query, close=lambda: None))
    monkeypatch.setattr(routes, "_verify_doc_owner", lambda *a: None)
    told = []
    monkeypatch.setattr(family_taste, "tell", lambda group, cases, title="": told.append((group, list(cases), title)))
    app = FastAPI()
    app.include_router(routes.setup_document_comments_routes())
    client = TestClient(app)
    body = {"group": "s1", "cases": [{"find": "sadly", "replace": "", "reason": "The gesture says it", "kept": True}, {"find": "old", "replace": "ancient", "kept": False}]}
    assert client.post("/api/documents/d1/suggestions/decided", json=body).json() == {"ok": True, "told": 2}
    group, cases, title = told[0]
    assert group == "suggestion-d1-s1" and title == "Chapter 7"
    assert [c["verdict"] for c in cases] == ["kept", "discarded"] and cases[0]["uri"] == "hoard://faustus/document/d1" and cases[0]["before"] == "sadly"
    assert client.post("/api/documents/d1/suggestions/decided", json={"group": "s1", "cases": []}).json()["told"] == 0
    assert told[1][1] == []
