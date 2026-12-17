"""Existing checks a request edited along with the code are located at the audit, without their values."""
import subprocess

import pytest

from src import edited_checks as ec
from src import run_footprint

READER = """def load(path):
    if path.endswith(".v1"):
        return open_v1(path)
    return open_v2(path)
"""
TESTS = """from app.reader import load

# formats since 2020
def test_load_reads_a_saved_file():
    doc = load("sample.v1")
    assert doc.pages == 3, "the saved file should keep its three pages"
    assert doc.title
"""
OWN = ["app/reader.py", "tests/test_reader.py"]


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "app" / "reader.py").write_text(READER, encoding="utf-8")
    (tmp_path / "tests" / "test_reader.py").write_text(TESTS, encoding="utf-8")
    (tmp_path / "README.md").write_text("Reader\n", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _edit(repo, name, old, new):
    path = repo / name
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new), encoding="utf-8")


def _code_moved(repo):
    _edit(repo, "app/reader.py", "return open_v2(path)", "return open_v2(path, strict=True)")


@pytest.mark.parametrize("old,new,expected", [
    ('load("sample.v1")', 'load("sample.v2")', [("tests/test_reader.py", 5, "value")]),          # its input
    ("doc.pages == 3,", "doc.sheets == 3,", [("tests/test_reader.py", 6, "condition")]),          # what it asserts
    ("    assert doc.title\n", "", [("tests/test_reader.py", 6, "removed")]),                     # a check dropped
])
def test_an_existing_check_edited_with_the_code_is_located(repo, old, new, expected):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", old, new)
    assert ec.edited_checks(str(repo), OWN) == expected


def test_the_note_gives_places_and_no_values_and_takes_no_side(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", 'load("sample.v1")', 'load("PRIVATE_SAMPLE")')
    note = ec.audit_addendum(ec.edited_checks(str(repo), OWN))
    assert "`tests/test_reader.py` line 5" in note
    assert "sample" not in note.lower() and "PRIVATE" not in note
    assert "ask first whether some implementation satisfies both the request and the check as it stood" in note
    assert "from its inputs and fixtures, not from its name or message" in note
    assert "Keep the edit only if you can show that none exists, and say why" in note
    assert "Where it is allowed" in note and "leaves your work untouched" in note
    for order in ("restore", "revert", "must keep", "undo", "put back"):
        assert order not in note.lower()
    assert ec.audit_addendum([]) == ""


@pytest.mark.parametrize("edit", [
    # a check was only added
    lambda r: _edit(r, "tests/test_reader.py", "    assert doc.title\n",
                    "    assert doc.title\n\n\ndef test_load_reads_the_new_format():\n    assert load(\"sample.v2\")\n"),
    # a local name renamed throughout
    lambda r: _edit(r, "tests/test_reader.py", "doc", "document"),
    # both values are exercised
    lambda r: _edit(r, "tests/test_reader.py", '    doc = load("sample.v1")\n',
                    '    doc = load("sample.v2")\n    assert load("sample.v1")\n'),
    # only a comment changed
    lambda r: _edit(r, "tests/test_reader.py", "# formats since 2020", "# formats since 2021"),
    # only the message of a check was reworded
    lambda r: _edit(r, "tests/test_reader.py", "the saved file should keep its three pages",
                    "a saved file keeps all three of its pages"),
])
def test_additions_renames_comments_and_messages_are_silent(repo, edit):
    _code_moved(repo)
    edit(repo)
    assert ec.edited_checks(str(repo), OWN) == []


def test_the_earlier_value_left_in_a_comment_does_not_count_as_exercised(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", '    doc = load("sample.v1")\n', '    doc = load("sample.v2")  # was "sample.v1"\n')
    assert ec.edited_checks(str(repo), OWN) == [("tests/test_reader.py", 5, "value")]


def test_only_what_this_request_changed_from_a_clean_start_is_looked_at(repo):
    _edit(repo, "tests/test_reader.py", 'load("sample.v1")', 'load("sample.v2")')
    _edit(repo, "README.md", "Reader", "Reader, second edition")
    assert ec.edited_checks(str(repo), ["README.md", "tests/test_reader.py"]) == []    # no code moved: a document did
    _code_moved(repo)
    assert ec.edited_checks(str(repo), ["app/reader.py"]) == []                        # the check was not this request's
    assert ec.edited_checks(str(repo), None) == [] and ec.edited_checks(str(repo), []) == []
    assert ec.edited_checks("", OWN) == []


def test_work_already_in_the_tree_when_the_request_began_is_not_attributed_to_it(repo):
    _edit(repo, "tests/test_reader.py", 'load("sample.v1")', 'load("sample.v2")')     # dirty before the request
    run_footprint.remember("k-dirty", str(repo))
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "assert doc.title", "assert doc.title is not None")
    own, changed = run_footprint.own_changes("k-dirty", str(repo))
    assert own == ["app/reader.py"] and changed == ["app/reader.py", "tests/test_reader.py"]
    assert ec.edited_checks(str(repo), own) == []
    assert run_footprint.own_changes("k-unknown", str(repo)) is None


def test_a_clean_start_attributes_the_change_to_the_request(repo):
    run_footprint.remember("k-clean", str(repo))
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", 'load("sample.v1")', 'load("sample.v2")')
    own, _ = run_footprint.own_changes("k-clean", str(repo))
    assert sorted(own) == OWN
    assert ec.edited_checks(str(repo), own) == [("tests/test_reader.py", 5, "value")]


def test_an_import_that_only_grows_is_not_an_edited_check(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "from app.reader import load\n", "from app.reader import load, save\n")
    assert ec.edited_checks(str(repo), OWN) == []
    _edit(repo, "tests/test_reader.py", "from app.reader import load, save\n", "from app.writer import load, save\n")
    assert ec.edited_checks(str(repo), OWN) == [("tests/test_reader.py", 1, "condition")]   # bound from elsewhere now


def test_an_import_wrapped_over_several_lines_that_only_grows_is_silent(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "from app.reader import load\n",
          "from app.reader import (\n    load,\n    save,\n)\n")
    _edit(repo, "tests/test_reader.py", "    assert doc.title\n",
          "    assert doc.title\n\n\ndef test_save_exists():\n    assert save\n")
    assert ec.edited_checks(str(repo), OWN) == []


def test_a_name_no_longer_bound_by_the_imports_is_reported(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "from app.reader import load\n", "from app.reader import (\n    save,\n)\n")
    assert ec.edited_checks(str(repo), OWN)[0] == ("tests/test_reader.py", 1, "condition")


def test_changed_existing_lines_tells_a_correction_of_new_lines_from_an_edit_of_old_ones(repo):
    _edit(repo, "tests/test_reader.py", "    assert doc.title\n",
          "    assert doc.title\n\n\ndef test_new():\n    assert load('b').pages == 1\n")
    assert ec.changed_existing_lines(str(repo), "tests/test_reader.py") is False      # only added
    _edit(repo, "tests/test_reader.py", "assert load('b').pages == 1", "assert load('b').pages == 2")
    assert ec.changed_existing_lines(str(repo), "tests/test_reader.py") is False      # its own new line corrected
    _edit(repo, "tests/test_reader.py", "assert doc.pages == 3,", "assert doc.pages == 4,")
    assert ec.changed_existing_lines(str(repo), "tests/test_reader.py") is True       # a line that was there before


def test_a_name_bound_again_from_elsewhere_is_reported_though_the_first_import_stays(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "from app.reader import load\n",
          "from app.reader import load\nfrom app.backup import load\n")
    assert ec.edited_checks(str(repo), OWN)[0] == ("tests/test_reader.py", 1, "condition")


def test_an_import_widened_with_another_thing_under_the_same_name_is_reported(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "from app.reader import load\n", "from app.reader import load, log as load\n")
    assert ec.edited_checks(str(repo), OWN)[0] == ("tests/test_reader.py", 1, "condition")


def test_the_same_name_imported_inside_another_function_is_another_binding(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "    assert doc.title\n",
          "    assert doc.title\n\n\ndef test_backup():\n    from app.backup import load\n    assert load\n")
    assert ec.edited_checks(str(repo), OWN) == []


def test_a_check_sharing_its_line_with_an_import_is_still_compared(repo):
    path = repo / "tests" / "test_reader.py"
    path.write_text(path.read_text(encoding="utf-8") + "\nfrom app.reader import load; assert load(\"sample.v1\").pages == 7\n",
                    encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "one line")
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", 'load; assert load("sample.v1").pages == 7', 'load; assert load("sample.v1").pages == 8')
    assert ec.edited_checks(str(repo), OWN)


def test_changed_head_lines_are_those_of_the_last_commit(repo):
    assert ec.changed_head_lines(str(repo), "tests/test_reader.py") == frozenset()
    _edit(repo, "tests/test_reader.py", "    assert doc.title\n",
          "    assert doc.title\n\n\ndef test_new():\n    assert load('b').pages == 1\n")
    assert ec.changed_head_lines(str(repo), "tests/test_reader.py") == frozenset()      # only added
    _edit(repo, "tests/test_reader.py", "assert doc.pages == 3,", "assert doc.pages == 4,")
    assert ec.changed_head_lines(str(repo), "tests/test_reader.py") == frozenset({6})
    assert ec.changed_head_lines(str(repo / "nowhere"), "tests/test_reader.py") is None
