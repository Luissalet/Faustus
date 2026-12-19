"""Updating one folder does not re-extract text from the rest of the library."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import personal_docs


def refresh(manager, folder):
    rag = SimpleNamespace(refresh_directory=lambda *a, **k: {"success": True})
    return manager.refresh_directory(str(folder), owner="ada", rag_manager=rag)


def test_refresh_replaces_subtree_only_and_keeps_stable_display_names(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    other = tmp_path / "docs2"
    docs.mkdir()
    other.mkdir()
    (docs / "old.txt").write_text("old")
    (docs / "edit.txt").write_text("before")
    (other / "book.pdf").write_bytes(b"pdf")
    monkeypatch.setattr(personal_docs, "extract_pdf_text", lambda _: "previous")
    manager = personal_docs.PersonalDocsManager(str(tmp_path))
    for root in (docs, other):
        manager.add_directory(str(root), index=False)
    initial = manager.index
    book = next(r for r in initial if r["path"].endswith(".pdf"))
    (docs / "old.txt").unlink()
    (docs / "new.txt").write_text("added")
    (docs / "edit.txt").write_text("after")
    monkeypatch.setattr(personal_docs, "extract_pdf_text", lambda _: pytest.fail("unrelated PDF"))
    assert refresh(manager, docs)["success"]
    assert manager.index is initial and any(row is book for row in initial)
    assert {row["name"]: row["chunks"] for row in initial} == {
        str(Path("docs") / "new.txt"): ["added"],
        str(Path("docs") / "edit.txt"): ["after"],
        str(Path("docs2") / "book.pdf"): ["previous"],
    }
    monkeypatch.setattr(personal_docs, "extract_pdf_text", lambda _: "full reload")
    manager.refresh_index()
    assert any(r["chunks"] == ["full reload"] for r in initial)


@pytest.mark.parametrize("subdir", ["normal", ".hidden", "node_modules"])
def test_scoped_labels_match_full_scan_even_for_explicit_hidden_roots(tmp_path, subdir):
    base = tmp_path / "personal"
    base.mkdir()
    root = tmp_path / "external"
    nested = root / subdir
    nested.mkdir(parents=True)
    (nested / "doc.txt").write_text("file")
    manager = personal_docs.PersonalDocsManager(str(base))
    manager.add_directory(str(root), index=False)
    manager.add_directory(str(nested), index=False)
    previous = list(manager.index)
    assert len(previous) == 1
    refresh(manager, nested)
    assert manager.index == previous
    refresh(manager, root)
    assert manager.index == previous


def test_new_files_in_initially_empty_folder_and_removed_last_file(tmp_path):
    folder = tmp_path / "empty"
    folder.mkdir()
    manager = personal_docs.PersonalDocsManager(str(tmp_path))
    manager.add_directory(str(folder), index=False)
    file = folder / "doc.md"
    file.write_text("first")
    refresh(manager, folder)
    assert len(manager.index) == 1
    file.unlink()
    refresh(manager, folder)
    assert not manager.index


def test_cross_session_registry_change_requires_full_refresh_even_after_failure(tmp_path, monkeypatch):
    base = tmp_path / "personal"
    base.mkdir()
    first = tmp_path / "a"
    second = tmp_path / "b"
    for folder in (first, second):
        folder.mkdir()
        (folder / "test.md").write_text(folder.name)
    manager = personal_docs.PersonalDocsManager(str(base))
    manager.add_directory(str(first), index=False)
    other = personal_docs.PersonalDocsManager(str(base))
    other.add_directory(str(second), index=False)
    with monkeypatch.context() as patch:
        def fail(*a, **kw):
            raise OSError("offline")

        patch.setattr(personal_docs, "load_personal_index", fail)
        with pytest.raises(OSError):
            refresh(manager, first)
        assert manager.indexed_directories == [str(first)]
    refresh(manager, first)
    assert {r["name"] for r in manager.index} == {"a/test.md", "b/test.md"}
