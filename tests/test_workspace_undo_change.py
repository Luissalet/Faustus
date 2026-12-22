"""Undoing one change of a file from the panel, and the bytes of what it draws."""
import hashlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.workspace_routes as wr


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(wr, "get_current_user", lambda request: "tester")
    monkeypatch.setattr(wr, "owner_is_admin_or_single_user", lambda owner: True)
    app = FastAPI()
    app.include_router(wr.setup_workspace_routes())
    return TestClient(app), tmp_path


def _file(client, root, path):
    return client.get("/api/workspace/file", params={"workspace": str(root), "path": path}).json()


def test_one_change_goes_back_and_the_rest_stays(client):
    api, root = client
    (root / "a.py").write_text("uno\nDOS\ntres\nCUATRO\n", encoding="utf-8")
    seen = _file(api, root, "a.py")
    answer = api.post("/api/workspace/undo_change", json={
        "workspace": str(root), "path": "a.py", "revision": seen["revision"], "start": 4, "now": "DOS\n", "was": "dos\n"})
    assert answer.status_code == 200, answer.text
    assert (root / "a.py").read_text(encoding="utf-8") == "uno\ndos\ntres\nCUATRO\n"
    assert answer.json()["text"] == "uno\ndos\ntres\nCUATRO\n"
    assert answer.json()["revision"] == hashlib.sha256((root / "a.py").read_bytes()).hexdigest()


def test_windows_line_endings_survive(client):
    api, root = client
    (root / "a.txt").write_bytes(b"uno\r\nDOS\r\ntres\r\n")
    seen = _file(api, root, "a.txt")
    assert api.post("/api/workspace/undo_change", json={
        "workspace": str(root), "path": "a.txt", "revision": seen["revision"], "start": 4, "now": "DOS\n", "was": "dos\ny medio\n"}).status_code == 200
    assert (root / "a.txt").read_bytes() == b"uno\r\ndos\r\ny medio\r\ntres\r\n"


@pytest.mark.parametrize("change", [
    {"revision": "0" * 64},
    {"now": "otra cosa\n"},
])
def test_a_file_that_moved_on_is_left_alone(client, change):
    api, root = client
    (root / "a.py").write_text("uno\nDOS\n", encoding="utf-8")
    body = {"workspace": str(root), "path": "a.py", "revision": _file(api, root, "a.py")["revision"], "start": 4, "now": "DOS\n", "was": "dos\n", **change}
    assert api.post("/api/workspace/undo_change", json=body).status_code == 409
    assert (root / "a.py").read_text(encoding="utf-8") == "uno\nDOS\n"


def test_nothing_outside_the_folder(client):
    api, root = client
    inside = root / "dentro"
    inside.mkdir()
    (root / "fuera.py").write_text("secreto\n", encoding="utf-8")
    body = {"workspace": str(inside), "path": "../fuera.py", "revision": "x", "start": 0, "now": "secreto\n", "was": ""}
    assert api.post("/api/workspace/undo_change", json=body).status_code == 400
    assert api.get("/api/workspace/raw", params={"workspace": str(inside), "path": "../fuera.png"}).status_code == 400


def test_bytes_of_what_the_panel_draws(client):
    api, root = client
    (root / "pieza.stl").write_bytes(b"solid x\nendsolid x\n")
    (root / "nota.md").write_text("texto", encoding="utf-8")
    piece = api.get("/api/workspace/raw", params={"workspace": str(root), "path": "pieza.stl"})
    assert piece.status_code == 200 and piece.headers["content-type"] == "model/stl" and piece.content.startswith(b"solid")
    assert api.get("/api/workspace/raw", params={"workspace": str(root), "path": "nota.md"}).status_code == 415
    assert api.get("/api/workspace/raw", params={"workspace": str(root), "path": "no.png"}).status_code == 404
