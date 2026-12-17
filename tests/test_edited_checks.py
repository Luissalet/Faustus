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
