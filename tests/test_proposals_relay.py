"""The panel's way to what the family's apps propose: the Hub's own answers, on Faustus's origin."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.hoard_hub_routes as hub_routes
from src import hoard_hub


@pytest.fixture()
def client(monkeypatch):
    seen = []
    answers = {}

    def call(method, path, body=None, **_kw):
        seen.append((method, path, body))
        return (*answers.get(path.split("?")[0], (None, None)), {})

    monkeypatch.setattr(hoard_hub, "_call", call)
    monkeypatch.setattr(hub_routes, "require_admin", lambda request: "admin")
    app = FastAPI()
    app.include_router(hub_routes.setup_hoard_hub_routes())
    return TestClient(app), seen, answers


def test_list_and_one(client):
    api, _seen, answers = client
    answers["/api/proposals"] = (200, {"ok": True, "counts": {"proposals": 1, "pending": 2}, "proposals": [{"id": "01K", "app": "cicero"}]})
    answers["/api/proposals/cicero/01K"] = (200, {"id": "01K", "changes": [{"id": "01K-1"}]})
    assert api.get("/api/hoard/proposals").json() == {"proposals": [{"id": "01K", "app": "cicero"}], "counts": {"proposals": 1, "pending": 2}}
    assert api.get("/api/hoard/proposals/cicero/01K").json()["changes"] == [{"id": "01K-1"}]


def test_a_decision_goes_through_whole(client):
    api, seen, answers = client
    answers["/api/proposals/cicero/01K/decide"] = (200, {"ok": True, "kept": ["01K-1"]})
    assert api.post("/api/hoard/proposals/cicero/01K/decide", json={"keep": ["01K-1"]}).json()["kept"] == ["01K-1"]
    assert seen[-1] == ("POST", "/api/proposals/cicero/01K/decide", {"keep": ["01K-1"]})
    assert api.post("/api/hoard/proposals/cicero/01K/borrar", json={}).status_code == 404


def test_the_hub_away_and_the_hub_refusing(client):
    api, _seen, answers = client
    assert api.get("/api/hoard/proposals").status_code == 503
    answers["/api/proposals/cicero/01K/undo"] = (409, {"ok": False, "error": "conflict"})
    refused = api.post("/api/hoard/proposals/cicero/01K/undo", json={})
    assert refused.status_code == 409 and refused.json()["detail"] == "conflict"
    assert api.get("/api/hoard/proposals/cicero/-x").status_code == 400
