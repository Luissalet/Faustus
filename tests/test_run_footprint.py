import os

from src import run_footprint as fp


def test_created_modified_deleted_are_reported(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "main.c").write_text("int main(){}")
    (tmp_path / "keep.txt").write_text("a")
    (tmp_path / "gone.txt").write_text("b")
    fp.remember("run-1", str(tmp_path))
    (tmp_path / "pkg" / "cmain").write_text("bin")
    (tmp_path / "pkg" / "__pycache__").mkdir()
    (tmp_path / "pkg" / "__pycache__" / "m.pyc").write_text("x")
    (tmp_path / "src-1.0").mkdir()
    for i in range(3):
        (tmp_path / "src-1.0" / f"f{i}.c").write_text("x")
    (tmp_path / "keep.txt").write_text("changed!")
    os.remove(tmp_path / "gone.txt")
    created, modified, deleted = fp.changes("run-1", str(tmp_path))
    assert created == ["pkg/__pycache__/ (1 files)", "pkg/cmain", "src-1.0/ (3 files)"]
    assert modified == ["keep.txt"] and deleted == ["gone.txt"]
    note = fp.audit_addendum((created, modified, deleted), str(tmp_path))
    assert note.startswith("\n11.") and "`pkg/cmain`" in note and "Undo what does not belong" in note


def test_no_start_state_or_no_change_gives_no_note(tmp_path):
    assert fp.changes("unknown-run", str(tmp_path)) is None
    (tmp_path / "a.txt").write_text("a")
    fp.remember("run-2", str(tmp_path))
    assert fp.audit_addendum(fp.changes("run-2", str(tmp_path)), str(tmp_path)) == ""
    assert fp.audit_addendum(None, str(tmp_path)) == ""


def test_first_start_state_wins_and_big_trees_are_skipped(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("a")
    fp.remember("run-3", str(tmp_path))
    (tmp_path / "b.txt").write_text("b")
    fp.remember("run-3", str(tmp_path))  # a resumed turn must not move the start
    assert fp.changes("run-3", str(tmp_path))[0] == ["b.txt"]
    monkeypatch.setattr(fp, "MAX_FILES", 1)
    fp.remember("run-4", str(tmp_path))
    assert fp.changes("run-4", str(tmp_path)) is None