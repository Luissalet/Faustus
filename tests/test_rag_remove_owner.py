"""Remove only the requesting owner's passages and verify before untracking."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.middleware import require_admin
from routes import personal_routes
from src.auth_helpers import require_user
from src.personal_docs import PersonalDocsManager
from src.rag_vector import VectorRAG
from tests.helpers.embedding_lanes import FakeChroma, patch_chroma


@pytest.fixture
def setup(tmp_path, monkeypatch):
    folder = tmp_path / "Guías y mapas"
    folder.mkdir()
    file = folder / "doc.txt"
    file.write_text("unchanged")
    client = FakeChroma()
    patch_chroma(monkeypatch, client)
    client.list_collections = lambda: list(client.collections)
    active = client.get_or_create_collection("odysseus_rag_fastembed")
    inactive = client.get_or_create_collection("odysseus_rag_custom")
    for coll in (active, inactive):
        coll.add(ids=["a", "b", "c", "d"], embeddings=[[1.0]] * 4,
                 metadatas=[{"owner": "ada", "source": str(file)},
                            {"owner": "bea", "source": str(file)},
                            {"source": str(file)},
                            {"owner": "ada", "source": str(tmp_path / "Guías y mapas2" / "doc.txt")}])
    rag = VectorRAG.__new__(VectorRAG)
    rag._healthy = True
    rag._lanes = [SimpleNamespace(name="fastembed", collection=active)]
    docs = PersonalDocsManager(str(tmp_path), rag)
    docs.add_directory(str(folder), index=False)
    monkeypatch.setattr(personal_routes, "PERSONAL_DIR", str(tmp_path))
    monkeypatch.setattr(personal_routes, "get_rag_manager", lambda: rag)
    app = FastAPI()
    app.include_router(personal_routes.setup_personal_routes(docs, rag, True))
    app.dependency_overrides[require_user] = lambda: "ada"
    app.dependency_overrides[require_admin] = lambda: None
    with TestClient(app) as http:
        def remove():
            return http.delete("/api/personal/remove_directory", params={"directory": folder.name, "owner": "bea"})

        yield folder, docs, rag, active, inactive, client, remove


def test_api_keeps_shared_directory_and_removes_each_id_once(setup):
    folder, docs, rag, active, inactive, _, remove = setup
    result = remove()
    assert result.status_code == 200 and result.json()["removed_count"] == 1
    assert remove().json()["removed_count"] == 0
    assert str(folder) in docs.indexed_directories
    for coll in (active, inactive):
        assert set(coll.rows) == {"b", "c", "d"}
    assert rag.remove_directory(str(folder), owner="")["shared"]
    for coll in (active, inactive):
        assert set(coll.rows) == {"b", "d"}
    assert (folder / "doc.txt").read_text() == "unchanged"


def test_api_verifies_delete_then_allows_partial_failure_retry(setup, monkeypatch):
    folder, docs, _, active, inactive, _, remove = setup
    for coll in (active, inactive):
        coll.delete(["b", "c"])
    with monkeypatch.context() as patch:
        patch.setattr(inactive, "delete", lambda **kwargs: None)
        assert remove().status_code == 503
        assert "a" not in active.rows and "a" in inactive.rows
        assert str(folder) in docs.indexed_directories
    assert remove().json()["removed_count"] == 1
    assert str(folder) not in docs.indexed_directories
    assert set(inactive.rows) == {"d"}
    assert (folder / "doc.txt").is_file()


def test_collection_discovery_failure_keeps_everything(setup, monkeypatch):
    folder, docs, _, active, inactive, client, remove = setup

    def unavailable():
        raise OSError("offline")

    monkeypatch.setattr(client, "list_collections", unavailable)
    assert remove().status_code == 503
    assert "a" in active.rows and "a" in inactive.rows
    assert str(folder) in docs.indexed_directories


def test_registry_failure_keeps_previous_file_and_in_memory_tracking(setup, monkeypatch):
    folder, docs, _, active, inactive, _, remove = setup
    for coll in (active, inactive):
        coll.delete(["b", "c"])

    def offline(*args):
        raise PermissionError("locked")

    with monkeypatch.context() as patch:
        patch.setattr("src.personal_docs.os.replace", offline)
        assert remove().status_code == 500
    assert docs.indexed_directories == [str(folder)]
    registry = folder.parent / "indexed_directories.json"
    assert json.loads(registry.read_text(encoding="utf-8")) == [str(folder)]
    assert not list(folder.parent.glob(".directories-*"))
    assert remove().json()["removed_count"] == 0
    assert not docs.indexed_directories


def test_mcp_removal_scopes_configured_and_anonymous_owners(setup, monkeypatch):
    pytest.importorskip("mcp")
    from mcp_servers import rag_server
    folder, docs, rag, active, inactive, _, remove = setup
    monkeypatch.setattr(rag_server, "_ensure_init", lambda: None)
    monkeypatch.setattr(rag_server, "_personal_docs_manager", docs)
    monkeypatch.setattr(rag_server, "_rag_manager", rag)

    def call():
        args = {"action": "remove_directory", "directory": str(folder), "owner": "ada"}
        return asyncio.run(rag_server.call_tool("manage_rag", args))[0].text

    monkeypatch.delenv("ODYSSEUS_MCP_RAG_OWNER", raising=False)
    assert "Removed 1" in call()
    assert set(active.rows) == {"a", "b", "d"}
    monkeypatch.setenv("ODYSSEUS_MCP_RAG_OWNER", "bea")
    assert "Removed 1" in call()
    assert str(folder) in docs.indexed_directories
    assert set(active.rows) == set(inactive.rows) == {"a", "d"}
    assert remove().json()["removed_count"] == 1
    assert str(folder) not in docs.indexed_directories
    assert (folder / "doc.txt").is_file()
