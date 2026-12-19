"""One inventory entry per file, with internal registries outside document search."""
import json
from pathlib import Path

import pytest

from src import constants, personal_docs
from src.embedding_lanes import EmbeddingLane
from src.rag_vector import VectorRAG
from tests.helpers.embedding_lanes import FakeCollection, FakeEmbedder


def test_overlapping_roots_extract_each_document_once_and_keep_namesakes(tmp_path, monkeypatch):
    folder = tmp_path / "folder"
    sub = folder / "nested"
    sub.mkdir(parents=True)
    for path in (folder / "book.pdf", sub / "book.pdf"):
        path.write_bytes(b"pdf")
    (sub / "indexed_directories.json").write_text("real document")
    (sub / "excluded_files.json").write_text("also real")
    seen = []

    def extract(path):
        seen.append(path)
        return "indexed"

    monkeypatch.setattr(personal_docs, "extract_pdf_text", extract)
    docs = personal_docs.PersonalDocsManager(tmp_path.as_posix())
    startup = docs.index
    docs.add_directory(str(sub), index=False)
    docs.add_directory(str(folder), index=False)
    docs.add_directory(str(tmp_path), index=False)
    seen.clear()
    docs.refresh_index()
    assert docs.index is startup
    assert len(seen) == len(set(seen)) == 2
    assert len(docs.index) == 4
    assert {row["path"] for row in docs.index} == {
        str(folder / "book.pdf"), str(sub / "book.pdf"),
        str(sub / "indexed_directories.json"), str(sub / "excluded_files.json"),
    }


def test_explicit_hidden_root_and_nested_external_root_are_still_visible(tmp_path):
    personal = tmp_path / "personal"
    hidden = personal / ".notes"
    nested = tmp_path / "external" / "chapter"
    for folder in (hidden, nested, nested.parent):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "memo.txt").write_text("example")
    docs = personal_docs.PersonalDocsManager(str(personal))
    for folder in (hidden, nested, nested.parent):
        docs.add_directory(str(folder), index=False)
    assert len(docs.index) == 3
    assert len({row["path"] for row in docs.index}) == 3


def test_failed_rebuild_keeps_last_complete_inventory(tmp_path, monkeypatch):
    (tmp_path / "previous.txt").write_text("previous")
    docs = personal_docs.PersonalDocsManager(str(tmp_path))
    prior = list(docs.index)

    def unavailable(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(personal_docs, "load_personal_index", unavailable)
    with pytest.raises(OSError):
        docs.refresh_index()
    assert docs.index == prior


def test_import_and_refresh_omit_only_root_registries_and_keep_other_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(constants, "PERSONAL_DIR", str(tmp_path))
    monkeypatch.setattr("src.rag_vector.get_setting", lambda key, default: default)
    nested = tmp_path / "documents"
    nested.mkdir()
    internal = tmp_path / "indexed_directories.json"
    internal.write_text(json.dumps([str(nested)]))
    (tmp_path / "excluded_files.json").write_text("[]")
    real = nested / "indexed_directories.json"
    real.write_text("real")
    coll = FakeCollection("index")
    rag = VectorRAG.__new__(VectorRAG)
    rag._healthy = True
    rag._lanes = [EmbeddingLane("demo", FakeEmbedder(2, "demo", "local"), coll, "demo", "demo", "", 2, "demo")]
    assert rag.index_personal_documents(str(tmp_path), owner="ada")["indexed_count"] == 1
    assert [row["metadata"]["source"] for row in coll.rows.values()] == [str(real)]
    for owner in ("ada", "bea"):
        assert rag.add_document("internal", {"owner": owner, "source": str(internal), "directory": str(tmp_path)})
    result = rag.refresh_directory(str(tmp_path), owner="ada")
    assert result["removed_count"] == 1 and result["unchanged_files"] == 1
    assert {(row["metadata"]["owner"], row["document"]) for row in coll.rows.values()} == {
        ("bea", "internal"), ("ada", "real")}
    assert json.loads(internal.read_text()) == [str(nested)]
    assert [Path(row["path"]) for row in personal_docs.load_personal_index(str(tmp_path))] == [real]
