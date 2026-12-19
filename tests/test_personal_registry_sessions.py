"""Registry edits from independent Studio and MCP sessions must compose."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from src import personal_docs
from src.personal_docs import PersonalDocsManager


def sessions(tmp_path):
    base = tmp_path / "personal"
    base.mkdir()
    return PersonalDocsManager(str(base)), PersonalDocsManager(str(base))


def test_stale_add_preserves_sibling_exclusion_and_does_not_restore_removed_folder(tmp_path):
    first, second = sessions(tmp_path)
    a, b, c = [tmp_path / name for name in ("guide", "guide2", "map")]
    for folder in (a, b, c):
        folder.mkdir()
        (folder / "page.txt").write_text(folder.name)
    first.add_directory(str(b), index=False)
    first.exclude_file(str(b / "page.txt"))
    second.add_directory(str(a), index=False)
    assert second.indexed_directories == [str(b), str(a)]
    assert second.excluded_files == {str(b / "page.txt")}
    assert [r["path"] for r in second.index] == [str(a / "page.txt")]
    first.remove_directory(str(b), index=False)
    second.add_directory(str(c), index=False)
    reopened = PersonalDocsManager(first.personal_dir)
    assert reopened.indexed_directories == [str(a), str(c)]
    assert reopened.excluded_files == {str(b / "page.txt")}


def test_session_rename_keeps_unrelated_edits(tmp_path):
    first, second = sessions(tmp_path)
    a, b, c = [tmp_path / name for name in ("old", "new", "other")]
    for folder in (a, b, c):
        folder.mkdir()
    first.add_directory(str(a), index=False)
    first.exclude_file(str(a / "one.txt"))
    second.add_directory(str(c), index=False)
    second.exclude_file(str(c / "two.txt"))
    first.rename_directory(str(a), str(b))
    reopened = PersonalDocsManager(first.personal_dir)
    assert reopened.indexed_directories == [str(b), str(c)]
    assert reopened.excluded_files == {str(b / "one.txt"), str(c / "two.txt")}


@pytest.mark.parametrize("name", ["indexed_directories.json", "excluded_files.json"])
def test_unreadable_registry_is_not_overwritten_or_used_to_clear_exclusions(tmp_path, name):
    first, second = sessions(tmp_path)
    folder = tmp_path / "folder"
    folder.mkdir()
    first.add_directory(str(folder), index=False)
    path = str(folder / "one.txt")
    first.exclude_file(path, owner="ada")
    registry = tmp_path / "personal" / name
    registry.write_text("[")
    with pytest.raises(ValueError, match="Cannot verify"):
        second.add_directory(str(folder), index=False, owner="ada")
    assert registry.read_text() == "["
    assert first._owner_exclusions("ada") == {path}


def test_parallel_adds_and_exclusions_survive_restart(tmp_path):
    first, second = sessions(tmp_path)
    gate = Barrier(2, timeout=5)

    def save(manager, folder):
        folder.mkdir()
        gate.wait()
        manager.add_directory(str(folder), index=False)
        gate.wait()
        manager.exclude_file(str(folder / "one.txt"))
        gate.wait()
        manager.exclude_file(str(folder / "two.txt"), owner="ada")

    roots = [tmp_path / "a", tmp_path / "b"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(save, [first, second], roots))
    reopened = PersonalDocsManager(first.personal_dir)
    assert set(reopened.indexed_directories) == set(map(str, roots))
    assert reopened.excluded_files == {str(root / "one.txt") for root in roots}
    assert reopened._owner_exclusions("ada") == {str(root / "two.txt") for root in roots}


def test_registry_edit_does_not_wait_for_extraction(tmp_path, monkeypatch):
    first, second = sessions(tmp_path)
    folder = tmp_path / "folder"
    folder.mkdir()
    entered, finish = Event(), Event()

    def scan():
        entered.set()
        assert finish.wait(5)

    monkeypatch.setattr(first, "refresh_index", scan)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(first.add_directory, str(folder), index=False)
        try:
            assert entered.wait(5)
            pool.submit(second.exclude_file, str(folder / "a.txt"), owner="ada").result(timeout=3)
        finally:
            finish.set()
        pending.result()


def test_failed_registry_save_is_reported_and_can_be_retried(tmp_path, monkeypatch):
    first, _ = sessions(tmp_path)
    folder = tmp_path / "folder"
    folder.mkdir()
    write = personal_docs.write_json_atomic

    def fail(path, data):
        if path == first.directories_file:
            raise OSError("offline")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(personal_docs, "write_json_atomic", fail)
        with pytest.raises(OSError):
            first.add_directory(str(folder), index=False)
    assert not first.indexed_directories
    first.add_directory(str(folder), index=False)
    assert PersonalDocsManager(first.personal_dir).indexed_directories == [str(folder)]


def fail_writing(patch, target):
    write = personal_docs.write_json_atomic

    def fail(path, data):
        if path == target:
            raise PermissionError("locked")
        write(path, data)

    patch.setattr(personal_docs, "write_json_atomic", fail)


def test_partial_add_rolls_back_first_registration_and_retries_vector_call(tmp_path, monkeypatch):
    from unittest.mock import Mock
    docs, _ = sessions(tmp_path)
    folder = tmp_path / "folder"
    folder.mkdir()
    docs.rag_manager = Mock()
    docs.rag_manager.index_personal_documents.return_value = {"indexed_count": 1}
    with monkeypatch.context() as patch:
        fail_writing(patch, docs._excluded_file)
        with pytest.raises(PermissionError):
            docs.add_directory(str(folder), owner="ada")
    assert not PersonalDocsManager(docs.personal_dir).indexed_directories
    docs.rag_manager.index_personal_documents.assert_not_called()
    docs.add_directory(str(folder), owner="ada")
    docs.rag_manager.index_personal_documents.assert_called_once_with(str(folder), owner="ada")


def test_failed_folder_rename_does_not_expose_a_global_exclusion(tmp_path, monkeypatch):
    docs, _ = sessions(tmp_path)
    a, b = tmp_path / "old", tmp_path / "new"
    a.mkdir()
    (a / "private.txt").write_text("private")
    docs.add_directory(str(a), index=False)
    docs.exclude_file(str(a / "private.txt"))
    a.rename(b)
    with monkeypatch.context() as patch:
        fail_writing(patch, docs._excluded_file)
        with pytest.raises(PermissionError):
            docs.rename_directory(str(a), str(b))
    reopened = PersonalDocsManager(docs.personal_dir)
    assert reopened.indexed_directories == [str(a)] and not reopened.index
    reopened.rename_directory(str(a), str(b))
    assert reopened.indexed_directories == [str(b)] and not reopened.index


def test_failed_owner_write_keeps_global_exclusions_and_other_accounts(tmp_path, monkeypatch):
    docs, _ = sessions(tmp_path)
    folder = tmp_path / "folder"
    folder.mkdir()
    target = folder / "private.txt"
    target.write_text("hidden")
    docs.add_directory(str(folder), index=False)
    docs.exclude_file(str(target))
    docs.exclude_file(str(target), owner="ada")
    with monkeypatch.context() as patch:
        fail_writing(patch, docs._owner_file("ada"))
        with pytest.raises(PermissionError):
            docs.add_directory(str(folder), index=False, owner="ada")
    reopened = PersonalDocsManager(docs.personal_dir)
    assert reopened.excluded_files == reopened._owner_exclusions("ada") == {str(target)}
    assert not reopened.files_for_owner("bea")


def test_failed_owner_rename_keeps_both_original_lists(tmp_path, monkeypatch):
    docs, _ = sessions(tmp_path)
    old, new = str(tmp_path / "old.txt"), str(tmp_path / "new.txt")
    docs.exclude_file(old, owner="ada")
    docs.exclude_file(new, owner="bea")
    with monkeypatch.context() as patch:
        fail_writing(patch, docs._owner_file("ada"))
        with pytest.raises(PermissionError):
            docs.rename_owner_exclusions("ada", "bea", {})
    assert docs._owner_exclusions("ada") == {old}
    assert docs._owner_exclusions("bea") == {new}
