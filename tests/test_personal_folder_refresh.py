"""Updating one folder does not re-extract text from the rest of the library."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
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


@pytest.mark.parametrize("slow", ["a", "b", "full"])
def test_concurrent_refresh_keeps_both_edits_and_rechecks_overlaps(tmp_path, monkeypatch, slow):
    folders = {name: tmp_path / name for name in ("a", "b")}
    for folder in folders.values():
        folder.mkdir()
        (folder / "test.md").write_text("v1")
    manager = personal_docs.PersonalDocsManager(str(tmp_path))
    for folder in folders.values():
        manager.add_directory(str(folder), index=False)
        (folder / "test.md").write_text("v2")
    started, release = Event(), Event()
    scan = manager._scan_index

    def pause_first(*args):
        snapshot = scan(*args)
        if not started.is_set():
            started.set()
            assert release.wait(10)
        return snapshot

    monkeypatch.setattr(manager, "_scan_index", pause_first)
    fast = folders["a" if slow == "b" else "b"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = (pool.submit(manager.refresh_index) if slow == "full"
                 else pool.submit(refresh, manager, folders[slow]))
        try:
            assert started.wait(10)
            (fast / "test.md").write_text("v3")
            assert pool.submit(refresh, manager, fast).result(timeout=5)["success"]
        finally:
            release.set()
        first.result(timeout=5)
    assert {Path(row["path"]).parent: row["chunks"] for row in manager.index} == {
        folder: ["v3" if folder == fast else "v2"] for folder in folders.values()
    }


@pytest.mark.parametrize("initial", ["original", None])
def test_refresh_does_not_restore_an_edit_undone_during_extraction(tmp_path, monkeypatch, initial):
    folder = tmp_path / "folder"
    folder.mkdir()
    file = folder / "draft.txt"
    if initial is not None:
        file.write_text(initial)
    manager = personal_docs.PersonalDocsManager(str(tmp_path))
    manager.add_directory(str(folder), index=False)
    file.write_text("abandoned")
    scan = manager._scan_index

    def undo_after_scan(*args):
        obsolete = scan(*args)
        monkeypatch.setattr(manager, "_scan_index", scan)
        if initial is None:
            file.unlink()
        else:
            file.write_text(initial)
        refresh(manager, folder)
        return obsolete

    monkeypatch.setattr(manager, "_scan_index", undo_after_scan)
    refresh(manager, folder)
    assert [row["chunks"] for row in manager.index] == ([] if initial is None else [[initial]])
    assert not manager._pending_scans
