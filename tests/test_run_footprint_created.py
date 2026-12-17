"""Files a run made, as the inventory of the folder sees them."""
from src import run_footprint


def test_a_file_that_was_not_there_is_seen_and_what_running_leaves_behind_is_not(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    run_footprint.remember("made-1", str(tmp_path))
    assert run_footprint.created_files("made-1", str(tmp_path)) == []
    (tmp_path / "pkg" / "__pycache__").mkdir()
    (tmp_path / "pkg" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"\0")
    (tmp_path / ".pytest_cache").mkdir()
    (tmp_path / ".pytest_cache" / "README.md").write_text("cache\n", encoding="utf-8")
    assert run_footprint.created_files("made-1", str(tmp_path)) == []
    (tmp_path / "report.txt").write_text("done\n", encoding="utf-8")
    assert run_footprint.created_files("made-1", str(tmp_path)) == ["report.txt"]


def test_without_a_start_state_nothing_is_claimed(tmp_path):
    assert run_footprint.created_files("made-unknown", str(tmp_path)) is None
    assert run_footprint.created_files(None, str(tmp_path)) is None
