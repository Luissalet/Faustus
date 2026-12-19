"""Incremental directory refresh across Studio, API and the MCP server."""
import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.middleware import require_admin
from routes import personal_routes
from src.auth_helpers import require_user
from src.embedding_lanes import EmbeddingLane
from src.personal_docs import PersonalDocsManager
from src.rag_vector import VectorRAG
from tests.helpers.embedding_lanes import FakeCollection, FakeEmbedder, FailingEmbedder


class Collection(FakeCollection):
    def get(self, where=None, **options):
        if where and "$and" in where:
            where = {k: v for clause in where["$and"] for k, v in clause.items()}
        return super().get(where=where, **options)

    def update(self, ids, metadatas):
        for key, fields in zip(ids, metadatas):
            self.rows[key]["metadata"].update(fields)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    folder = tmp_path / "folder A"
    folder.mkdir()
    rag = VectorRAG.__new__(VectorRAG)
    rag._healthy = True
    rag._lanes = [
        EmbeddingLane(name, FakeEmbedder(2, "demo", "local"), Collection(name), name, "demo", "", 2, name)
        for name in ("first", "second")
    ]
    monkeypatch.setattr("src.rag_vector.get_setting", lambda key, default: default)
    return folder, rag


def texts(rag, owner="ada", lane=0):
    return {r["document"] for r in rag._lanes[lane].collection.rows.values()
            if r["metadata"].get("owner", "") == owner}


def test_refresh_add_edit_remove_repeat_and_keep_other_owners(setup):
    folder, rag = setup
    sibling = folder.with_name(folder.name + "2")
    sibling.mkdir()
    (sibling / "doc.txt").write_text("neighbor")
    (folder / "main.txt").write_text("before")
    (folder / "deleted.txt").write_text("gone")
    rag.index_personal_documents(str(folder), owner="ada")
    rag.index_personal_documents(str(sibling), owner="ada")
    rag.index_personal_documents(str(folder), owner="bea")
    (folder / "main.txt").write_text("after")
    (folder / "new.txt").write_text("fresh")
    (folder / "deleted.txt").unlink()
    result = rag.refresh_directory(str(folder), owner="ada")
    assert result["success"] and result["added_count"] == result["removed_count"] == 2
    for lane in (0, 1):
        assert texts(rag, lane=lane) == {"neighbor", "after", "fresh"}
        assert texts(rag, "bea", lane) == {"before", "gone"}
    for lane in rag._lanes:
        lane.client = FailingEmbedder(2, "unused", "local")
    result = rag.refresh_directory(str(folder), owner="ada")
    assert result["unchanged_files"] == 2 and result["removed_count"] == result["added_count"] == 0


def test_partial_write_keeps_previous_passages_until_retry(setup):
    folder, rag = setup
    source = folder / "file.txt"
    source.write_text("before")
    rag.index_personal_documents(str(folder), owner="ada")
    source.write_text("after")
    rag._lanes[1].client = FailingEmbedder(2, "fail", "local")
    out = rag.refresh_directory(str(folder), owner="ada")
    assert not out["success"] and out["failed_paths"] == [str(source)]
    assert "before" in texts(rag) and texts(rag, lane=1) == {"before"}
    rag._lanes[1].client = FakeEmbedder(2, "ok", "local")
    assert rag.refresh_directory(str(folder), owner="ada")["success"]
    assert texts(rag) == texts(rag, lane=1) == {"after"}


def test_unreadable_pdf_and_offline_root_retain_previous_rows(setup, monkeypatch):
    folder, rag = setup
    file = folder / "guide.pdf"
    file.write_bytes(b"pdf")
    monkeypatch.setattr("src.personal_docs.extract_pdf_pages", lambda path: ["old"])
    rag.index_personal_documents(str(folder), owner="ada")
    monkeypatch.setattr("src.personal_docs.extract_pdf_pages", lambda path: [])
    out = rag.refresh_directory(str(folder), owner="ada")
    assert out["failed_paths"] == [str(file)] and texts(rag) == {"old"}
    with pytest.raises(ValueError):
        rag.refresh_directory(str(folder / "missing"), owner="ada")
    assert texts(rag) == {"old"}


def test_pdf_moved_page_retains_id_and_repairs_locator(setup, monkeypatch):
    folder, rag = setup
    (folder / "guide.pdf").write_bytes(b"pdf")
    monkeypatch.setattr("src.personal_docs.extract_pdf_pages", lambda path: ["stable"])
    rag.index_personal_documents(str(folder), owner="ada")
    rows = rag._lanes[0].collection.rows
    prior, = rows
    monkeypatch.setattr("src.personal_docs.extract_pdf_pages", lambda path: ["", "stable"])
    result = rag.refresh_directory(str(folder), owner="ada")
    assert result["success"] and result["unchanged_files"] == 0
    assert list(rows) == [prior] and rows[prior]["metadata"]["locator"] == "p2#b0"


def test_empty_file_removes_only_the_anonymous_index_entry(setup):
    folder, rag = setup
    file = folder / "notes.md"
    file.write_text("draft")
    for owner in ("ada", None):
        rag.index_personal_documents(str(folder), owner=owner)
    file.write_text("")
    assert rag.refresh_directory(str(folder), owner="")["removed_count"] == 1
    assert texts(rag) == {"draft"} and not texts(rag, "")


def test_api_respects_tracking_exclusions_and_owner(setup, tmp_path, monkeypatch):
    folder, rag = setup
    docs = PersonalDocsManager(str(tmp_path), rag)
    monkeypatch.setattr(personal_routes, "PERSONAL_DIR", str(tmp_path))
    monkeypatch.setattr(personal_routes, "get_rag_manager", lambda: rag)
    app = FastAPI()
    app.include_router(personal_routes.setup_personal_routes(docs, rag, True))
    app.dependency_overrides[require_user] = lambda: "ada"
    app.dependency_overrides[require_admin] = lambda: None
    with TestClient(app) as client:
        url = "/api/personal/refresh_directory"
        args = {"directory": folder.name, "owner": "bea"}
        assert client.post(url, json=args).status_code == 400
        assert client.post(url, json={"directory": "../elsewhere"}).status_code == 403
        docs.add_directory(str(folder), index=False)
        excluded = folder / "excluded.txt"
        excluded.write_text("excluded")
        docs.exclude_file(str(excluded))
        (folder / "file.txt").write_text("hello")
        result = client.post(url, json=args).json()
        assert result["success"] and result["scanned_files"] == 1
        assert texts(rag) == {"hello"} and not texts(rag, "bea")
        assert str(excluded) in docs.excluded_files


def test_mcp_add_and_refresh_use_the_configured_search_owner(setup, tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    from mcp_servers import rag_server
    folder, rag = setup
    docs = PersonalDocsManager(str(tmp_path), rag)
    monkeypatch.setattr(rag_server, "_ensure_init", lambda: None)
    monkeypatch.setattr(rag_server, "_rag_manager", rag)
    monkeypatch.setattr(rag_server, "_personal_docs_manager", docs)
    monkeypatch.setenv("ODYSSEUS_MCP_RAG_OWNER", "ada")

    def call(action):
        args = {"action": action, "directory": str(folder), "owner": "bea"}
        return asyncio.run(rag_server.call_tool("manage_rag", args))[0].text

    file = folder / "file.txt"
    file.write_text("first")
    assert "1 chunks indexed" in call("add_directory")
    assert texts(rag) == {"first"}
    file.write_text("next")
    assert json.loads(call("refresh_directory"))["removed_count"] == 1
    assert texts(rag) == {"next"} and not texts(rag, "bea")
    monkeypatch.delenv("ODYSSEUS_MCP_RAG_OWNER")
    assert "ODYSSEUS_MCP_RAG_OWNER" in call("refresh_directory")


def test_unchanged_folder_only_needs_one_metadata_read_per_lane(setup, monkeypatch):
    folder, rag = setup
    for i in range(12):
        (folder / f"{i}.txt").write_text(f"unchanged {i}")
    rag.index_personal_documents(str(folder), owner="ada")
    reads = []

    for lane in rag._lanes:
        def record(*args, original=lane.collection.get, **kwargs):
            reads.append(kwargs)
            return original(*args, **kwargs)
        monkeypatch.setattr(lane.collection, "get", record)

    result = rag.refresh_directory(str(folder), owner="ada")
    assert result["unchanged_files"] == 12
    assert reads == [{"where": {"owner": "ada"}, "include": ["metadatas"]}] * 2


def test_a_file_edited_mid_read_keeps_previous_passages(setup, monkeypatch):
    folder, rag = setup
    file = folder / "draft.txt"
    file.write_text("before")
    rag.index_personal_documents(str(folder), owner="ada")
    extract = rag._file_passages

    def change_file(path, owner):
        yield from extract(path, owner)
        file.write_text("edited during extraction")

    monkeypatch.setattr(rag, "_file_passages", change_file)
    result = rag.refresh_directory(str(folder), owner="ada")
    assert not result["success"] and result["failed_paths"] == [str(file)]
    assert texts(rag) == {"before"}


def test_case_only_rename_retires_old_source_after_readback(setup):
    folder, rag = setup
    file = folder / "faro.txt"
    file.write_text("before")
    rag.index_personal_documents(str(folder), owner="ada")
    renamed = file.rename(folder / "FARO.txt")
    renamed.write_text("after")
    result = rag.refresh_directory(str(folder), owner="ada")
    assert result["added_count"] == result["removed_count"] == 1
    for lane in rag._lanes:
        row, = lane.collection.rows.values()
        assert row["document"] == "after" and row["metadata"]["source"] == str(renamed)


def test_refresh_observes_other_sessions_exclusions_and_untracking(setup, tmp_path):
    folder, rag = setup
    first = PersonalDocsManager(str(tmp_path))
    second = PersonalDocsManager(str(tmp_path))
    second.add_directory(str(folder), index=False)
    file = folder / "private.txt"
    file.write_text("excluded")
    second.exclude_file(str(file))
    file.rename(folder / "PRIVATE.txt")
    if not file.exists():  # case-sensitive filesystem
        second.exclude_file(str(folder / "PRIVATE.txt"))
    result = first.refresh_directory(str(folder), owner="ada", rag_manager=rag)
    assert result["scanned_files"] == 0 and not texts(rag)
    assert all("excluded" not in row["chunks"] for row in first.index)
    second.remove_directory(str(folder))
    with pytest.raises(ValueError, match="not indexed"):
        first.refresh_directory(str(folder), owner="ada", rag_manager=rag)


@pytest.mark.parametrize("invalid", [None, "{", "[3]", "{}"])
def test_refresh_never_interprets_unreadable_exclusions_as_permission(setup, tmp_path, invalid):
    folder, rag = setup
    docs = PersonalDocsManager(str(tmp_path))
    docs.add_directory(str(folder), index=False)
    (folder / "private.txt").write_text("excluded")
    exclusions = tmp_path / "excluded_files.json"
    if invalid is None:
        exclusions.unlink()
    else:
        exclusions.write_text(invalid)
    with pytest.raises(ValueError, match="Cannot verify"):
        docs.refresh_directory(str(folder), owner="ada", rag_manager=rag)
    assert not texts(rag)
