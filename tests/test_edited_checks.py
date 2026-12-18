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


def _with_pairs(repo, own=OWN):
    pairs = []
    places = ec.edited_checks(str(repo), own, pairs=pairs)
    return places, pairs, ec.audit_addendum(places, pairs)


def _more(repo, name, body):
    """Another committed file of checks, each on a line of its own between lines that stay."""
    (repo / "tests" / name).write_text("from app.reader import load\n\n" + body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "more")
    if "strict=True" not in (repo / "app" / "reader.py").read_text(encoding="utf-8"):
        _code_moved(repo)
    return ["app/reader.py", f"tests/{name}"]


def test_a_check_that_pairs_beyond_doubt_is_shown_as_it_stood_and_as_it_is_without_values(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "doc.pages == 3,", "doc.sheets == 41,")
    places, pairs, note = _with_pairs(repo)
    assert places == [("tests/test_reader.py", 6, "condition")]
    assert pairs == [("tests/test_reader.py", 6, "condition",
                      "assert doc.pages == \u2026, \u2026", "assert doc.sheets == \u2026, \u2026")]
    assert ("As they stood and as they are now, values left out: `tests/test_reader.py` line 6: "
            "`assert doc.pages == \u2026, \u2026` became `assert doc.sheets == \u2026, \u2026`. A check that passes") in note
    assert "41" not in note and "three pages" not in note
    assert note.count("`tests/test_reader.py` line 6") == 2            # once in the list, once with its two forms
    # the same places, asked for without the two forms: the note as it was
    assert ec.audit_addendum(places) == note.replace(ec._shown_pairs(places, pairs), "")


def test_a_value_changed_in_the_same_assertion_is_said_as_that_from_the_kind_of_the_place(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "doc.pages == 3,", "doc.pages == 4,")
    places, pairs, note = _with_pairs(repo)
    assert places == [("tests/test_reader.py", 6, "value")] and [p[2] for p in pairs] == ["value"]
    assert "`assert doc.pages == \u2026, \u2026` (the same code, with a value in it changed)" in note
    assert " became " not in note and "== 3" not in note and "== 4" not in note
    # said from the kind, never from two forms that happen to read the same
    same = [("tests/test_reader.py", 6, "condition", "assert a", "assert a")]
    assert "the same code" not in ec._shown_pairs(places, same) and " became " in ec._shown_pairs(places, same)


@pytest.mark.parametrize("old,new,places", [
    # two lines changed together: which became which is a guess
    ('    assert doc.pages == 3, "the saved file should keep its three pages"\n    assert doc.title\n',
     '    assert doc.sheets == 3, "the saved file should keep its three pages"\n    assert doc.name\n', 2),
    ('load("sample.v1")', 'load("sample.v2")', 1),                      # not an assertion
    ("    assert doc.title\n", "", 1),                                 # removed: there is no second form
    ("    assert doc.title\n", "    doc.title.strip()\n", 1),          # an assertion became something else
    ("    assert doc.title\n", "    if doc: assert doc.name\n", 1),    # no longer the only thing on its line
    ("    assert doc.title\n", "    assert doc.name; doc.close()\n", 1),
])
def test_where_the_pairing_is_in_doubt_the_place_stands_alone(repo, old, new, places):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", old, new)
    found, pairs, note = _with_pairs(repo)
    assert len(found) == places and pairs == [] and "As they stood" not in note
    assert note == ec.audit_addendum(found)


def test_no_literal_however_it_is_written_reaches_the_note(repo):
    body = "".join(f"def test_{i}():\n    {line}\n\n" for i, line in enumerate([
        "assert old(0xDAD123)", "assert old(1.25e12, 7j, b'PRIVATE')", "assert old(f'{PRIVATE_CALL()} PRIVATE') == 'PRIVATE'",
        "self.assertEqual(old(-12), 'PRIVATE')", 'assert old("""PRIVATE\n    more PRIVATE""")']))
    own = _more(repo, "test_values.py", body)
    for i in range(5):
        _edit(repo, "tests/test_values.py", f"def test_{i}():\n    assert old(" if i != 3 else "self.assertEqual(old(",
              f"def test_{i}():\n    assert new(" if i != 3 else "self.assertEqual(new(")
    places, pairs, note = _with_pairs(repo, own)
    assert len(places) == 5
    assert [(line, before, after) for _, line, _, before, after in pairs] == [
        (4, "assert old(\u2026)", "assert new(\u2026)"),
        (7, "assert old(\u2026, \u2026, \u2026)", "assert new(\u2026, \u2026, \u2026)"),
        (10, "assert old(\u2026) == \u2026", "assert new(\u2026) == \u2026"),
        (13, "self.assertEqual(old(-\u2026), \u2026)", "self.assertEqual(new(-\u2026), \u2026)"),
    ]                                                   # the one that spans lines keeps its place and nothing else
    for carried in ("DAD", "1.25", "7j", "PRIVATE", "12", "more"):
        assert carried not in note
    # what only looks like an assertion, and a file that is not Python
    (repo / "tests" / "test_view.js").write_text("test('x', () => {\n  expect(old(`PRIVATE ${a}`)).toBe(/PRIVATE/);\n});\n",
                                                 encoding="utf-8")
    own = _more(repo, "test_text.py", 'def test_a():\n    msg = f("assert(foo)")\n    assert msg\n')
    _edit(repo, "tests/test_text.py", 'msg = f("assert(foo)")', 'msg = g("assert(foo)")')
    _edit(repo, "tests/test_view.js", "expect(old(", "expect(fresh(")
    places, pairs, note = _with_pairs(repo, own + ["tests/test_view.js"])
    assert len(places) == 2 and pairs == [] and "PRIVATE" not in note and "As they stood" not in note


def test_only_a_few_are_shown_each_one_cut_and_a_difference_the_cut_hides_is_not_shown(repo):
    long = "very_long_name_" * 14
    body = "".join(f"def test_{i}():\n    assert kept_{i}() == {i}00\n\n" for i in range(5))
    body += f"def test_side():\n    assert {long}same({long}left)\n"
    own = _more(repo, "test_more.py", body)
    for i in range(4):
        _edit(repo, "tests/test_more.py", f"assert kept_{i}() == {i}00", f"assert other_{i}({long}x) != 'PRIVATE'")
    _edit(repo, "tests/test_more.py", f"same({long}left)", f"same({long}right)")
    places, pairs, note = _with_pairs(repo, own)
    assert len(places) == 5 and len(pairs) == 4 and note.count(" became ") == 3      # the last one differs past the cut
    assert "other_3" not in note and "`tests/test_more.py` line 4, line 7, line 10, line 13, line 19" in note
    assert all(len(before) <= 160 and len(after) <= 160 and after.endswith("\u2026") for *_, before, after in pairs)
    assert "PRIVATE" not in note and "00" not in note and "the same code" not in note


def test_a_version_that_does_not_parse_shows_nothing_beside_the_place(repo):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "doc.pages == 3,", "doc.sheets == 41,")
    _edit(repo, "tests/test_reader.py", "# formats since 2020", "def broken(:")
    places, pairs, note = _with_pairs(repo)
    assert ("tests/test_reader.py", 6, "condition") in places and pairs == [] and "As they stood" not in note


def test_the_loop_hands_the_audit_the_two_forms():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "src" / "agent_loop.py").read_text(encoding="utf-8")
    flat = " ".join(source.split())
    assert "_edited_checks.edited_checks, workspace, _own, 10.0, _edited_pairs, _edited_blocks)" in flat
    # and what the request's own runs said of the case each is in, from the turn's record of edits and runs
    assert ("_edited_checks.on_record( _edited_pairs, _edited_blocks, _ledger.events, _ledger.mutation_epoch,"
            in flat)
    assert "_edited_checks.audit_addendum(_edited, _edited_pairs, _edited_records)" in flat


def test_a_changed_value_is_not_shown_when_the_change_may_be_inside_an_interpolation(repo):
    body = ("def test_a():\n    assert f\"{old()}\" == name\n\n"
            "def test_b():\n    assert label(f'{x}') == 3\n\n"
            "def test_c():\n    assert old(f'{y}') == name\n")
    own = _more(repo, "test_inside.py", body)
    _edit(repo, "tests/test_inside.py", 'f"{old()}" == name', 'f"{new()}" == name')
    _edit(repo, "tests/test_inside.py", "label(f'{x}') == 3", "label(f'{x + 1}') == 3")
    _edit(repo, "tests/test_inside.py", "assert old(f'{y}') == name", "assert fresh(f'{y}') == name")
    places, pairs, note = _with_pairs(repo, own)
    assert [(line, kind) for _, line, kind in places] == [(4, "value"), (7, "value"), (10, "condition")]
    # the two whose change is in what is not shown keep their place; the one changed outside it is shown
    assert pairs == [("tests/test_inside.py", 10, "condition", "assert old(\u2026) == name", "assert fresh(\u2026) == name")]
    assert "the same code" not in note


def test_a_form_is_shown_only_while_the_line_still_reads_as_the_change_gave_it():
    was = "def test_a():\n    assert old(x)\n"
    now = "def test_a():\n    assert new(x)\n"
    place = [("tests/test_t.py", 2, "condition")]
    candidate = [("tests/test_t.py", 2, 2, "condition", "    assert old(x)", "    assert new(x)")]
    shown = ec._shown_forms(candidate, place, {"tests/test_t.py": now}, {"tests/test_t.py": was})
    assert shown == [("tests/test_t.py", 2, "condition", "assert old(x)", "assert new(x)")]
    # the file moved on after the change was read: another assertion stands at that line now
    other = now.replace("assert new(x)", "assert unrelated(x)")
    assert ec._shown_forms(candidate, place, {"tests/test_t.py": other}, {"tests/test_t.py": was}) == []
    # the same for the earlier version, and for one that was never read
    assert ec._shown_forms(candidate, place, {"tests/test_t.py": now}, {"tests/test_t.py": was.replace("old", "older")}) == []
    assert ec._shown_forms(candidate, place, {"tests/test_t.py": now}, {}) == []
    assert ec._shown_forms(candidate, [], {"tests/test_t.py": now}, {"tests/test_t.py": was}) == []      # a place not reported


def test_the_earlier_version_is_read_once(repo, monkeypatch):
    _code_moved(repo)
    _edit(repo, "tests/test_reader.py", "doc.pages == 3,", "doc.sheets == 41,")
    read = []
    real = ec._head_text
    monkeypatch.setattr(ec, "_head_text", lambda root, path, timeout: read.append(path) or real(root, path, timeout))
    _, pairs, _ = _with_pairs(repo)
    assert len(pairs) == 1 and read == ["tests/test_reader.py"]
