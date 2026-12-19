"""Removing an exact document must not invalidate another account's citations."""
import os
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
    folder = tmp_path / "uploads" / "ada"
    folder.mkdir(parents=True)
    file = folder / "guide.txt"
    file.write_text("shared")
    client = FakeChroma()
    patch_chroma(monkeypatch, client)
    client.list_collections = lambda: list(client.collections)
    active = client.get_or_create_collection("odysseus_rag_fastembed")
    inactive = client.get_or_create_collection("odysseus_rag_custom")
    for collection in (active, inactive):
        collection.add(ids=["a", "b", "c"], embeddings=[[1.0]] * 3,
                       metadatas=[{"owner": "ada", "source": str(file)},
                                  {"owner": "bea", "source": str(file)},
                                  {"owner": "ada", "source": str(file) + ".copy"}])
    rag = VectorRAG.__new__(VectorRAG)
    rag._healthy = True
    rag._lanes = [SimpleNamespace(name="fastembed", collection=active)]
    docs = PersonalDocsManager(str(tmp_path), rag)
    docs.add_directory(str(folder), index=False, owner="ada")
    monkeypatch.setattr(personal_routes, "UPLOADS_DIR", str(folder.parent))
    monkeypatch.setattr(personal_routes, "get_rag_manager", lambda: rag)
    app = FastAPI()
    app.include_router(personal_routes.setup_personal_routes(docs, rag, True))
    app.dependency_overrides[require_user] = lambda: "ada"
    app.dependency_overrides[require_admin] = lambda: None
    with TestClient(app) as http:
        def remove():
            return http.delete("/api/personal/file", params={"filepath": str(file), "owner": "bea"})
        yield file, docs, active, inactive, remove


def test_file_keeps_other_owner_disk_and_exact_path_boundary(setup):
    file, docs, active, inactive, remove = setup
    assert remove().json() == {"success": True, "removed_chunks": 1, "deleted_from_disk": False}
    assert remove().json()["removed_chunks"] == 0
    assert file.read_text() == "shared"
    assert set(active.rows) == set(inactive.rows) == {"b", "c"}
    assert str(file) not in docs.excluded_files
    assert not any(row["path"] == str(file) for row in docs.files_for_owner("ada"))
    assert any(row["path"] == str(file) for row in docs.files_for_owner("bea"))


def test_exclusion_survives_reload_and_other_owner_reimport(setup, tmp_path):
    file, docs, _, _, remove = setup
    assert remove().status_code == 200
    other = PersonalDocsManager(str(tmp_path))
    other.add_directory(str(file.parent), owner="bea", index=False)
    probe = SimpleNamespace(refresh_directory=lambda folder, **kw: kw["excluded"])
    assert other.refresh_directory(str(file.parent), owner="bea", rag_manager=probe) == set()
    assert docs.refresh_directory(str(file.parent), owner="ada", rag_manager=probe) == {str(file)}
    docs.add_directory(str(file.parent), index=False, owner="ada")
    assert other.refresh_directory(str(file.parent), owner="ada", rag_manager=probe) == set()


def test_failed_readback_leaves_upload_and_listing_intact(setup, monkeypatch):
    file, docs, active, inactive, remove = setup
    for collection in (active, inactive):
        collection.delete(["b"])
    with monkeypatch.context() as patch:
        patch.setattr(inactive, "delete", lambda **kwargs: None)
        assert remove().status_code == 503
        assert file.is_file() and not docs._owner_exclusions("ada")
    assert remove().json()["deleted_from_disk"]
    assert not file.exists()


def test_owner_rename_moves_exclusions_and_preserves_existing_entries(setup, tmp_path):
    file, docs, _, _, remove = setup
    assert remove().status_code == 200
    new_file = tmp_path / "renamed" / "guide.txt"
    docs.exclude_file(str(tmp_path / "previous.txt"), owner="new")
    docs.rename_owner_exclusions("ada", "new", {str(file): str(new_file)})
    assert docs._owner_exclusions("new") == {str(new_file), str(tmp_path / "previous.txt")}
    assert not docs._owner_exclusions("ada")


@pytest.mark.skipif(os.path.normcase("A") != os.path.normcase("a"), reason="case-insensitive paths")
def test_rename_owner_preserves_exclusion_with_different_upload_spelling(setup, tmp_path):
    file, docs, _, _, _ = setup
    docs.exclude_file(str(file).upper(), owner="ada")
    renamed = tmp_path / "uploads" / "new" / "Guide.txt"
    docs.rename_owner_exclusions("ada", "new", {str(file): str(renamed)})
    assert docs._owner_exclusions("new") == {str(renamed)}
    assert not docs._owner_exclusions("ada")
